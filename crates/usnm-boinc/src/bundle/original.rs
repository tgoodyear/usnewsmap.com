//! Bundles whose scans are joined at download time (docs/boinc/apps/ocr-bundles.md,
//! "Bundles from the originals").
//!
//! A bundle's `pages` input is its scans end to end, so the file in the download tree is a second
//! copy of scans the kept store already holds. For a bundle whose pages all read their original
//! in place, submit can instead write a recipe, `<project>/bundle-scans/<fan-out>/<id>_pages.json`:
//! the originals in order, with their sizes. The web server hands a request for a file that has a
//! recipe to `usnm-boinc bundle-pages serve`, which sends the originals one after another. The
//! name, size, checksum and bytes a worker sees are the same.
//!
//! The recipes name paths on the server, so they are outside every directory the web server
//! serves. Nobody but submit writes them.
use crate::{atomic_download, open_regular, read};
use anyhow::{bail, ensure, Context};
use md5::{Digest, Md5};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
    path::{Component, Path, PathBuf},
    sync::mpsc,
    time::Duration,
};
use usnm_ocr_contract::boinc;

/// The project's directory of recipes.
pub const RECIPES: &str = "bundle-scans";
const MAX_RECIPE: usize = 1 << 20;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Recipe {
    pub v: u32,
    pub bytes: u64,
    pub md5: String,
    pub scans: Vec<Scan>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scan {
    pub path: PathBuf,
    pub bytes: u64,
    pub sha256: String,
}

/// Whether stock `create_work` takes an input's size and MD5 from the `.md5` file beside it. If
/// it did not, it would read the empty file that stands in for the scans. Anything but one plain
/// setting that is on counts as off: the bundle then gets its full file.
pub(super) fn reads_md5_files(project: &Path) -> bool {
    std::fs::read_to_string(project.join("config.xml"))
        .is_ok_and(|config| md5_setting(&config).unwrap_or(false))
}

/// `<cache_md5_info>` in `config`, or None if the file is not well formed or has it twice.
fn md5_setting(config: &str) -> Option<bool> {
    use quick_xml::{events::Event, Reader};
    const NAME: &str = "cache_md5_info";
    let mut reader = Reader::from_str(config);
    let (mut inside, mut found, mut text) = (false, 0, String::new());
    loop {
        match reader.read_event().ok()? {
            Event::Start(e) if e.name().as_ref() == NAME => {
                found += 1;
                inside = true;
            }
            Event::Empty(e) if e.name().as_ref() == NAME => {
                found += 1;
                text.push('1');
            }
            Event::End(e) if e.name().as_ref() == NAME => inside = false,
            Event::Text(t) if inside => {
                text.push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0));
            }
            Event::Eof => break,
            _ if inside => return None,
            _ => {}
        }
    }
    (found == 1 && !inside).then(|| text.trim() == "1")
}

/// `file`, a path in the project's download tree, relative to that tree.
fn name_in(project: &Path, file: &Path) -> anyhow::Result<PathBuf> {
    let name = file
        .strip_prefix(project.join("download"))
        .with_context(|| format!("{} is not in the download tree", file.display()))?;
    checked(name)?;
    Ok(name.to_owned())
}

/// `[<fan-out>/]<64 hex>_pages`, and nothing else.
fn checked(name: &Path) -> anyhow::Result<()> {
    let parts: Vec<&str> = name
        .components()
        .map(|c| match c {
            Component::Normal(part) => part.to_str(),
            _ => None,
        })
        .collect::<Option<_>>()
        .context("not a bundle's file")?;
    let (fan, file) = match parts[..] {
        [file] => ("0", file),
        [fan, file] => (fan, file),
        _ => bail!("not a bundle's file"),
    };
    ensure!(
        (1..=4).contains(&fan.len())
            && fan.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            && file.strip_suffix("_pages").is_some_and(boinc::is_sha256),
        "not a bundle's file"
    );
    Ok(())
}

fn recipe_path(project: &Path, name: &Path) -> anyhow::Result<PathBuf> {
    checked(name)?;
    let mut path = project.join(RECIPES).join(name).into_os_string();
    path.push(".json");
    Ok(path.into())
}

