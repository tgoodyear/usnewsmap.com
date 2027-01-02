//! The `llama-server` process and the HTTP it speaks: locating the binary, starting it on a
//! free local port, and asking it for a reading of each crop.
use crate::{
    gpu::{GpuState, NVIDIA_6GB_LAYERS},
    ms,
    report::{redacted_tail, startup_failure_excerpt},
    shutdown,
};
use anyhow::{bail, ensure, Context};
use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use sha2::{Digest as _, Sha256};
use std::{
    io::{BufRead, BufReader, Read, Write as _},
    net::{TcpListener, TcpStream},
    ops::ControlFlow,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};
#[cfg(test)]
use usnm_ocr_contract::qwen::PROMPT_VERSION;
use usnm_ocr_contract::qwen::{
    loop_cut, prompt, prompt_before_image, tail_repetition, thinking_off, MAX_CROP_TEXT,
};
use usnm_ocr_quality::slot::{resolve_slot_file, BoincControl};

pub const ENV_LLAMA_SERVER: &str = "USNM_LLAMA_SERVER";

/// How long `llama-server` may take to load the model. The graphics cards of computers with 8 GB
/// of memory have needed more than 300 s. Callers keep it within the task's own time limit.
pub(crate) const LOAD_DEADLINE: Duration = Duration::from_secs(900);

/// The connection to `llama-server` broke before a whole reply arrived: an empty or garbled status
/// line, a reset or early end, or a reply cut short. The process most likely died, so the crop
/// is worth retrying on a fresh one (see [`classify`]).
#[derive(Debug)]
pub(crate) struct Transport(String);

impl std::fmt::Display for Transport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Transport {}

/// `llama-server` answered with an error status: it is alive and refused the request.
#[derive(Debug)]
pub(crate) struct HttpStatus(pub(crate) String);

impl std::fmt::Display for HttpStatus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for HttpStatus {}

/// The crop's time ran out before the reply finished.
#[derive(Debug)]
pub(crate) struct Deadline;

impl std::fmt::Display for Deadline {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("completion deadline reached")
    }
}

impl std::error::Error for Deadline {}

pub(crate) fn transport(msg: &str) -> anyhow::Error {
    anyhow::Error::new(Transport(msg.to_owned()))
}

/// What kind of failure a chat completion ended in.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum FailureClass {
    /// The connection broke: retry on a restarted `llama-server`.
    Transport,
    /// A real HTTP error status from a live server.
    Status,
    /// A read timed out or the crop's deadline passed.
    Deadline,
    /// Anything else, such as a reply that parsed badly or a refused request body.
    Other,
}

/// Sorts a chat-completion error by its causes. Status and deadline win over a transport cause
/// anywhere in the chain, so neither is ever retried by mistake.
pub(crate) fn classify(err: &anyhow::Error) -> FailureClass {
    use std::io::ErrorKind::{
        BrokenPipe, ConnectionAborted, ConnectionRefused, ConnectionReset, InvalidData,
        NotConnected, TimedOut, UnexpectedEof, WouldBlock,
    };
    let mut class = FailureClass::Other;
    for cause in err.chain() {
        if cause.is::<HttpStatus>() {
            return FailureClass::Status;
        }
        let found = if cause.is::<Deadline>() {
            FailureClass::Deadline
        } else if cause.is::<Transport>() {
            FailureClass::Transport
        } else if let Some(io) = cause.downcast_ref::<std::io::Error>() {
            match io.kind() {
                TimedOut | WouldBlock => FailureClass::Deadline,
                ConnectionReset | ConnectionAborted | ConnectionRefused | BrokenPipe
                | NotConnected | UnexpectedEof | InvalidData => FailureClass::Transport,
                _ => FailureClass::Other,
            }
        } else {
            FailureClass::Other
        };
        if found == FailureClass::Deadline {
            return found;
        }
        if class == FailureClass::Other {
            class = found;
        }
    }
    class
}

/// The library search variable and value that let a bundled `llama-server` find its libraries.
pub(crate) fn library_env(server_bin: &Path) -> Option<(&'static str, std::ffi::OsString)> {
    let bin_dir = server_bin.parent().filter(|p| !p.as_os_str().is_empty())?;
    #[cfg(target_os = "linux")]
    let lib_var = "LD_LIBRARY_PATH";
    #[cfg(target_os = "macos")]
    let lib_var = "DYLD_LIBRARY_PATH";
    #[cfg(target_os = "windows")]
    let lib_var = "PATH";
    #[cfg(not(any(target_os = "linux", target_os = "macos", target_os = "windows")))]
    let lib_var = "LD_LIBRARY_PATH";
    let cur = std::env::var_os(lib_var).unwrap_or_default();
    let mut paths = vec![bin_dir.to_path_buf()];
    paths.extend(std::env::split_paths(&cur));
    std::env::join_paths(paths).ok().map(|j| (lib_var, j))
}

#[cfg(test)]
pub fn clean_reading(s: &str) -> String {
    clean_reading_cut(s).0
}

/// A reading as it is kept: without control characters other than newline and tab, trimmed,
/// and at most [`MAX_CROP_TEXT`] bytes. Also whether the cleaned text was over that limit and
/// so was cut to it. A cut reading is a partial one: its generation record carries
/// [`CUT_AT_SIZE_LIMIT`], and page mode fails the region instead of keeping it (#2004).
fn clean_reading_cut(s: &str) -> (String, bool) {
    let mut out: String = s
        .chars()
        .filter(|c| !c.is_control() || *c == '\n' || *c == '\t')
        .collect();
    let trimmed = out.trim().len();
    if trimmed < out.len() {
        out = out.trim().to_owned();
    }
    let over = out.len() > MAX_CROP_TEXT;
    if over {
        let mut end = MAX_CROP_TEXT;
        while !out.is_char_boundary(end) {
            end -= 1;
        }
        out.truncate(end);
    }
    (out, over)
}

/// The generation flag of a reading that was longer than [`MAX_CROP_TEXT`] after cleaning and
/// was cut to it.
pub(crate) const CUT_AT_SIZE_LIMIT: &str = "reading_cut_at_size_limit";

/// Whether a generation record ([`generation_record`]'s third value) says the reading was cut
/// at the size limit. A record that does not parse says nothing, so this is false for it.
pub(crate) fn cut_at_size_limit(metadata: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(metadata)
        .ok()
        .and_then(|m| m.get("generation_flags")?.as_array().cloned())
        .is_some_and(|flags| flags.iter().any(|f| f == CUT_AT_SIZE_LIMIT))
}

/// Finds `llama-server` (`llama-server` or `llama-server.exe`) from
/// `USNM_LLAMA_SERVER`, the slot directory (supporting `<soft_link>`), or
/// standard locations.
pub fn find_llama_server(work: &Path) -> anyhow::Result<PathBuf> {
    if let Some(env_path) = std::env::var_os(ENV_LLAMA_SERVER) {
        let p = PathBuf::from(env_path);
        if p.is_file() {
            return Ok(p);
        }
        bail!("USNM_LLAMA_SERVER={} does not exist", p.display());
    }
    for name in ["llama-server", "llama-server.exe"] {
        let p = resolve_slot_file(work, name);
        if p.is_file() {
            return Ok(p);
        }
    }
    for cand in [
        PathBuf::from("./llama-server"),
        PathBuf::from("./llama-server.exe"),
        PathBuf::from("/usr/local/bin/llama-server"),
    ] {
        if cand.is_file() {
            return Ok(cand);
        }
    }
    bail!(
        "llama-server binary not found in slot {} or USNM_LLAMA_SERVER",
        work.display()
    )
}

/// Below the ports that Linux (from 32768), Windows and macOS (from 49152) hand to programs that
/// ask for any port.
const SERVER_PORTS: std::ops::Range<u16> = 20_000..32_000;

/// A port for `llama-server`. Nothing holds it until the server binds it, so one from the system's
/// own range could go to another program first, and that program's answer to `/health` would pass
/// for the server's.
fn free_port() -> anyhow::Result<u16> {
    free_port_if(|port| TcpListener::bind(("127.0.0.1", port)).is_ok())
}

/// One of [`SERVER_PORTS`] that `is_free` accepts, or any port from the system after 100 refusals.
fn free_port_if(mut is_free: impl FnMut(u16) -> bool) -> anyhow::Result<u16> {
    use std::hash::{BuildHasher as _, Hasher as _};
    for _ in 0..100 {
        // Every `RandomState` has its own keys: random enough for two tasks to differ.
        let random = std::collections::hash_map::RandomState::new()
            .build_hasher()
            .finish();
        let port = SERVER_PORTS.start + (random % SERVER_PORTS.len() as u64) as u16;
        if is_free(port) {
            return Ok(port);
        }
    }
    Ok(TcpListener::bind("127.0.0.1:0")?.local_addr()?.port())
}

/// How many ports [`Server::start`] tries before a server that cannot bind is an error.
const PORT_ATTEMPTS: u32 = 3;