fn load(project: &Path, name: &Path) -> anyhow::Result<Option<Recipe>> {
    let path = recipe_path(project, name)?;
    if !path.try_exists()? {
        return Ok(None);
    }
    let recipe: Recipe = serde_json::from_slice(&read(&path, MAX_RECIPE)?)?;
    ensure!(recipe.v == 1, "a later version of recipe");
    ensure!(
        !recipe.scans.is_empty()
            && recipe
                .scans
                .iter()
                .try_fold(0u64, |n, s| n.checked_add(s.bytes))
                == Some(recipe.bytes),
        "the recipe's sizes do not add up"
    );
    Ok(Some(recipe))
}

/// The files that stand in for a bundle's `pages` while `create_work` runs. Dropping it removes
/// them: the recipe answers from then on. A full file that a restore has put there since stays.
///
/// The `.joined` file tells the front proxy, which cannot see a file's size, to leave the bundle
/// to Apache. It is there before the empty file and goes after it, so also when submit is killed.
pub(super) struct StandIn(PathBuf);

impl Drop for StandIn {
    fn drop(&mut self) {
        if std::fs::metadata(&self.0).is_ok_and(|m| m.len() > 0) {
            return;
        }
        for path in [
            beside(&self.0, ".md5"),
            self.0.clone(),
            beside(&self.0, ".joined"),
        ] {
            if let Err(e) = std::fs::remove_file(&path) {
                eprintln!("cannot remove {}: {e}", path.display());
            }
        }
    }
}

fn beside(file: &Path, ending: &str) -> PathBuf {
    let mut path = file.as_os_str().to_owned();
    path.push(ending);
    path.into()
}

/// Publishes the bundle file `file` as a recipe of `scans`, whose joined bytes are `bytes`.
pub(super) fn publish(
    project: &Path,
    file: &Path,
    scans: Vec<Scan>,
    bytes: &[u8],
) -> anyhow::Result<StandIn> {
    let recipe = Recipe {
        v: 1,
        bytes: bytes.len() as u64,
        md5: Md5::digest(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect(),
        scans,
    };
    let path = recipe_path(project, &name_in(project, file)?)?;
    atomic_download(&path, &serde_json::to_vec_pretty(&recipe)?)?;
    atomic_download(&beside(file, ".joined"), b"")?;
    // create_work needs the name to exist, and a .md5 file no older than it.
    atomic_download(file, b"")?;
    let stand_in = StandIn(file.to_owned());
    let line = format!("{} {}\n", recipe.md5, recipe.bytes);
    atomic_download(&beside(file, ".md5"), line.as_bytes())?;
    Ok(stand_in)
}

/// Every scan of `recipe`, opened, with the size it had when the bundle was made.
fn open(recipe: &Recipe) -> anyhow::Result<Vec<(File, u64)>> {
    recipe
        .scans
        .iter()
        .map(|scan| {
            ensure!(
                scan.path.is_absolute()
                    && !scan.path.components().any(|c| c == Component::ParentDir)
                    && scan
                        .path
                        .extension()
                        .is_some_and(|e| e == "jp2" || e == "jpg"),
                "{} is not a scan's path",
                scan.path.display()
            );
            let file = open_regular(&scan.path)
                .with_context(|| format!("opening {}", scan.path.display()))?;
            ensure!(
                file.metadata()?.len() == scan.bytes,
                "{} is not the size it had",
                scan.path.display()
            );
            Ok((file, scan.bytes))
        })
        .collect()
}

/// The most read from a scan at once.
const CHUNK: u64 = 256 * 1024;

/// Sends `length` bytes of the joined scans from `start` on. The scans are read on a thread of
/// their own, because a read from a mount that stops answering cannot be cancelled. If the next
/// bytes take longer than `wait`, the response ends early: the client sees a short file and asks
/// for the rest later. A slow client is not held to `wait`.
fn send<R: Read + Seek + Send + 'static>(
    scans: Vec<(R, u64)>,
    start: u64,
    length: u64,
    wait: Duration,
    out: &mut impl Write,
) -> anyhow::Result<()> {
    let (chunks, next) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        if let Err(e) = read_joined(scans, start, length, &chunks) {
            let _ = chunks.send(Err(e));
        }
    });
    let mut left = length;
    while left > 0 {
        let chunk = next
            .recv_timeout(wait)
            .context("the kept store stopped answering")??;
        out.write_all(&chunk)?;
        left -= chunk.len() as u64;
    }
    out.flush()?;
    Ok(())
}