/// `llama-server` exited before it was ready because its port had been taken.
#[derive(Debug)]
struct PortTaken {
    port: u16,
    status: String,
}

impl std::fmt::Display for PortTaken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "llama-server exited ({}) before ready: port {} was taken",
            self.status, self.port
        )
    }
}

impl std::error::Error for PortTaken {}

/// Whether a `llama-server` log says it could not bind its port: llama.cpp's own message, or
/// the OS error text (EADDRINUSE) a stand-in prints.
fn port_was_taken(log: &str) -> bool {
    log.contains("couldn't bind HTTP server socket") || log.contains("Address already in use")
}

/// How much time a request still has; zero ends it. Asked again while the request waits, so it can
/// leave out the time the task is suspended.
pub type Left<'a> = &'a dyn Fn() -> Duration;

/// A [`Left`] of `timeout` from now on.
pub fn until(timeout: Duration) -> impl Fn() -> Duration {
    let from = Instant::now();
    move || timeout.saturating_sub(from.elapsed())
}

/// The longest a [`Timed`] connection sleeps before it looks for data again.
const POLL: Duration = Duration::from_millis(16);

/// A connection that ends with the time its request has in all. A socket's own timeout starts
/// again with every byte that arrives.
struct Timed<'a> {
    stream: TcpStream,
    left: Left<'a>,
}

impl<'a> Timed<'a> {
    fn connect(port: u16, left: Left<'a>) -> std::io::Result<Self> {
        let stream = TcpStream::connect(("127.0.0.1", port))?;
        stream.set_nonblocking(true)?;
        Ok(Self { stream, left })
    }

    fn wait<T>(
        &mut self,
        mut io: impl FnMut(&mut TcpStream) -> std::io::Result<T>,
    ) -> std::io::Result<T> {
        let mut nap = Duration::from_millis(1);
        loop {
            let left = (self.left)();
            if left.is_zero() {
                return Err(std::io::ErrorKind::TimedOut.into());
            }
            match io(&mut self.stream) {
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    std::thread::sleep(nap.min(left));
                    nap = (nap * 2).min(POLL);
                }
                done => return done,
            }
        }
    }
}

impl Read for Timed<'_> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        self.wait(|s| s.read(buf))
    }
}

impl std::io::Write for Timed<'_> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.wait(|s| s.write(buf))
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.wait(|s| s.flush())
    }
}

pub fn http_request(
    port: u16,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    left: Left<'_>,
) -> anyhow::Result<(u16, Vec<u8>)> {
    let mut s = Timed::connect(port, left)?;
    let len = body.map_or(0, <[u8]>::len);
    write!(
        s,
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {len}\r\n\r\n"
    )?;
    if let Some(b) = body {
        s.write_all(b)?;
    }
    let mut raw = Vec::new();
    s.take(1024 * 1024).read_to_end(&mut raw)?;
    let sep = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| transport("malformed HTTP response"))?;
    let head =
        std::str::from_utf8(&raw[..sep]).map_err(|_| transport("HTTP header is not UTF-8"))?;
    let status: u16 = head
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|c| c.parse().ok())
        .ok_or_else(|| transport("empty or garbled HTTP status line"))?;
    let mut payload = raw[sep + 4..].to_vec();
    // The body of an error status is only for the message: a short or badly chunked one must not
    // hide the status, which is what says the server is alive and refused.
    let strict = status == 200;
    if head.lines().any(|l| {
        l.to_ascii_lowercase()
            .contains("transfer-encoding: chunked")
    }) {
        match unchunk(&payload) {
            Ok(p) => payload = p,
            Err(e) if strict => return Err(transport(&format!("{e:#}"))),
            Err(_) => {}
        }
    } else if let Some(want) = head.lines().find_map(|l| {
        let (k, v) = l.split_once(':')?;
        k.eq_ignore_ascii_case("content-length")
            .then(|| v.trim().parse::<usize>().ok())?
    }) {
        // The server died partway through the body, or the reply was cut at the size limit.
        if strict && payload.len() < want && raw.len() < 1024 * 1024 {
            return Err(transport("HTTP body shorter than its Content-Length"));
        }
    }
    Ok((status, payload))
}

fn unchunk(mut b: &[u8]) -> anyhow::Result<Vec<u8>> {
    let mut out = Vec::new();
    loop {
        let crlf = b
            .windows(2)
            .position(|w| w == b"\r\n")
            .context("chunk header")?;
        let len_s = std::str::from_utf8(&b[..crlf])?
            .split(';')
            .next()
            .unwrap_or("")
            .trim();
        let len = usize::from_str_radix(len_s, 16).context("chunk length")?;
        b = &b[crlf + 2..];
        if len == 0 {
            return Ok(out);
        }
        ensure!(b.len() >= len + 2, "truncated chunk");
        out.extend_from_slice(&b[..len]);
        b = &b[len + 2..];
    }
}

/// The chat request for one crop under a request version: the image and the
/// version's prompt in the version's order (Qwen's prompt after the image,
/// Xiaomi-OCR-0's before it), and thinking off where the version says so.
pub(crate) fn request_json(png: &[u8], prompt_version: u32, max_tokens: u32) -> serde_json::Value {
    let url = format!("data:image/png;base64,{}", BASE64.encode(png));
    let image = serde_json::json!({"type": "image_url", "image_url": {"url": url}});
    let text = serde_json::json!({"type": "text", "text": prompt(prompt_version)});
    let content = if prompt_before_image(prompt_version) {
        [text, image]
    } else {
        [image, text]
    };
    let mut request = serde_json::json!({
        "messages": [{"role": "user", "content": content}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "top_p": 1.0,
        "seed": 42,
    });
    if thinking_off(prompt_version) {
        request["chat_template_kwargs"] = serde_json::json!({"enable_thinking": false});
    }
    request
}

/// A crop's reading with request version 1's prompt (the tests' shorthand).
#[cfg(test)]
pub fn chat_completion(
    port: u16,
    png: &[u8],
    max_tokens: u32,
    image_min_tokens: Option<u32>,
    guard: bool,
    timeout: Duration,
) -> anyhow::Result<(String, u32, String)> {
    chat_completion_for(
        port,
        png,
        PROMPT_VERSION,
        max_tokens,
        image_min_tokens,
        guard,
        &until(timeout),
    )
}

/// A crop's reading with `prompt_version`'s request ([`request_json`]), in the time `left` gives.
pub fn chat_completion_for(
    port: u16,
    png: &[u8],
    prompt_version: u32,
    max_tokens: u32,
    image_min_tokens: Option<u32>,
    guard: bool,
    left: Left<'_>,
) -> anyhow::Result<(String, u32, String)> {
    let mut request = request_json(png, prompt_version, max_tokens);
    if guard {
        request["stream"] = true.into();
        let body = serde_json::to_vec(&request)?;
        return guarded_completion(port, &body, max_tokens, image_min_tokens, left);
    }
    let body = serde_json::to_vec(&request)?;
    let (status, resp) = http_request(port, "POST", "/v1/chat/completions", Some(&body), left)?;
    if status != 200 {
        return Err(anyhow::Error::new(HttpStatus(format!(
            "llama-server status {status}: {}",
            redacted_tail(&String::from_utf8_lossy(&resp), 256)
        ))));
    }
    parse_completion(&resp, max_tokens, image_min_tokens)
}

/// The response body of a chunked reply, as a plain stream.
struct Dechunk<R> {
    inner: R,
    left: usize,
    done: bool,
}

impl<R: BufRead> Read for Dechunk<R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        if self.done || buf.is_empty() {
            return Ok(0);
        }
        if self.left == 0 {
            let mut line = String::new();
            // The CRLF that ends the previous chunk comes first, except before the first.
            while line.trim().is_empty() {
                line.clear();
                if self.inner.read_line(&mut line)? == 0 {
                    return Err(std::io::ErrorKind::UnexpectedEof.into());
                }
            }
            let size = line.trim().split(';').next().unwrap_or("");
            self.left = usize::from_str_radix(size, 16)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
            if self.left == 0 {
                self.done = true;
                return Ok(0);
            }
        }
        let want = buf.len().min(self.left);
        let n = self.inner.read(&mut buf[..want])?;
        if n == 0 {
            return Err(std::io::ErrorKind::UnexpectedEof.into());
        }
        self.left -= n;
        Ok(n)
    }
}

/// What a streamed completion delivered before it ended or was stopped.
#[derive(Debug, Default)]
struct Streamed {
    raw: String,
    finish_reason: Option<String>,
    finish_invalid: bool,
    tokens_reported: Option<u32>,
    deltas: u32,
    stopped: bool,
    digest: Sha256,
    bytes: usize,
}

/// The most bytes a guarded stream may deliver. Every token comes as an event of its own, about
/// 400 bytes of JSON for a few letters, so this allows 4 KiB for each of the 8,192 tokens of the
/// largest context. At 1 MiB it ended readings of about 2,750 tokens, and the task with them.
const MAX_STREAM: usize = 32 * 1024 * 1024;

/// The text after which a guarded stream is stopped. Only the first [`MAX_CROP_TEXT`] bytes of a
/// reading are kept, so the rest would be computed for nothing. The stream runs on for as much
/// again because a loop that starts inside the kept text may take three repeats of 400
/// characters to be noticed ([`tail_repetition`]), and it must be cut where it starts.
const STOP_TEXT: usize = 2 * MAX_CROP_TEXT;

/// Reads server-sent events until the reply ends, the reading starts to
/// repeat (checked every eight tokens from the twelfth, as Study 5 did), or
/// it is longer than [`STOP_TEXT`]. The last has no finish reason, and its
/// record carries [`CUT_AT_SIZE_LIMIT`].
fn read_stream(mut events: impl BufRead, left: Left<'_>) -> anyhow::Result<Streamed> {
    let mut out = Streamed::default();
    let mut line = String::new();
    // Bytes of the text as `clean_reading` would keep it, were there no limit: `seen` counts
    // blanks at the end too, `solid` only up to the last character that is not one.
    let (mut seen, mut solid) = (0usize, 0usize);
    loop {
        if left().is_zero() {
            return Err(Deadline.into());
        }
        line.clear();
        if events.read_line(&mut line)? == 0 {
            // A reply that just ends may be missing text, so it isn't a reading.
            if out.finish_reason.is_none() {
                return Err(transport("completion stream ended early"));
            }
            return Ok(out);
        }
        // A line with no newline is the stream's last bytes: unless the reply was complete, the
        // connection broke inside an event, and a half event is not worth parsing.
        if !line.ends_with('\n') && out.finish_reason.is_none() && line.trim() != "data: [DONE]" {
            return Err(transport("completion stream ended mid-event"));
        }
        out.digest.update(line.as_bytes());
        out.bytes += line.len();
        ensure!(out.bytes <= MAX_STREAM, "completion stream over size limit");
        let Some(data) = line.trim().strip_prefix("data:").map(str::trim) else {
            continue;
        };
        if data == "[DONE]" {
            return Ok(out);
        }
        let v: serde_json::Value = serde_json::from_str(data).context("stream event JSON")?;
        if let Some(e) = v.get("error") {
            bail!(
                "llama-server stream error: {}",
                redacted_tail(&e.to_string(), 256)
            );
        }
        if let Some(t) = v
            .pointer("/usage/completion_tokens")
            .and_then(|t| t.as_u64())
            .and_then(|t| u32::try_from(t).ok())
        {
            out.tokens_reported = Some(t);
        }
        match v.pointer("/choices/0/finish_reason") {
            None | Some(serde_json::Value::Null) => {}
            Some(f) => match f.as_str().filter(|s| s.len() <= 128) {
                Some(f) => out.finish_reason = Some(f.to_owned()),
                None => out.finish_invalid = true,
            },
        }
        if let Some(delta) = v
            .pointer("/choices/0/delta/content")
            .and_then(|c| c.as_str())
        {
            if !delta.is_empty() {
                out.raw.push_str(delta);
                out.deltas += 1;
                if out.deltas >= 12 && out.deltas % 8 == 0 && tail_repetition(&out.raw).is_some() {
                    out.stopped = true;
                    return Ok(out);
                }
                for c in delta.chars() {
                    let blank = c.is_whitespace();
                    if (blank && seen == 0) || (c.is_control() && c != '\n' && c != '\t') {
                        continue;
                    }
                    seen += c.len_utf8();
                    if !blank {
                        solid = seen;
                    }
                }
                if solid > STOP_TEXT {
                    return Ok(out);
                }
            }
        }
    }
}