/// Hands the bytes on in order, until they are all read or nobody takes them any more.
fn read_joined<R: Read + Seek>(
    scans: Vec<(R, u64)>,
    mut start: u64,
    mut length: u64,
    chunks: &mpsc::SyncSender<anyhow::Result<Vec<u8>>>,
) -> anyhow::Result<()> {
    for (mut file, bytes) in scans {
        if length == 0 {
            break;
        }
        if start >= bytes {
            start -= bytes;
            continue;
        }
        file.seek(SeekFrom::Start(start))?;
        let mut wanted = length.min(bytes - start);
        length -= wanted;
        start = 0;
        while wanted > 0 {
            let mut chunk = vec![0; wanted.min(CHUNK) as usize];
            // Too few bytes: stop, so that the client sees a short file and not a wrong one.
            file.read_exact(&mut chunk).context("a scan ended early")?;
            wanted -= chunk.len() as u64;
            if chunks.send(Ok(chunk)).is_err() {
                return Ok(());
            }
        }
    }
    Ok(())
}

/// What a `Range` header asks of a file of `size` bytes.
#[derive(Debug, PartialEq, Eq)]
enum Part {
    /// No range, or one that may be answered with the whole file.
    Whole,
    /// First and last byte.
    From(u64, u64),
    Beyond,
}

fn part(range: Option<&str>, size: u64) -> Part {
    let Some((first, last)) = range
        .and_then(|r| r.trim().strip_prefix("bytes="))
        .and_then(|r| r.split_once('-'))
    else {
        return Part::Whole;
    };
    let number = |s: &str| match s.bytes().all(|b| b.is_ascii_digit()) {
        true => s.parse::<u64>().ok(),
        false => None,
    };
    match (number(first), last.is_empty(), number(last)) {
        (Some(first), true, _) if first < size => Part::From(first, size - 1),
        (Some(first), false, Some(last)) if first <= last && first < size => {
            Part::From(first, last.min(size - 1))
        }
        (Some(first), true, _) if first >= size => Part::Beyond,
        (Some(first), false, Some(last)) if first <= last => Part::Beyond,
        // The last n bytes, several ranges, or no range at all: the whole file is a right answer.
        _ => Part::Whole,
    }
}

/// One CGI request, as the web server describes it.
pub struct Request<'a> {
    pub method: &'a str,
    /// `PATH_INFO`: `/<fan-out>/<id>_pages`.
    pub path: &'a str,
    pub range: Option<&'a str>,
}

/// How long one request waits for the kept store to open its scans.
const OPEN_WAIT: Duration = Duration::from_secs(10);
/// How long a response that has started waits for the next bytes from the kept store.
const READ_WAIT: Duration = Duration::from_secs(30);