/// One crop's reading through a streamed request. Closing the connection
/// is what stops the server's generation, so a looping reading costs only
/// the tokens up to the check that caught it.
fn guarded_completion(
    port: u16,
    body: &[u8],
    max_tokens: u32,
    image_min_tokens: Option<u32>,
    left: Left<'_>,
) -> anyhow::Result<(String, u32, String)> {
    let mut s = Timed::connect(port, left)?;
    write!(
        s,
        "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    )?;
    s.write_all(body)?;
    let mut reader = BufReader::new(s);
    let mut head = String::new();
    reader.read_line(&mut head)?;
    let status: u16 = head
        .split_whitespace()
        .nth(1)
        .and_then(|c| c.parse().ok())
        .ok_or_else(|| transport("empty or garbled HTTP status line"))?;
    let mut chunked = false;
    loop {
        let mut h = String::new();
        if reader.read_line(&mut h)? == 0 {
            return Err(transport("malformed HTTP response"));
        }
        if h.trim().is_empty() {
            break;
        }
        chunked |= h
            .to_ascii_lowercase()
            .contains("transfer-encoding: chunked");
    }
    let got = if chunked {
        let plain = Dechunk {
            inner: reader,
            left: 0,
            done: false,
        };
        if status != 200 {
            return reply_error(status, plain);
        }
        read_stream(BufReader::new(plain), left)?
    } else {
        if status != 200 {
            return reply_error(status, reader);
        }
        read_stream(reader, left)?
    };
    let sha = hex_digest(&got.digest);
    let invalid = got.finish_invalid;
    generation_record(
        &got.raw,
        Generation {
            finish_reason: got.finish_reason.as_deref(),
            finish_invalid: invalid,
            tokens_reported: got.tokens_reported,
            stream_deltas: Some(got.deltas),
            max_tokens,
            image_min_tokens,
            response_sha256: sha,
            response_bytes: got.bytes,
            guard: Some(got.stopped),
        },
    )
}

fn reply_error<T>(status: u16, body: impl Read) -> anyhow::Result<T> {
    // Best effort: the status is the failure, and the body only explains it.
    let mut text = Vec::new();
    let _ = body.take(64 * 1024).read_to_end(&mut text);
    Err(anyhow::Error::new(HttpStatus(format!(
        "llama-server status {status}: {}",
        redacted_tail(&String::from_utf8_lossy(&text), 256)
    ))))
}

fn hex_digest(digest: &Sha256) -> String {
    digest
        .clone()
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

fn parse_completion(
    resp: &[u8],
    max_tokens: u32,
    image_min_tokens: Option<u32>,
) -> anyhow::Result<(String, u32, String)> {
    let v: serde_json::Value = serde_json::from_slice(resp).context("chat response JSON")?;
    let text = v
        .pointer("/choices/0/message/content")
        .and_then(|c| c.as_str())
        .context("chat response has no choices[0].message.content")?;
    let tokens_reported = v
        .pointer("/usage/completion_tokens")
        .and_then(|t| t.as_u64())
        .and_then(|t| u32::try_from(t).ok());
    let finish_reason_raw = v.pointer("/choices/0/finish_reason");
    let finish_reason = finish_reason_raw
        .and_then(|v| v.as_str())
        .filter(|s| s.len() <= 128);
    generation_record(
        text,
        Generation {
            finish_reason,
            finish_invalid: finish_reason_raw.is_some_and(|v| !v.is_null())
                && finish_reason.is_none(),
            tokens_reported,
            stream_deltas: None,
            max_tokens,
            image_min_tokens,
            response_sha256: usnm_ocr_contract::boinc::sha256(resp),
            response_bytes: resp.len(),
            guard: None,
        },
    )
}

/// How one completion ended, for its generation record.
struct Generation<'a> {
    finish_reason: Option<&'a str>,
    finish_invalid: bool,
    tokens_reported: Option<u32>,
    /// Text events in a stream: an estimate of the tokens when a stopped
    /// reply never reached its usage event.
    stream_deltas: Option<u32>,
    max_tokens: u32,
    image_min_tokens: Option<u32>,
    response_sha256: String,
    response_bytes: usize,
    /// Under the loop guard, whether it stopped the generation.
    guard: Option<bool>,
}

/// The reading and its generation record. Without the guard the reading is
/// the raw text as read; with it, the raw text cut by the `stop` rule.
fn generation_record(text: &str, g: Generation<'_>) -> anyhow::Result<(String, u32, String)> {
    let tokens = g.tokens_reported.or(g.stream_deltas).unwrap_or(0);
    let cut = g.guard.and_then(|_| loop_cut(text));
    let (cleaned, over_size_limit) = clean_reading_cut(cut.as_deref().unwrap_or(text));
    let mut flags = Vec::new();
    if g.finish_invalid {
        flags.push("invalid_or_oversized_finish_reason");
    }
    let budget_exhausted = tokens >= g.max_tokens || g.finish_reason == Some("length");
    if budget_exhausted {
        flags.push("completion_token_budget_exhausted");
    }
    let tail = tail_repetition(text);
    if tail.is_some() {
        flags.push("tail_periodic_repetition");
        if budget_exhausted {
            flags.push("repetition_loop_at_token_budget");
        }
    }
    if cut.is_some() {
        flags.push("repetition_loop_guard_cut");
    }
    if over_size_limit {
        flags.push(CUT_AT_SIZE_LIMIT);
    }
    if cleaned.is_empty() {
        flags.push("empty_reading");
    } else if cleaned.replace("[?]", "").trim().is_empty() {
        flags.push("uncertainty_only");
    }
    let mut previous = None;
    let mut run = 0;
    let mut longest_run = 0;
    for token in text.split_whitespace() {
        run = if previous == Some(token) { run + 1 } else { 1 };
        longest_run = longest_run.max(run);
        previous = Some(token);
    }
    let duplicate_lines = text
        .lines()
        .zip(text.lines().skip(1))
        .any(|(a, b)| !a.trim().is_empty() && a.trim() == b.trim());
    if duplicate_lines {
        flags.push("consecutive_duplicate_lines");
    }
    let mut record = serde_json::json!({
        "schema": 2,
        "finish_reason": g.finish_reason,
        "completion_tokens_reported": g.tokens_reported,
        "max_tokens_requested": g.max_tokens,
        "stop_strings_requested": [],
        "repetition_penalty_requested": null,
        "image_min_tokens_requested": g.image_min_tokens,
        "response_sha256": g.response_sha256,
        "response_bytes": g.response_bytes,
        "raw_content_sha256": usnm_ocr_contract::boinc::sha256(text.as_bytes()),
        "raw_content_bytes": text.len(),
        "cleaning_changed_content": text != cleaned,
        "longest_identical_token_run": longest_run,
        "repetition_scope": "raw_content_before_cleaning",
        "tail_repetition": tail.map(|(period, span)| serde_json::json!({"period_chars": period, "span_chars": span})),
        "generation_flags": flags,
        "scientific_acceptance": "not_established_by_generation_metadata",
    });
    if let Some(stopped) = g.guard {
        record["schema"] = 3.into();
        record["loop_guard"] = serde_json::json!({"rule": "stop", "stopped_generation": stopped, "stream_deltas": g.stream_deltas});
    }
    Ok((cleaned, tokens, serde_json::to_string(&record)?))
}

pub(crate) struct Server {
    child: Child,
    pub(crate) port: u16,
    pub(crate) log_path: PathBuf,
    control: BoincControl,
}

impl Drop for Server {
    /// SIGTERM, up to [`shutdown::SHUTDOWN_GRACE`] to exit, then SIGKILL; always reaped and never
    /// waited on forever (see [`shutdown`]).
    fn drop(&mut self) {
        self.control.set_child_pgid(None);
        shutdown::stop_and_log(&mut self.child, shutdown::SHUTDOWN_GRACE);
    }
}

impl Server {
    /// Whether the `llama-server` process has ended, however it ended.
    pub(crate) fn has_exited(&mut self) -> bool {
        !matches!(shutdown::try_reap(&mut self.child), Ok(None))
    }

    /// Starts `llama-server` on a free port. The port is free when chosen but not held, so
    /// another process can take it before the server binds; a server that exits for that reason
    /// is started again on another port, up to [`PORT_ATTEMPTS`] times. All attempts share one
    /// `load_deadline` of unsuspended time, so a retry cannot stretch the caller's budget.
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn start(
        work: &Path,
        server_bin: &Path,
        model_path: &Path,
        mmproj_path: &Path,
        gpu: &GpuState,
        threads: u32,
        load_deadline: Duration,
        image_min_tokens: Option<u32>,
        ctx_size: u32,
        parallel: u32,
        control: &BoincControl,
    ) -> anyhow::Result<(Self, u64)> {
        let mut attempt = 1;
        let mut active_elapsed = Duration::ZERO;
        loop {
            let port = free_port()?;
            match Self::start_on(
                port,
                &mut active_elapsed,
                work,
                server_bin,
                model_path,
                mmproj_path,
                gpu,
                threads,
                load_deadline,
                image_min_tokens,
                ctx_size,
                parallel,
                control,
            ) {
                Err(e)
                    if attempt < PORT_ATTEMPTS
                        && active_elapsed <= load_deadline
                        && e.downcast_ref::<PortTaken>().is_some() =>
                {
                    eprintln!("{e}; starting llama-server again on another port");
                    attempt += 1;
                }
                other => return other,
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn start_on(
        port: u16,
        active_elapsed: &mut Duration,
        work: &Path,
        server_bin: &Path,
        model_path: &Path,
        mmproj_path: &Path,
        gpu: &GpuState,
        threads: u32,
        load_deadline: Duration,
        image_min_tokens: Option<u32>,
        ctx_size: u32,
        parallel: u32,
        control: &BoincControl,
    ) -> anyhow::Result<(Self, u64)> {
        if let ControlFlow::Break(reason) = control.wait_if_suspended_or_should_exit() {
            bail!("boinc control requested exit ({reason})");
        }
        let log_path = work.join("llama-server.log");
        let log = std::fs::File::create(&log_path)?;
        let log_err = log.try_clone()?;
        ensure!(
            !gpu.partial_offload || (gpu.use_gpu && gpu.vulkan_device.is_some()),
            "NVIDIA 6 GB offload requires an assigned hardware Vulkan GPU"
        );
        let ngl = match (gpu.use_gpu, gpu.partial_offload) {
            (true, true) => NVIDIA_6GB_LAYERS,
            (true, false) => 99,
            (false, _) => 0,
        };
        let mut cmd = Command::new(server_bin);
        cmd.args([
            "-m",
            &model_path.to_string_lossy(),
            "--mmproj",
            &mmproj_path.to_string_lossy(),
            "--host",
            "127.0.0.1",
            "--port",
            &port.to_string(),
            "--ctx-size",
            &ctx_size.to_string(),
            "--temp",
            "0",
            "--seed",
            "42",
            "--parallel",
            &parallel.max(1).to_string(),
            "--no-webui",
            "-ngl",
            &ngl.to_string(),
            "-t",
            &threads.max(1).to_string(),
        ]);
        if parallel > 1 {
            // Requests in flight share the server's decoding batches. Current llama.cpp builds
            // do this by default; page mode does not leave it to the build.
            cmd.arg("--cont-batching");
        }
        if let Some(n) = image_min_tokens {
            cmd.args(["--image-min-tokens", &n.to_string()]);
        }
        if !gpu.use_gpu {
            // Every crop is a new image, so nothing kept from earlier prompts is used again, and
            // the server's cache of them is up to 8 GiB of the host's memory by default.
            cmd.args(["--cache-ram", "0", "--ctx-checkpoints", "0"]);
            // The macOS runtime always carries Metal, and -ngl 0 alone leaves the image projector
            // on it: a CPU class must not use a GPU it wasn't assigned.
            cmd.args(["--device", "none", "--no-mmproj-offload"]);
        }
        if gpu.cpu_projector {
            cmd.arg("--no-mmproj-offload");
        }
        cmd.stdin(Stdio::null())
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err));

        if let Some(dev) = gpu.cuda_device {
            cmd.env("CUDA_VISIBLE_DEVICES", dev.to_string());
        }
        usnm_ocr_quality::slot::apply_gpu_cache_env(&mut cmd, work);
        // --device takes the names --list-devices printed. GGML_VK_VISIBLE_DEVICES would index
        // the unfiltered physical-device list instead, which can include llvmpipe.
        // GPU projectors select their backend separately; a CPU-projector profile keeps it on CPU.
        if let Some(dev) = gpu.vulkan_device {
            let name = format!("Vulkan{dev}");
            cmd.args(["--device", &name]);
            if gpu.cpu_projector {
                cmd.env_remove("MTMD_BACKEND_DEVICE");
            } else {
                cmd.env("MTMD_BACKEND_DEVICE", &name);
            }
        }
        if let Some((var, value)) = library_env(server_bin) {
            cmd.env(var, value);
        }
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt as _;
            cmd.process_group(0);
        }

        let started = Instant::now();
        let child = crate::spawn::spawn(cmd).with_context(|| {
            // `gpu::program_not_started` looks for the first words.
            format!(
                "llama-server did not start: spawning {}",
                server_bin.display()
            )
        })?;
        shutdown::register(&child);
        control.set_child_pgid(Some(child.id()));
        let mut srv = Self {
            child,
            port,
            log_path,
            control: control.clone(),
        };
        loop {
            if let ControlFlow::Break(reason) = control.wait_if_suspended_or_should_exit() {
                bail!("boinc control requested exit ({reason})");
            }
            let step_start = Instant::now();
            let healthy = matches!(
                http_request(port, "GET", "/health", None, &until(Duration::from_secs(2))),
                Ok((200, _))
            );
            // Looked at after the answer: with the server gone, another program on its port gave it.
            if let Some(status) = shutdown::try_reap(&mut srv.child)? {
                control.set_child_pgid(None);
                if !control.is_suspended() {
                    *active_elapsed += step_start.elapsed();
                }
                let log_tail = std::fs::read_to_string(&srv.log_path).unwrap_or_default();
                if port_was_taken(&log_tail) {
                    return Err(PortTaken {
                        port,
                        status: status.to_string(),
                    }
                    .into());
                }
                bail!(exited_before_ready(status.code(), status, &log_tail));
            }
            if healthy {
                return Ok((srv, ms(started)));
            }
            if *active_elapsed > load_deadline {
                let log_tail = std::fs::read_to_string(&srv.log_path).unwrap_or_default();
                bail!(
                    "llama-server did not become healthy in {}s: {}",
                    load_deadline.as_secs(),
                    startup_failure_excerpt(&log_tail, 512)
                );
            }
            std::thread::sleep(Duration::from_millis(200));
            if !control.is_suspended() {
                *active_elapsed += step_start.elapsed();
            }
        }
    }
}

/// What a `llama-server` that ended while it was loading reports. A crash or a refused model comes
/// from a program that ran, so only Windows' own loader codes say that it did not start.
fn exited_before_ready(code: Option<i32>, status: impl std::fmt::Display, log: &str) -> String {
    let did_not_start = if crate::gpu::windows_did_not_load(code) {
        "did not start, "
    } else {
        ""
    };
    format!(
        "llama-server {did_not_start}exited ({status}) before ready: {}",
        startup_failure_excerpt(log, 512)
    )
}

/// What starting `llama-server` needs besides the binary, kept so a crop's retry can start it again.
pub(crate) struct Launch<'a> {
    pub(crate) work: &'a Path,
    pub(crate) model_path: &'a Path,
    pub(crate) mmproj_path: &'a Path,
    pub(crate) gpu: &'a GpuState,
    pub(crate) threads: u32,
    pub(crate) image_min_tokens: Option<u32>,
    /// `--ctx-size`, from the job's request version.
    pub(crate) ctx_size: u32,
    /// `--parallel`: slots, each with `ctx_size / parallel` of the context. One except in page
    /// mode (#1998).
    pub(crate) parallel: u32,
    pub(crate) control: &'a BoincControl,
}

/// The `llama-server` a task talks to: one this app started, which it can start again, or an
/// outside one on a given port (tests), which it cannot.
pub(crate) struct Llama {
    pub(crate) srv: Option<Server>,
    pub(crate) port: u16,
    pub(crate) server_bin: Option<PathBuf>,
}

impl Llama {
    /// Starts the server, replacing any running one. Returns the load time in milliseconds.
    pub(crate) fn start(&mut self, l: &Launch<'_>, load_deadline: Duration) -> anyhow::Result<u64> {
        // The old process goes first: it holds the GPU memory and its log is about to be reused.
        self.srv = None;
        let bin = self
            .server_bin
            .as_deref()
            .context("no llama-server to start")?;
        let (srv, loaded_ms) = Server::start(
            l.work,
            bin,
            l.model_path,
            l.mmproj_path,
            l.gpu,
            l.threads,
            load_deadline,
            l.image_min_tokens,
            l.ctx_size,
            l.parallel,
            l.control,
        )?;
        self.port = srv.port;
        self.srv = Some(srv);
        Ok(loaded_ms)
    }

    /// Starts a fresh server for a retry. A failure to come back is reported as a broken
    /// connection, so it spends a retry like any other. With an outside server there is nothing to
    /// restart and the retry goes to the same port.
    pub(crate) fn restart(
        &mut self,
        l: &Launch<'_>,
        load_deadline: Duration,
    ) -> anyhow::Result<()> {
        if self.server_bin.is_none() {
            return Ok(());
        }
        self.start(l, load_deadline)
            .map(drop)
            .map_err(|e| transport(&format!("llama-server did not restart: {e:#}")))
    }

    /// Whether the server this app started has ended; an outside one is never judged.
    pub(crate) fn has_exited(&mut self) -> bool {
        match (&mut self.srv, &self.server_bin) {
            (Some(srv), _) => srv.has_exited(),
            (None, Some(_)) => true,
            (None, None) => false,
        }
    }
}

#[cfg(test)]
mod guard_tests {
    use super::*;
    use std::io::Cursor;

    /// Windows ends a program it will not load with a code of its own. Every other early exit comes
    /// from a program that ran, whatever its log says.
    #[test]
    fn only_a_windows_loader_code_says_that_the_server_did_not_start() {
        let program = |code: u32, log: &str| {
            let status = format!("exit code: {code:#x}");
            let said = exited_before_ready(Some(code.cast_signed()), status, log);
            assert!(said.contains(" before ready: "), "{said}");
            crate::gpu::program_not_started(&said.to_lowercase())
        };
        assert_eq!(program(0xC0E9_0002, ""), Some("blocked"));
        assert_eq!(program(0xC000_0135, ""), Some("missing"));
        assert_eq!(program(0xC000_0142, ""), Some("not_started"));
        let log = "error: failed to open the model (os error 2)";
        for code in [1, 0xC000_0005, 0xC000_0409] {
            assert_eq!(program(code, log), None, "{code:#x}");
        }
        // Ended by a signal.
        let said = exited_before_ready(None, "signal: 11 (SIGSEGV)", log);
        assert_eq!(crate::gpu::program_not_started(&said), None);
    }

    fn event(delta: &str) -> String {
        let v =
            serde_json::json!({"choices": [{"delta": {"content": delta}, "finish_reason": null}]});
        format!("data: {v}\n\n")
    }

    fn far() -> Duration {
        Duration::from_secs(60)
    }

    fn chunked(body: &str) -> Vec<u8> {
        let mut out = Vec::new();
        for piece in body.as_bytes().chunks(17) {
            out.extend_from_slice(format!("{:x}\r\n", piece.len()).as_bytes());
            out.extend_from_slice(piece);
            out.extend_from_slice(b"\r\n");
        }
        out.extend_from_slice(b"0\r\n\r\n");
        out
    }