/// Answers `request` on `out`. Every scan is opened before the first header goes out, so one that
/// is missing gives 503, on which a BOINC client tries again later, and never wrong bytes.
pub fn serve(project: &Path, request: &Request, out: &mut impl Write) -> anyhow::Result<()> {
    let head = match request.method {
        "GET" => false,
        "HEAD" => true,
        _ => return refuse(out, "405 Method Not Allowed", "Allow: GET, HEAD\r\n"),
    };
    let name = Path::new(request.path.trim_start_matches('/'));
    if checked(name).is_err() {
        return refuse(out, "404 Not Found", "");
    }
    let opened = load(project, name).and_then(|recipe| match recipe {
        Some(recipe) => {
            let size = recipe.bytes;
            // A mount that stops answering must not keep the web server's workers.
            let scans = crate::scan_share::bounded(OPEN_WAIT, move || open(&recipe))
                .context("the kept store did not answer")??;
            Ok(Some((scans, size)))
        }
        None => Ok(None),
    });
    let (scans, size) = match opened {
        Ok(Some(opened)) => opened,
        Ok(None) => return refuse(out, "404 Not Found", ""),
        Err(e) => {
            // The web server's error log: the reason, which names a path, stays on the server.
            eprintln!("bundle-pages {}: {e:#}", request.path);
            return refuse(out, "503 Service Unavailable", "Retry-After: 600\r\n");
        }
    };
    let (status, start, length, range) = match part(request.range, size) {
        Part::Whole => ("200 OK", 0, size, String::new()),
        Part::From(first, last) => (
            "206 Partial Content",
            first,
            last - first + 1,
            format!("Content-Range: bytes {first}-{last}/{size}\r\n"),
        ),
        Part::Beyond => {
            let range = format!("Content-Range: bytes */{size}\r\n");
            return refuse(out, "416 Range Not Satisfiable", &range);
        }
    };
    write!(
        out,
        "Status: {status}\r\nContent-Type: application/octet-stream\r\nAccept-Ranges: bytes\r\n\
         Content-Length: {length}\r\n{range}\r\n"
    )?;
    if head {
        out.flush()?;
        return Ok(());
    }
    send(scans, start, length, READ_WAIT, out)
}

fn refuse(out: &mut impl Write, status: &str, headers: &str) -> anyhow::Result<()> {
    write!(
        out,
        "Status: {status}\r\nContent-Type: text/plain\r\n{headers}\r\n{status}\n"
    )?;
    Ok(out.flush()?)
}

/// Writes the full download file of each recipe in `needed` that has none, checked against its
/// MD5, for a return to a server image that does not know recipes. `needed` holds file names,
/// `<id>_pages`: recipes outlive their jobs, and a finished job's file is not wanted back.
/// Returns the files written and the ones that failed; a needed name without a recipe is neither.
pub fn restore(project: &Path, needed: &BTreeSet<String>) -> anyhow::Result<(usize, usize)> {
    let project = project.canonicalize()?;
    // No bundle was ever made from its originals.
    if !project.join(RECIPES).try_exists()? {
        return Ok((0, 0));
    }
    let (mut written, mut failed) = (0, 0);
    let mut dirs = vec![project.join(RECIPES)];
    while let Some(dir) = dirs.pop() {
        for entry in std::fs::read_dir(&dir)? {
            let path = entry?.path();
            if path.is_dir() {
                dirs.push(path);
                continue;
            }
            let name = path.strip_prefix(project.join(RECIPES))?.with_extension("");
            // A temporary file of a submit that is running.
            if checked(&name).is_err() {
                continue;
            }
            let file = name.file_name().and_then(|f| f.to_str());
            if !file.is_some_and(|f| needed.contains(f)) {
                continue;
            }
            match restore_one(&project, &name) {
                Ok(true) => written += 1,
                Ok(false) => {}
                Err(e) => {
                    eprintln!("{}: {e:#}", name.display());
                    failed += 1;
                }
            }
        }
    }
    Ok((written, failed))
}

/// Takes away the mark a killed submit left beside `file`, now that `file` is the whole bundle, so
/// that the front proxy sends it itself again.
pub(super) fn is_whole(file: &Path) -> anyhow::Result<()> {
    match std::fs::remove_file(beside(file, ".joined")) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.into()),
        _ => Ok(()),
    }
}