    #[test]
    fn a_natural_stop_is_kept_whole() {
        let mut body = ["The ship ", "sailed ", "home."].map(event).concat();
        let end = serde_json::json!({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"completion_tokens": 3}});
        body.push_str(&format!("data: {end}\n\ndata: [DONE]\n\n"));
        let got = read_stream(Cursor::new(body), &far).unwrap();
        assert!(!got.stopped);
        assert_eq!(got.raw, "The ship sailed home.");
        assert_eq!(got.finish_reason.as_deref(), Some("stop"));
        assert_eq!(got.tokens_reported, Some(3));
    }

    #[test]
    fn a_repeating_reading_stops_at_the_first_check_that_sees_it() {
        let body = std::iter::once(event("Head line. "))
            .chain((0..500).map(|_| event("[?] ")))
            .collect::<String>();
        let got = read_stream(Cursor::new(body), &far).unwrap();
        assert!(got.stopped);
        assert_eq!(got.deltas, 16);
        assert!(got.finish_reason.is_none());
        let (text, tokens, metadata) = generation_record(
            &got.raw,
            Generation {
                finish_reason: None,
                finish_invalid: false,
                tokens_reported: got.tokens_reported,
                stream_deltas: Some(got.deltas),
                max_tokens: 1304,
                image_min_tokens: None,
                response_sha256: hex_digest(&got.digest),
                response_bytes: got.bytes,
                guard: Some(true),
            },
        )
        .unwrap();
        assert_eq!(text, "Head line. [?]");
        assert_eq!(tokens, 16);
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(m["schema"], 3);
        assert!(m["completion_tokens_reported"].is_null());
        assert_eq!(m["loop_guard"]["stream_deltas"], 16);
        assert_eq!(m["loop_guard"]["stopped_generation"], true);
        assert!(m["generation_flags"]
            .as_array()
            .unwrap()
            .iter()
            .any(|f| f == "repetition_loop_guard_cut"));
    }

    #[test]
    fn a_repetition_too_short_for_a_check_is_still_cut() {
        let mut body = (0..11).map(|_| event("0123456789 ")).collect::<String>();
        body.push_str("data: [DONE]\n\n");
        let got = read_stream(Cursor::new(body), &far).unwrap();
        assert!(!got.stopped);
        let (text, ..) = generation_record(
            &got.raw,
            Generation {
                finish_reason: Some("stop"),
                finish_invalid: false,
                tokens_reported: got.tokens_reported,
                stream_deltas: Some(got.deltas),
                max_tokens: 1304,
                image_min_tokens: None,
                response_sha256: hex_digest(&got.digest),
                response_bytes: got.bytes,
                guard: Some(false),
            },
        )
        .unwrap();
        assert_eq!(text, "0123456789");
    }

    /// `text` as llama-server streams it: a few letters in each event of about 400 bytes.
    fn token_events(text: &str) -> String {
        let pad = "x".repeat(300);
        let chars: Vec<char> = text.chars().collect();
        let mut body: String = chars
            .chunks(3)
            .map(|c| {
                let delta: String = c.iter().collect();
                let v = serde_json::json!({"id": pad, "choices": [{"delta": {"content": delta}, "finish_reason": null}]});
                format!("data: {v}\n\n")
            })
            .collect();
        let end = serde_json::json!({"choices": [{"delta": {}, "finish_reason": "stop"}]});
        body.push_str(&format!("data: {end}\n\ndata: [DONE]\n\n"));
        body
    }

    fn guarded_record(got: &Streamed) -> (String, serde_json::Value) {
        let (text, _, metadata) = generation_record(
            &got.raw,
            Generation {
                finish_reason: got.finish_reason.as_deref(),
                finish_invalid: false,
                tokens_reported: got.tokens_reported,
                stream_deltas: Some(got.deltas),
                max_tokens: 20000,
                image_min_tokens: None,
                response_sha256: hex_digest(&got.digest),
                response_bytes: got.bytes,
                guard: Some(got.stopped),
            },
        )
        .unwrap();
        (text, serde_json::from_str(&metadata).unwrap())
    }

    fn words(bytes: usize) -> String {
        let all: String = (0..bytes).map(|i| format!("w{i} ")).collect();
        all[..bytes].to_owned()
    }

    #[test]
    fn a_reading_within_the_size_limit_is_read_whole_however_long_its_stream() {
        let text = words(MAX_CROP_TEXT - 1) + ".";
        // One letter in each event, as in scripts that take several tokens for a letter.
        let body = text
            .chars()
            .map(|c| {
                token_events(&c.to_string())
                    .split_once("\n\n")
                    .unwrap()
                    .0
                    .to_owned()
                    + "\n\n"
            })
            .collect::<String>()
            + "data: [DONE]\n\n";
        assert!(body.len() > 2 * 1024 * 1024, "{}", body.len());
        let got = read_stream(Cursor::new(body), &far).unwrap();
        assert!(!got.stopped);
        assert_eq!(got.raw, text);
        assert!(!guarded_record(&got)
            .1
            .to_string()
            .contains(CUT_AT_SIZE_LIMIT));
    }

    #[test]
    fn a_reading_over_the_size_limit_stops_the_stream_and_keeps_what_it_would_have_kept() {
        let text = words(5 * MAX_CROP_TEXT);
        let got = read_stream(Cursor::new(token_events(&text)), &far).unwrap();
        assert!(
            (STOP_TEXT..STOP_TEXT + 8).contains(&got.raw.len()),
            "{}",
            got.raw.len()
        );
        assert!(!got.stopped, "that is the loop guard's word");
        let (kept, record) = guarded_record(&got);
        assert_eq!(kept, clean_reading(&text));
        assert!(record["finish_reason"].is_null());
        assert!(record.to_string().contains(CUT_AT_SIZE_LIMIT));
        // Blanks at either end are not kept, so they don't count.
        let blank: String = (0..STOP_TEXT)
            .map(|i| [' ', '\n', '\t'][i * i % 3])
            .collect();
        let got = read_stream(
            Cursor::new(token_events(&format!("{blank}The end.{blank}"))),
            &far,
        )
        .unwrap();
        assert!(got.raw.contains("The end."));
    }

    #[test]
    fn a_loop_that_starts_just_inside_the_size_limit_is_cut_where_it_starts() {
        // The longest period the guard looks for, in letters of four bytes.
        let period: String = (0..400u32)
            .map(|i| char::from_u32(0x20000 + i).unwrap())
            .collect();
        let head = words(MAX_CROP_TEXT - 100) + "\n";
        let got = read_stream(
            Cursor::new(token_events(&(head.clone() + &period.repeat(20)))),
            &far,
        )
        .unwrap();
        assert!(got.stopped);
        let (kept, record) = guarded_record(&got);
        assert!(kept.starts_with(&head));
        assert!(record.to_string().contains("repetition_loop_guard_cut"));
    }

    #[test]
    fn a_stream_that_just_ends_is_not_a_reading() {
        let e = read_stream(Cursor::new(event("half a rea")), &far).unwrap_err();
        assert!(format!("{e:#}").contains("ended early"));
        assert!(read_stream(Cursor::new(""), &far).is_err());
    }

    #[test]
    fn stream_errors_and_the_deadline_end_the_read() {
        let e = read_stream(Cursor::new("data: {\"error\": {\"code\": 500}}\n\n"), &far);
        assert!(format!("{:#}", e.unwrap_err()).contains("stream error"));
        assert!(read_stream(Cursor::new(event("x")), &|| Duration::ZERO).is_err());
    }

    #[test]
    fn chunked_replies_read_as_a_plain_stream() {
        let body = event("one ") + &event("two") + "data: [DONE]\n\n";
        let wire = chunked(&body);
        let plain = Dechunk {
            inner: Cursor::new(wire),
            left: 0,
            done: false,
        };
        let got = read_stream(BufReader::new(plain), &far).unwrap();
        assert_eq!(got.raw, "one two");
    }

    #[test]
    fn the_connection_closes_when_the_guard_stops_the_read() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            while !seen.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = s.read(&mut buf).unwrap();
                seen.extend_from_slice(&buf[..n]);
            }
            s.write_all(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                .unwrap();
            // A generation that goes on until the client hangs up.
            for _ in 0..100_000 {
                if s.write_all(
                    &chunked(&event("[?] "))[..]
                        .strip_suffix(b"0\r\n\r\n")
                        .map(<[u8]>::to_vec)
                        .unwrap(),
                )
                .is_err()
                {
                    return true;
                }
                std::thread::sleep(Duration::from_millis(1));
            }
            false
        });
        let (text, tokens, _) =
            chat_completion(port, b"png", 4096, None, true, Duration::from_secs(30)).unwrap();
        assert_eq!(text, "[?]");
        assert!(tokens < 64, "stopped early, after {tokens} tokens");
        assert!(server.join().unwrap(), "the client hung up");
    }
}

#[cfg(test)]
mod completion_tests {
    use super::*;

    /// Serves one connection: reads the request, writes `reply` (when given) and closes.
    fn serve_once(reply: Option<&'static [u8]>) -> u16 {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            // The whole request first: closing with unread bytes would reset the connection and
            // discard the reply.
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            let mut want = usize::MAX;
            while seen.len() < want {
                match s.read(&mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => seen.extend_from_slice(&buf[..n]),
                }
                if let Some(sep) = seen.windows(4).position(|w| w == b"\r\n\r\n") {
                    let head = String::from_utf8_lossy(&seen[..sep]).to_ascii_lowercase();
                    let len = head
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length:")?.trim().parse().ok())
                        .unwrap_or(0usize);
                    want = sep + 4 + len;
                }
            }
            if let Some(reply) = reply {
                let _ = s.write_all(reply);
            }
        });
        port
    }

    fn ask(port: u16, guard: bool) -> anyhow::Error {
        chat_completion(port, b"png", 64, None, guard, Duration::from_secs(5)).unwrap_err()
    }

    #[test]
    fn a_connection_that_breaks_is_a_transport_failure_on_both_paths() {
        let cases: [(&str, Option<&'static [u8]>); 5] = [
            ("closed with no reply", None),
            ("garbled status line", Some(b"garbage\r\n\r\n")),
            ("no status line at all", Some(b"\r\n\r\n")),
            ("header cut off", Some(b"HTTP/1.1 200 OK\r\nContent-Ty")),
            (
                "body shorter than its length",
                Some(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{\"choices\""),
            ),
        ];
        for (name, reply) in cases {
            for guard in [false, true] {
                // The guarded path reads the status line first; a short body is the plain path's.
                if guard && name == "body shorter than its length" {
                    continue;
                }
                let e = ask(serve_once(reply), guard);
                assert_eq!(
                    classify(&e),
                    FailureClass::Transport,
                    "{name} (guard {guard}): {e:#}"
                );
            }
        }
    }

    #[test]
    fn a_refused_connection_and_a_stream_that_ends_early_are_transport_failures() {
        let port = {
            let l = TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        for guard in [false, true] {
            assert_eq!(classify(&ask(port, guard)), FailureClass::Transport);
        }
        let partial: &'static [u8] =
            b"HTTP/1.1 200 OK\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"half\"}}]}\n\n";
        let e = ask(serve_once(Some(partial)), true);
        assert_eq!(classify(&e), FailureClass::Transport, "{e:#}");
    }

    #[test]
    fn an_error_status_stays_a_status_when_its_body_is_cut_short_or_garbled() {
        let cases: [&'static [u8]; 3] = [
            b"HTTP/1.1 503 Unavailable\r\nContent-Length: 500\r\n\r\nloading mo",
            b"HTTP/1.1 503 Unavailable\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nbad",
            b"HTTP/1.1 503 Unavailable\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nshort",
        ];
        for reply in cases {
            for guard in [false, true] {
                let e = ask(serve_once(Some(reply)), guard);
                assert_eq!(classify(&e), FailureClass::Status, "guard {guard}: {e:#}");
                assert!(
                    format!("{e:#}").contains("llama-server status 503"),
                    "{e:#}"
                );
            }
        }
    }

    #[test]
    fn a_stream_cut_inside_an_event_is_a_transport_failure() {
        let cut: &'static [u8] =
            b"HTTP/1.1 200 OK\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: {\"choices\":";
        let e = ask(serve_once(Some(cut)), true);
        assert_eq!(classify(&e), FailureClass::Transport, "{e:#}");
        // A finished reply with trailing junk is still a reading.
        let done: &'static [u8] = b"HTTP/1.1 200 OK\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]";
        let (text, ..) = chat_completion(
            serve_once(Some(done)),
            b"png",
            64,
            None,
            true,
            Duration::from_secs(5),
        )
        .unwrap();
        assert_eq!(text, "ok");
    }

    /// A byte now and then must not buy a request more time than it was given in all.
    #[test]
    fn a_reply_that_trickles_in_ends_with_the_time_it_was_given() {
        for guard in [false, true] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            std::thread::spawn(move || {
                let (mut s, _) = listener.accept().unwrap();
                let _ = s.write_all(b"HTTP/1.1 200 OK\r\n\r\ndata: ");
                for _ in 0..200 {
                    std::thread::sleep(Duration::from_millis(50));
                    if s.write_all(b"x").is_err() {
                        return;
                    }
                }
            });
            let from = Instant::now();
            let e = chat_completion(port, b"png", 64, None, guard, Duration::from_millis(600))
                .unwrap_err();
            assert_eq!(classify(&e), FailureClass::Deadline, "guard {guard}: {e:#}");
            assert!(
                from.elapsed() < Duration::from_secs(5),
                "{:?}",
                from.elapsed()
            );
        }
    }

    #[test]
    fn an_error_status_and_a_silent_server_are_never_transport_failures() {
        let refusal: &'static [u8] =
            b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 4\r\n\r\nboom";
        for guard in [false, true] {
            let e = ask(serve_once(Some(refusal)), guard);
            assert_eq!(classify(&e), FailureClass::Status, "{e:#}");
            assert!(format!("{e:#}").contains("llama-server status 500"));
        }
        // Accepts and never answers: the read times out, which is the deadline's business.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        for guard in [false, true] {
            let e = chat_completion(port, b"png", 64, None, guard, Duration::from_millis(300))
                .unwrap_err();
            assert_eq!(classify(&e), FailureClass::Deadline, "{e:#}");
        }
        drop(listener);
        let e = anyhow::Error::new(Deadline);
        assert_eq!(classify(&e), FailureClass::Deadline);
        assert_eq!(
            classify(&anyhow::anyhow!("chat response JSON")),
            FailureClass::Other
        );
    }

    #[test]
    fn a_server_port_is_below_the_ones_the_system_hands_out() {
        let ports: std::collections::HashSet<u16> =
            (0..20).map(|_| free_port_if(|_| true).unwrap()).collect();
        assert!(ports.iter().all(|p| SERVER_PORTS.contains(p)), "{ports:?}");
        assert!(ports.len() > 10, "{ports:?}");

        let mut asked = Vec::new();
        let port = free_port_if(|p| {
            asked.push(p);
            asked.len() == 3
        });
        assert_eq!((asked.len(), port.unwrap()), (3, asked[2]));
    }

    #[test]
    fn with_no_preferred_port_free_the_system_picks_one() {
        let mut asked = 0;
        let port = free_port_if(|_| {
            asked += 1;
            false
        });
        assert_eq!(asked, 100);
        assert_ne!(port.unwrap(), 0);
    }

    #[cfg(unix)]
    fn no_gpu() -> GpuState {
        GpuState {
            cuda_device: None,
            vulkan_device: None,
            free_mb: None,
            used_before_mb: None,
            use_gpu: false,
            partial_offload: false,
            cpu_projector: false,
            nvidia_2b: false,
            device_label: "cpu".into(),
            probe_error: None,
            probe_timed_out: false,
            driver_missing: false,
        }
    }

    #[cfg(unix)]
    #[test]
    fn another_programs_health_answer_does_not_pass_for_a_server_that_ended() {
        use std::io::{Read as _, Write as _};
        let tmp = tempfile::tempdir().unwrap();
        let work = tmp.path();
        let bin = work.join("llama-server");
        // Runs until the other program has its request, then ends.
        usnm_test_support::write_executable(
            &bin,
            "#!/bin/sh\necho $$ > \"$0.tmp\"\nmv \"$0.tmp\" \"$0.pid\"\n\
             while [ ! -e \"$0.end\" ]; do sleep 0.02; done\nexit 23\n",
        )
        .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let (pid_file, end_file) = (work.join("llama-server.pid"), work.join("llama-server.end"));
        let other = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let _ = stream.read(&mut [0; 1024]);
            let pid = loop {
                match std::fs::read_to_string(&pid_file) {
                    Ok(pid) => break pid.trim().to_owned(),
                    Err(_) => std::thread::sleep(Duration::from_millis(5)),
                }
            };
            std::fs::write(&end_file, "").unwrap();
            // Ended: a zombie until the app looks, or gone if the app has looked already.
            loop {
                let ps = std::process::Command::new("ps")
                    .args(["-o", "stat=", "-p", &pid])
                    .output()
                    .unwrap();
                let state = String::from_utf8_lossy(&ps.stdout).trim().to_owned();
                if state.is_empty() || state.starts_with('Z') {
                    break;
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}");
        });
        let mut active = Duration::ZERO;
        let started = Server::start_on(
            port,
            &mut active,
            work,
            &bin,
            &work.join("model.gguf"),
            &work.join("mmproj.gguf"),
            &no_gpu(),
            1,
            Duration::from_secs(30),
            None,
            4096,
            1,
            &BoincControl::start(work),
        );
        other.join().unwrap();
        let Err(error) = started else {
            panic!("the other program's answer must not count");
        };
        assert!(error.to_string().contains("before ready"), "{error:#}");
        assert!(active > Duration::ZERO);
    }

    #[cfg(unix)]
    #[test]
    fn server_launch_uses_partial_layers_and_cpu_projector_only_for_the_explicit_profiles() {
        let tmp = tempfile::tempdir().unwrap();
        let work = tmp.path();
        let bin = work.join("llama-server");
        usnm_test_support::write_executable(
            &bin,
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$0.args\"\n\
             printf '%s' \"${MTMD_BACKEND_DEVICE-unset}\" > \"$0.device\"\nexit 23\n",
        )
        .unwrap();
        let control = BoincControl::start(work);
        // (GPU, partial offload, CPU projector): full offload; the NVIDIA 6 GB profile; Intel 8B,
        // whose layers all stay on the GPU while the projector runs on the CPU; no GPU at all.
        for (use_gpu, partial, cpu_projector) in [
            (true, false, false),
            (true, true, true),
            (true, false, true),
            (false, false, false),
        ] {
            let gpu = GpuState {
                cuda_device: None,
                vulkan_device: use_gpu.then_some(3),
                free_mb: Some(5600),
                used_before_mb: None,
                use_gpu,
                partial_offload: partial,
                cpu_projector,
                nvidia_2b: false,
                device_label: "vulkan".into(),
                probe_error: None,
                probe_timed_out: false,
                driver_missing: false,
            };
            let result = Server::start(
                work,
                &bin,
                &work.join("model.gguf"),
                &work.join("mmproj.gguf"),
                &gpu,
                2,
                Duration::from_secs(2),
                None,
                // The context comes from the job's request version (4096, or 16384 for 5).
                if partial { 4096 } else { 16_384 },
                1,
                &control,
            );
            let error = match result {
                Ok(_) => panic!("fixture server must exit before becoming ready"),
                Err(error) => error,
            };
            assert!(error.to_string().contains("before ready"));
            let text = std::fs::read_to_string(bin.with_extension("args")).unwrap();
            let args: Vec<_> = text.lines().collect();
            let value = |name| args[args.iter().position(|arg| *arg == name).unwrap() + 1];
            // Only a CPU launch turns off the prompt cache, which would grow in host memory.
            assert_eq!(args.contains(&"--cache-ram"), !use_gpu);
            assert_eq!(args.contains(&"--ctx-checkpoints"), !use_gpu);
            if !use_gpu {
                assert_eq!(value("-ngl"), "0");
                assert_eq!(value("-t"), "2");
                assert_eq!(value("--cache-ram"), "0");
                assert_eq!(value("--ctx-checkpoints"), "0");
                assert_eq!(value("--device"), "none");
                assert!(args.contains(&"--no-mmproj-offload"));
                continue;
            }
            assert_eq!(value("-ngl"), if partial { "24" } else { "99" });
            assert_eq!(value("--ctx-size"), if partial { "4096" } else { "16384" });
            assert_eq!(value("--device"), "Vulkan3");
            assert_eq!(args.contains(&"--no-mmproj-offload"), cpu_projector);
            assert_eq!(
                std::fs::read_to_string(bin.with_extension("device")).unwrap(),
                if cpu_projector { "unset" } else { "Vulkan3" }
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn port_retries_share_one_load_budget() {
        let tmp = tempfile::tempdir().unwrap();
        let work = tmp.path();
        let bin = work.join("llama-server");
        // Every launch finds its port taken after 0.6 s: inside a 1.2 s budget alone, not twice.
        usnm_test_support::write_executable(
            &bin,
            "#!/bin/sh\necho launch >> \"$0.launches\"\nsleep 0.6\n\
             echo \"couldn't bind HTTP server socket\" >&2\nexit 1\n",
        )
        .unwrap();
        let control = BoincControl::start(work);
        let gpu = no_gpu();
        // The time a failed launch used is not given back to the next one, so the attempts stop
        // short of PORT_ATTEMPTS; a budget large enough for all of them allows every attempt.
        for (budget, enough) in [
            (Duration::from_millis(1200), false),
            (Duration::from_secs(30), true),
        ] {
            let _ = std::fs::remove_file(bin.with_extension("launches"));
            let result = Server::start(
                work,
                &bin,
                &work.join("model.gguf"),
                &work.join("mmproj.gguf"),
                &gpu,
                1,
                budget,
                None,
                4096,
                1,
                &control,
            );
            let error = match result {
                Ok(_) => panic!("fixture server must never become ready"),
                Err(error) => error,
            };
            let launches = std::fs::read_to_string(bin.with_extension("launches")).unwrap();
            let launches = launches.lines().count() as u32;
            if enough {
                assert!(error.downcast_ref::<PortTaken>().is_some(), "{error:#}");
                assert_eq!(launches, PORT_ATTEMPTS);
            } else {
                assert!(
                    launches < PORT_ATTEMPTS,
                    "{launches} launches in {budget:?}: {error:#}"
                );
            }
        }
    }

    #[test]
    fn preserves_length_stop_and_labels_repetition_without_rewriting_reading() {
        let response = br#"{"choices":[{"message":{"content":"word\nword\nword"},"finish_reason":"length"}],"usage":{"completion_tokens":12}}"#;
        let (text, tokens, metadata) = parse_completion(response, 20, None).unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(text, "word\nword\nword");
        assert_eq!(tokens, 12);
        assert_eq!(m["finish_reason"], "length");
        assert_eq!(m["longest_identical_token_run"], 3);
        assert_eq!(
            m["response_sha256"],
            usnm_ocr_contract::boinc::sha256(response)
        );
        assert_eq!(
            m["generation_flags"],
            serde_json::json!([
                "completion_token_budget_exhausted",
                "consecutive_duplicate_lines"
            ])
        );
    }

    #[test]
    fn missing_finish_or_usage_stays_unknown_not_successful_stop() {
        let (text, tokens, metadata) = parse_completion(
            br#"{"choices":[{"message":{"content":" [?] [?] "}}]}"#,
            20,
            None,
        )
        .unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(text, "[?] [?]");
        assert_eq!(tokens, 0);
        assert!(m["finish_reason"].is_null());
        assert!(m["completion_tokens_reported"].is_null());
        assert_eq!(
            m["generation_flags"],
            serde_json::json!(["uncertainty_only"])
        );
        assert_eq!(m["cleaning_changed_content"], true);
    }

    #[test]
    fn unexpected_metadata_is_bounded_and_not_a_successful_stop() {
        let response = serde_json::to_vec(&serde_json::json!({
            "choices": [{"message": {"content": "kept"}, "finish_reason": "x".repeat(8192)}],
            "usage": {"completion_tokens": "x".repeat(8192)}
        }))
        .unwrap();
        let (text, _, metadata) = parse_completion(&response, 20, None).unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(text, "kept");
        assert!(metadata.len() < 2048);
        assert!(m["finish_reason"].is_null());
        assert!(m["completion_tokens_reported"].is_null());
        assert_eq!(
            m["generation_flags"],
            serde_json::json!(["invalid_or_oversized_finish_reason"])
        );
        assert_eq!(
            m["response_sha256"],
            usnm_ocr_contract::boinc::sha256(&response)
        );
    }

    #[test]
    fn repetition_after_reading_size_limit_is_still_diagnosed() {
        let prefix: String = (0..2000).map(|i| format!("word{i} ")).collect();
        assert!(prefix.len() > MAX_CROP_TEXT);
        let raw = format!("{prefix}\n{}", "tailword\n".repeat(50));
        let response = serde_json::to_vec(&serde_json::json!({
            "choices": [{"message": {"content": raw}, "finish_reason": "stop"}]
        }))
        .unwrap();
        let (reading, _, metadata) = parse_completion(&response, 20000, None).unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(reading, clean_reading(&raw));
        assert!(!reading.contains("tailword"));
        assert_eq!(m["longest_identical_token_run"], 50);
        assert_eq!(m["repetition_scope"], "raw_content_before_cleaning");
        assert_eq!(
            m["generation_flags"],
            serde_json::json!([
                "tail_periodic_repetition",
                "reading_cut_at_size_limit",
                "consecutive_duplicate_lines"
            ])
        );
        assert!(cut_at_size_limit(&metadata));
        assert_eq!(m["raw_content_bytes"], raw.len());
        assert_eq!(m["cleaning_changed_content"], true);
    }

    #[test]
    fn only_a_reading_over_the_size_limit_after_cleaning_is_flagged_as_cut() {
        let flagged = |content: &str| {
            let response = serde_json::to_vec(&serde_json::json!({
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}]
            }))
            .unwrap();
            let (reading, _, metadata) = parse_completion(&response, 20000, None).unwrap();
            assert!(reading.len() <= MAX_CROP_TEXT);
            cut_at_size_limit(&metadata)
        };
        // Exactly at the limit is whole, and so is one that only its surrounding blanks put over.
        assert!(!flagged(&"a".repeat(MAX_CROP_TEXT)));
        assert!(!flagged(&format!("  {}\n\n", "a".repeat(MAX_CROP_TEXT))));
        assert!(flagged(&"a".repeat(MAX_CROP_TEXT + 1)));
        // Cut on a character boundary: the reading is shorter than the limit, and still flagged.
        assert!(flagged(&"é".repeat(MAX_CROP_TEXT / 2 + 1)));
        assert!(!cut_at_size_limit("not a record"));
    }

    fn completion(content: &str, finish: &str, tokens: u32) -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!({
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"completion_tokens": tokens}
        }))
        .unwrap()
    }

    #[test]
    fn loop_to_the_token_budget_is_labelled_and_kept_verbatim() {
        // The 1.14 NVIDIA reading of a clean Yiddish crop (#529 benchmark, job 87a106ca…, c10).
        let raw = format!("שְׁפָרִים,{}", " אֵיזֶר עַרְבְּעַיִם,".repeat(33));
        let (reading, _, metadata) =
            parse_completion(&completion(&raw, "length", 844), 844, None).unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(reading, raw.trim());
        assert_eq!(
            m["generation_flags"],
            serde_json::json!([
                "completion_token_budget_exhausted",
                "tail_periodic_repetition",
                "repetition_loop_at_token_budget"
            ])
        );
        assert_eq!(m["tail_repetition"]["period_chars"], 21);
        assert!(m["image_min_tokens_requested"].is_null());
    }

    #[test]
    fn repeated_print_that_stops_is_not_a_loop() {
        // A shelf of book spines, read to a natural stop.
        let raw = "SHAKESPEARE'S\nWORKS\n".repeat(6);
        let (_, _, metadata) =
            parse_completion(&completion(&raw, "stop", 80), 1474, Some(1024)).unwrap();
        let m: serde_json::Value = serde_json::from_str(&metadata).unwrap();
        assert_eq!(
            m["generation_flags"],
            serde_json::json!(["tail_periodic_repetition"])
        );
        assert_eq!(m["image_min_tokens_requested"], 1024);
    }

    #[test]
    fn each_request_version_sends_its_own_prompt_in_its_own_place() {
        use usnm_ocr_contract::qwen::{PROMPT, PROMPT_VERSION_LOOP_GUARD, PROMPT_VERSION_XIAOMI};
        for v in [PROMPT_VERSION, PROMPT_VERSION_LOOP_GUARD] {
            let r = request_json(b"png", v, 300);
            let content = &r["messages"][0]["content"];
            assert_eq!(content[0]["type"], "image_url");
            assert_eq!(content[1]["text"], PROMPT);
            assert!(r.get("chat_template_kwargs").is_none());
            assert_eq!(r["max_tokens"], 300);
        }
        let r = request_json(b"png", PROMPT_VERSION_XIAOMI, 2048);
        let content = &r["messages"][0]["content"];
        assert_eq!(content[0]["type"], "text");
        assert_eq!(content[0]["text"], "Extract the text in the image.");
        assert_eq!(content[1]["type"], "image_url");
        assert_eq!(r["chat_template_kwargs"]["enable_thinking"], false);
        assert_eq!(
            (r["temperature"].as_f64(), r["seed"].as_u64()),
            (Some(0.0), Some(42))
        );
        assert_eq!(r["max_tokens"], 2048);
    }
}