fn restore_one(project: &Path, name: &Path) -> anyhow::Result<bool> {
    let file = project.join("download").join(name);
    let recipe = load(project, name)?.context("the recipe is gone")?;
    if std::fs::metadata(&file).is_ok_and(|m| m.len() == recipe.bytes) {
        is_whole(&file)?;
        return Ok(false);
    }
    let mut bytes = Vec::new();
    send(open(&recipe)?, 0, recipe.bytes, READ_WAIT, &mut bytes)?;
    let md5: String = Md5::digest(&bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    ensure!(
        md5 == recipe.md5,
        "a scan is not the one the bundle was made from"
    );
    atomic_download(&file, &bytes)?;
    is_whole(&file)?;
    Ok(true)
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    const ID: &str = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff";

    fn project() -> (tempfile::TempDir, PathBuf, PathBuf) {
        let tmp = tempfile::tempdir().unwrap();
        let project = tmp.path().canonicalize().unwrap();
        let scans = ["abcd", "", "efghij"].iter().enumerate().map(|(i, text)| {
            let path = project.join(format!("{i}.jp2"));
            std::fs::write(&path, text).unwrap();
            Scan {
                path,
                bytes: text.len() as u64,
                sha256: boinc::sha256(text.as_bytes()),
            }
        });
        let file = project.join(format!("download/1f/{ID}_pages"));
        let scans = scans.collect();
        let stand_in = publish(&project, &file, scans, b"abcdefghij").unwrap();
        assert_eq!(std::fs::read(&file).unwrap(), b"");
        assert_eq!(
            std::fs::read_to_string(beside(&file, ".md5")).unwrap(),
            "a925576942e94b2ef57a066101b48876 10\n"
        );
        assert!(beside(&file, ".joined").exists());
        drop(stand_in);
        for ending in ["", ".md5", ".joined"] {
            assert!(!beside(&file, ending).exists());
        }
        (tmp, project, file)
    }

    fn ask(project: &Path, method: &str, path: &str, range: Option<&str>) -> (String, String) {
        let mut out = Vec::new();
        let request = Request {
            method,
            path,
            range,
        };
        serve(project, &request, &mut out).unwrap();
        let out = String::from_utf8(out).unwrap();
        let (head, body) = out.split_once("\r\n\r\n").unwrap();
        (head.to_owned(), body.to_owned())
    }

    #[test]
    fn the_scans_are_sent_as_one_file() {
        let (_tmp, project, _) = project();
        let path = format!("/1f/{ID}_pages");
        let (head, body) = ask(&project, "GET", &path, None);
        assert!(head.starts_with("Status: 200 ") && head.contains("Content-Length: 10"));
        assert_eq!(body, "abcdefghij");
        assert_eq!(ask(&project, "HEAD", &path, None), (head, String::new()));
        // Every place a download can go on from, across the joins.
        for start in 0..10 {
            for end in start..12 {
                let (head, body) = ask(
                    &project,
                    "GET",
                    &path,
                    Some(&format!("bytes={start}-{end}")),
                );
                let last = end.min(9);
                assert!(head.starts_with("Status: 206 "));
                assert!(head.contains(&format!("Content-Range: bytes {start}-{last}/10")));
                assert_eq!(body, "abcdefghij"[start..=last]);
            }
            let (_, body) = ask(&project, "GET", &path, Some(&format!("bytes={start}-")));
            assert_eq!(body, "abcdefghij"[start..]);
        }
        let (head, _) = ask(&project, "GET", &path, Some("bytes=10-"));
        assert!(head.starts_with("Status: 416 ") && head.contains("bytes */10"));
        for whole in [
            "bytes=-3",
            "bytes=1-2,4-5",
            "bytes=5-2",
            "lines=1-2",
            "bytes=+1-",
        ] {
            assert_eq!(ask(&project, "GET", &path, Some(whole)).1, "abcdefghij");
        }
    }

    #[test]
    fn what_cannot_be_sent_whole_is_not_started() {
        let (_tmp, project, _) = project();
        let path = format!("/1f/{ID}_pages");
        for other in [
            format!("/2f/{ID}_pages"),
            format!("/../bundle-scans/1f/{ID}_pages"),
            format!("/1f/{ID}_pages.json"),
            "/".into(),
        ] {
            assert!(ask(&project, "GET", &other, None)
                .0
                .starts_with("Status: 404 "));
        }
        assert!(ask(&project, "POST", &path, None)
            .0
            .starts_with("Status: 405 "));
        std::fs::write(project.join("2.jp2"), "changed size").unwrap();
        let (head, body) = ask(&project, "GET", &path, None);
        assert!(head.starts_with("Status: 503 "));
        assert!(!body.contains("jp2"));
        std::fs::remove_file(project.join("2.jp2")).unwrap();
        assert!(ask(&project, "GET", &path, None)
            .0
            .starts_with("Status: 503 "));
    }

    #[test]
    fn a_store_that_stops_in_the_middle_ends_the_response() {
        /// Reads its bytes, then never comes back, as a file on a mount that went away.
        struct Stops(std::io::Cursor<&'static [u8]>);
        impl Read for Stops {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                match self.0.read(buf)? {
                    0 => loop {
                        std::thread::park();
                    },
                    n => Ok(n),
                }
            }
        }
        impl Seek for Stops {
            fn seek(&mut self, to: SeekFrom) -> std::io::Result<u64> {
                self.0.seek(to)
            }
        }
        let scan = |text: &'static str| Stops(std::io::Cursor::new(text.as_bytes()));
        let mut out = Vec::new();
        let scans = vec![(scan("abcd"), 4), (scan("ef"), 4), (scan("ijkl"), 4)];
        let e = send(scans, 1, 11, Duration::from_secs(3), &mut out).unwrap_err();
        assert!(format!("{e:#}").starts_with("the kept store stopped answering"));
        assert_eq!(out, b"bcd");
    }

    #[test]
    fn restore_writes_the_full_files_back() {
        let (_tmp, project, file) = project();
        let needed = BTreeSet::from([format!("{ID}_pages")]);
        // A finished job's file stays away.
        assert_eq!(restore(&project, &BTreeSet::new()).unwrap(), (0, 0));
        assert!(!file.exists());
        // As a killed submit leaves it.
        let mark = beside(&file, ".joined");
        std::fs::write(&file, "").unwrap();
        std::fs::write(&mark, "").unwrap();
        assert_eq!(restore(&project, &needed).unwrap(), (1, 0));
        assert_eq!(std::fs::read(&file).unwrap(), b"abcdefghij");
        assert!(!mark.exists());
        std::fs::write(&mark, "").unwrap();
        assert_eq!(restore(&project, &needed).unwrap(), (0, 0));
        assert!(!mark.exists());
        // A submit that ends after the restore leaves the full file.
        drop(StandIn(file.clone()));
        assert_eq!(std::fs::read(&file).unwrap(), b"abcdefghij");
        std::fs::remove_file(&file).unwrap();
        // The same size, other bytes.
        std::fs::write(project.join("0.jp2"), "abcX").unwrap();
        assert_eq!(restore(&project, &needed).unwrap(), (0, 1));
        assert!(!file.exists());
        // No recipes at all: nothing to do.
        std::fs::remove_dir_all(project.join(RECIPES)).unwrap();
        assert_eq!(restore(&project, &needed).unwrap(), (0, 0));
    }

    #[test]
    fn create_work_has_to_read_md5_files() {
        let tmp = tempfile::tempdir().unwrap();
        assert!(!reads_md5_files(tmp.path()));
        for (config, reads) in [
            ("<cache_md5_info>1</cache_md5_info>", true),
            ("<cache_md5_info/>", true),
            ("<cache_md5_info> 0 </cache_md5_info>", false),
            ("<config></config>", false),
            (
                "<config><!-- <cache_md5_info>1</cache_md5_info> --></config>",
                false,
            ),
            (
                "<!-- <cache_md5_info/> --><cache_md5_info>0</cache_md5_info>",
                false,
            ),
            (
                "<!-- off: 0 --><config>\n<cache_md5_info>\n1\n</cache_md5_info></config>",
                true,
            ),
            (
                "<cache_md5_info>1</cache_md5_info><cache_md5_info>0</cache_md5_info>",
                false,
            ),
            ("<cache_md5_info>1<b/></cache_md5_info>", false),
            ("<cache_md5_info>1", false),
            ("<cache_md5_information>1</cache_md5_information>", false),
        ] {
            std::fs::write(tmp.path().join("config.xml"), config).unwrap();
            assert_eq!(reads_md5_files(tmp.path()), reads, "{config}");
        }
    }
}
