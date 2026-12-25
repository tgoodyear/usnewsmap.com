//! The column cut, an opt-in read mode (`--column-cut`, off by default): the
//! page image is cut into full-height column strips at its gutters before the
//! read, the engine reads each strip as its own page with the same arguments,
//! and the strips' ALTO is merged back into one page in page pixels, strips
//! left to right.
//!
//! On a dense page Tesseract's layout analysis can join the lines of two
//! columns across a narrow gutter. A strip holds no gutter to read across.
//! This differs from [`usnm_alto::split_columns`] (#925), which repairs the
//! geometry of a page already read; the cut changes what the engine sees.
//!
//! The cut ([`cut`]):
//!
//! 1. Grey image, Otsu threshold: ink is grey below it.
//! 2. Printed vertical rules leave the ink: the ink dilated by 3 px either side
//!    horizontally, any vertical run of that mask at least 3% of the page height
//!    is taken out of the ink.
//! 3. The page's tilt: the slope (`dx/dy`, within 0.0415) that makes the ink
//!    profile sharpest, searched on the ink reduced four times. It is used only
//!    when the profile is at least 1.1 times as sharp as the upright one.
//! 4. The profile is the mean ink of each pixel column over rows 10% to 90% of
//!    the height, each row moved by the slope so a tilted gutter stands
//!    upright, smoothed with a 9 px box.
//! 5. A column is low below half the profile's median. A run of low columns
//!    that touches neither edge is a gutter when it is at least 0.4% of the page
//!    width wide, or at least 0.15% and somewhere at or below a quarter of the
//!    median. It gives a cut at its centre.
//! 6. A strip narrower than 5% of the page width is merged into its narrower
//!    neighbour, until none is.
//!
//! On a tilted page a cut is a slanted line: the strip's picture ([`Cut::crop`])
//! holds the whole slant, and what lies outside its own edges is painted the
//! page's median grey.
//!
//! One strip means the page is read whole, as without the cut.

use std::borrow::Cow;
use std::collections::{BTreeMap, HashSet};

use anyhow::{ensure, Context};
use image::GrayImage;
use quick_xml::events::attributes::Attribute;
use quick_xml::events::{BytesEnd, BytesStart, Event};

/// Half the width of the horizontal dilation that finds printed rules, in px.
const RULE_DILATE: usize = 3;
/// A vertical run of the dilated ink at least this share of the height is a rule.
const RULE_RUN: f64 = 0.03;
/// The rows the profile is taken over, as shares of the height.
const BAND: (f64, f64) = (0.1, 0.9);
/// The width of the box that smooths the profile, in px.
const SMOOTH: usize = 9;
/// A column is low below this share of the profile's median.
const LOW: f64 = 0.5;
/// A gutter is at least this share of the page width.
const MIN_GUTTER: f64 = 0.004;
/// A narrower gutter, at least this share of the page width, counts when its
/// lowest column is at or below `CLEAN` of the profile's median.
const MIN_CLEAN_GUTTER: f64 = 0.0015;
const CLEAN: f64 = 0.25;
/// The slope search's unit, and its coarse range and step and fine reach and
/// step in that unit.
const SLOPE_UNIT: f64 = 10_000.0;
const COARSE: (i32, usize) = (400, 20);
const FINE: (i32, usize) = (15, 5);
/// How many times sharper than the upright profile a tilted one must be.
const TILT_GAIN: f64 = 1.1;
/// How many times the ink is reduced each way for the slope search.
const REDUCE: usize = 4;
/// A strip is at least this share of the page width.
const MIN_STRIP: f64 = 0.05;

/// A strip, `[x0, x1)` in page pixels at the page's mid height.
pub type Strip = (u32, u32);

/// Where a page is cut.
#[derive(Debug, Clone, PartialEq)]
pub struct Cut {
    /// The strips left to right, covering the page.
    pub strips: Vec<Strip>,
    /// The slope of the cuts, `dx/dy`: 0 on an upright page.
    pub slope: f64,
    /// The page's median grey, painted outside a slanted strip's edges.
    paper: u8,
}

/// The scan as 8-bit grey: a JP2 through `hayro-jpeg2000`, anything else
/// through `image`.
pub fn decode_gray(bytes: &[u8]) -> anyhow::Result<GrayImage> {
    let jp2 = bytes.starts_with(b"\x00\x00\x00\x0cjP  ") || bytes.starts_with(b"\xff\x4f\xff\x51");
    if !jp2 {
        return Ok(image::load_from_memory(bytes)?.to_luma8());
    }
    let image = hayro_jpeg2000::Image::new(bytes, &hayro_jpeg2000::DecodeSettings::default())
        .map_err(|e| anyhow::anyhow!("decoding the JP2: {e}"))?;
    let (w, h) = (image.width(), image.height());
    let channels = usize::from(image.color_space().num_channels()) + usize::from(image.has_alpha());
    let mut ctx = hayro_jpeg2000::DecoderContext::default();
    let decoded = image
        .decode(&mut ctx)
        .map_err(|e| anyhow::anyhow!("decoding the JP2: {e}"))?;
    let data = decoded
        .data_u8()
        .map_err(|e| anyhow::anyhow!("decoding the JP2: {e}"))?;
    let pixels = w as usize * h as usize;
    ensure!(
        channels >= 1 && data.len() == pixels * channels,
        "decoded JP2 has {} bytes for {w}x{h} with {channels} channels",
        data.len()
    );
    let gray = if channels < 3 {
        data.chunks_exact(channels).map(|p| p[0]).collect()
    } else {
        data.chunks_exact(channels)
            .map(|p| {
                let y = 0.299 * f64::from(p[0]) + 0.587 * f64::from(p[1]) + 0.114 * f64::from(p[2]);
                y.round().clamp(0.0, 255.0) as u8
            })
            .collect()
    };
    GrayImage::from_raw(w, h, gray).context("decoded JP2 size")
}

/// Otsu's threshold of a grey histogram: the level that maximizes the
/// between-class variance (the first such level). Ink is grey below it, as
/// in the prototype, so the darkest level that splits the classes is itself
/// paper: a page of only two grey levels has no ink, and no cut.
pub fn otsu(hist: &[u64; 256]) -> u8 {
    let total = hist.iter().sum::<u64>() as f64;
    let (mut w, mut mu) = ([0.0f64; 256], [0.0f64; 256]);
    let (mut cw, mut cmu) = (0.0, 0.0);
    for (i, &n) in hist.iter().enumerate() {
        let p = n as f64 / total;
        cw += p;
        cmu += p * i as f64;
        w[i] = cw;
        mu[i] = cmu;
    }
    let (mut best, mut best_s) = (0, f64::NEG_INFINITY);
    for i in 0..256 {
        let d = mu[255] * w[i] - mu[i];
        let s = d * d / (w[i] * (1.0 - w[i]) + 1e-12);
        if s > best_s {
            (best, best_s) = (i, s);
        }
    }
    best as u8
}

/// The ink of a grey image (`raw`, `width` x `height`, row major): 1 where it
/// is below `threshold` and not on a printed vertical rule (step 2), else 0.
fn ink(raw: &[u8], width: usize, height: usize, threshold: u8) -> Vec<u8> {
    let min_run = (RULE_RUN * height as f64) as usize;
    let mut mask: Vec<u8> = raw.iter().map(|&p| u8::from(p < threshold)).collect();
    // The row a run of dilated ink started at, per column.
    let mut start: Vec<Option<usize>> = vec![None; width];
    let mut dilated = vec![false; width];
    for y in 0..=height {
        if y < height {
            let ink = |x: usize| raw[y * width + x] < threshold;
            // A sliding count of ink in [x - 3, x + 3].
            let mut n = (0..RULE_DILATE.min(width)).filter(|&x| ink(x)).count();
            for (x, d) in dilated.iter_mut().enumerate() {
                if x + RULE_DILATE < width && ink(x + RULE_DILATE) {
                    n += 1;
                }
                if x > RULE_DILATE && ink(x - RULE_DILATE - 1) {
                    n -= 1;
                }
                *d = n > 0;
            }
        } else {
            dilated.fill(false);
        }
        for x in 0..width {
            match (dilated[x], start[x]) {
                (true, None) => start[x] = Some(y),
                (false, Some(a)) => {
                    if y - a >= min_run {
                        for yy in a..y {
                            mask[yy * width + x] = 0;
                        }
                    }
                    start[x] = None;
                }
                _ => {}
            }
        }
    }
    mask
}

/// How far row `y` of a page `height` high lies to the right of its place at
/// mid height, for a line of slope `slope`.
fn lean(slope: f64, y: usize, height: usize) -> i64 {
    (slope * (y as f64 - height as f64 / 2.0)).round_ties_even() as i64
}

/// The ink profile (step 4, before the smoothing): each column's mean of
/// `mask` over the profile band, a row moved by [`lean`] first, so a gutter of
/// slope `slope` stands upright at its mid-height place. What a move brings in
/// from past an edge counts as no ink. `full` is the mask's value for all ink.
fn profile(mask: &[u8], width: usize, height: usize, slope: f64, full: f64) -> Vec<f64> {
    let r0 = (BAND.0 * height as f64) as usize;
    let r1 = (BAND.1 * height as f64) as usize;
    let mut sum = vec![0u32; width];
    for y in r0..r1 {
        let row = &mask[y * width..(y + 1) * width];
        let by = lean(slope, y, height);
        let n = (by.unsigned_abs() as usize).min(width);
        let (to, from) = if by >= 0 {
            (&mut sum[..width - n], &row[n..])
        } else {
            (&mut sum[n..], &row[..width - n])
        };
        for (s, &v) in to.iter_mut().zip(from) {
            *s += u32::from(v);
        }
    }
    let rows = r1.saturating_sub(r0) as f64;
    sum.iter().map(|&s| f64::from(s) / full / rows).collect()
}

/// The page's slope (step 3), 0 for an upright page or one whose tilt is not
/// clear.
fn slope(mask: &[u8], width: usize, height: usize) -> f64 {
    let (w, h) = (width / REDUCE, height / REDUCE);
    // Ink pixels per cell of 4 x 4, 0 to 16.
    let mut small = vec![0u8; w * h];
    for y in 0..h * REDUCE {
        let row = &mask[y * width..][..w * REDUCE];
        let cells = &mut small[y / REDUCE * w..][..w];
        for (c, px) in cells.iter_mut().zip(row.as_chunks::<REDUCE>().0) {
            *c += px.iter().sum::<u8>();
        }
    }
    // The sum of the squared steps of the profile, 5% of each side left out.
    let sharpness = |s: i32| -> f64 {
        let p = profile(&small, w, h, f64::from(s) / SLOPE_UNIT, 16.0);
        let p = smooth(&p, 3);
        let m = (0.05 * w as f64) as usize;
        p[m..w - m].windows(2).map(|d| (d[1] - d[0]).powi(2)).sum()
    };
    // The first of the sharpest slopes, from `best` on.
    let search = |from: i32, (reach, step): (i32, usize), best: (i32, f64)| {
        (from - reach..=from + reach)
            .step_by(step)
            .map(|s| (s, sharpness(s)))
            .fold(best, |b, c| if c.1 > b.1 { c } else { b })
    };
    let upright = sharpness(0);
    let coarse = search(0, COARSE, (0, f64::NEG_INFINITY));
    let (best, sharp) = search(coarse.0, FINE, coarse);
    if sharp > 0.0 && sharp >= TILT_GAIN * upright {
        f64::from(best) / SLOPE_UNIT
    } else {
        0.0
    }
}

/// `profile` smoothed with a box `n` wide, centred, zero past the edges (as
/// numpy's `convolve(profile, ones(n) / n, "same")`).
pub fn smooth(profile: &[f64], n: usize) -> Vec<f64> {
    let k = 1.0 / n as f64;
    let half = n / 2;
    (0..profile.len())
        .map(|i| {
            let lo = i.saturating_sub(half);
            let hi = (i + n - half).min(profile.len());
            profile[lo..hi].iter().fold(0.0, |s, &p| s + p * k)
        })
        .collect()
}

fn median(v: &[f64]) -> f64 {
    let mut s = v.to_vec();
    s.sort_by(f64::total_cmp);
    let n = s.len();
    if n % 2 == 1 {
        s[n / 2]
    } else {
        (s[n / 2 - 1] + s[n / 2]) / 2.0
    }
}

/// The strips of a page from its smoothed profile, one value per pixel
/// column (steps 5 and 6): `[x0, x1)` left to right, covering the page.
pub fn cuts_from_profile(profile: &[f64]) -> Vec<(usize, usize)> {
    let w = profile.len();
    if w == 0 {
        return Vec::new();
    }
    let mid = median(profile);
    let threshold = LOW * mid;
    let low: Vec<bool> = profile.iter().map(|&p| p < threshold).collect();
    let mut gutters: Vec<usize> = Vec::new();
    let mut i = 0;
    while i < w {
        if !low[i] {
            i += 1;
            continue;
        }
        let mut j = i;
        while j < w && low[j] {
            j += 1;
        }
        let wide = (j - i) as f64;
        let clean = || profile[i..j].iter().any(|&p| p <= CLEAN * mid);
        if i > 0
            && j < w
            && (wide >= MIN_GUTTER * w as f64 || (wide >= MIN_CLEAN_GUTTER * w as f64 && clean()))
        {
            gutters.push((i + j) / 2);
        }
        i = j;
    }
    // Gutters whose centres are within about 0.4% of the width are one, cut
    // midway between the outer two. The ink between them is narrower than a
    // letter over most of the page height, so it is what is left of a printed
    // rule, not text. On the 80 test scans it was 1 to 11 px wide.
    let near = 2 * ((MIN_GUTTER * w as f64) as usize / 2 + 1);
    let mut edges = vec![0];
    edges.extend(
        gutters
            .chunk_by(|a, b| b - a <= near)
            .map(|g| (g[0] + g[g.len() - 1]) / 2),
    );
    edges.push(w);
    let mut strips: Vec<(usize, usize)> = edges.windows(2).map(|e| (e[0], e[1])).collect();
    let width = |s: (usize, usize)| s.1 - s.0;
    while strips.len() > 1 {
        let Some(k) = strips
            .iter()
            .position(|&s| (width(s) as f64) < MIN_STRIP * w as f64)
        else {
            break;
        };
        // Into the narrower neighbour; the right one on a tie or at the left edge.
        let n = if k > 0 && (k == strips.len() - 1 || width(strips[k - 1]) < width(strips[k + 1])) {
            k - 1
        } else {
            k + 1
        };
        let (a, b) = (k.min(n), k.max(n));
        strips[a].1 = strips[b].1;
        strips.remove(b);
    }
    strips
}

/// Where to cut a grey page; one strip for a page with no gutter.
pub fn cut(gray: &GrayImage) -> Cut {
    let (w, h) = (gray.width() as usize, gray.height() as usize);
    let mut hist = [0u64; 256];
    for &p in gray.as_raw() {
        hist[usize::from(p)] += 1;
    }
    let mut cut = Cut {
        strips: vec![(0, gray.width())],
        slope: 0.0,
        paper: median_grey(&hist),
    };
    // Too small for a band to take a profile over.
    if (BAND.1 * h as f64) as usize <= (BAND.0 * h as f64) as usize || w == 0 {
        return cut;
    }
    let mask = ink(gray.as_raw(), w, h, otsu(&hist));
    cut.slope = slope(&mask, w, h);
    let profile = profile(&mask, w, h, cut.slope, 1.0);
    cut.strips = cuts_from_profile(&smooth(&profile, SMOOTH))
        .into_iter()
        .map(|(a, b)| (a as u32, b as u32))
        .collect();
    cut
}

/// The median of a grey histogram, rounded down.
fn median_grey(hist: &[u64; 256]) -> u8 {
    let total: u64 = hist.iter().sum();
    let at = |rank: u64| {
        let mut seen = 0;
        hist.iter()
            .position(|&n| {
                seen += n;
                seen > rank
            })
            .unwrap_or(0)
    };
    ((at(total.saturating_sub(1) / 2) + at(total / 2)) / 2) as u8
}

impl Cut {
    /// Strip `k` of the page as a picture, and the page column its left edge
    /// is at. On a tilted page it spans the strip's whole slant, with the
    /// pixels outside the slanted edges painted the page's median grey.
    pub fn crop(&self, gray: &GrayImage, k: usize) -> (u32, GrayImage) {
        let (a, b) = self.strips[k];
        let (w, h) = gray.dimensions();
        // The strip's edges in row `y`; the page's own edges stay upright.
        let edges = |y: u32| {
            let by = lean(self.slope, y as usize, h as usize);
            let at = |x: u32| (i64::from(x) + by).clamp(0, i64::from(w)) as u32;
            (
                if a == 0 { 0 } else { at(a) },
                if b == w { w } else { at(b) },
            )
        };
        // The slant is widest at the page's top and bottom.
        let (top, bottom) = (edges(0), edges(h.saturating_sub(1)));
        let (x0, x1) = (top.0.min(bottom.0), top.1.max(bottom.1));
        let mut out = image::imageops::crop_imm(gray, x0, 0, x1 - x0, h).to_image();
        for (y, row) in out
            .as_mut()
            .chunks_exact_mut((x1 - x0).max(1) as usize)
            .enumerate()
        {
            let (lo, hi) = edges(y as u32);
            row[..(lo - x0) as usize].fill(self.paper);
            row[(hi - x0) as usize..].fill(self.paper);
        }
        (x0, out)
    }

    /// The cut positions (each strip's left edge at mid height but the
    /// first's), space-separated, for the read's options: `none` for one strip.
    pub fn describe(&self) -> String {
        if self.strips.len() < 2 {
            return "none".into();
        }
        self.strips[1..]
            .iter()
            .map(|s| s.0.to_string())
            .collect::<Vec<_>>()
            .join(" ")
    }
}

/// The strips' texts as one, in strip order: each strip's text without its
/// page break, a blank line between strips, and one page break at the end
/// when the engine wrote them.
pub fn merge_text(texts: &[String]) -> String {
    let feed = texts.iter().any(|t| t.ends_with('\x0c'));
    let mut out = texts
        .iter()
        .map(|t| t.trim_end_matches('\x0c').trim_end_matches('\n'))
        .collect::<Vec<_>>()
        .join("\n\n");
    out.push('\n');
    if feed {
        out.push('\x0c');
    }
    out
}

/// An engine ALTO cut around its `PrintSpace`: what comes before it (with its
/// start tag), its content, and its end tag with what follows.
struct Parts<'a> {
    head: Vec<Event<'a>>,
    inner: Vec<Event<'a>>,
    tail: Vec<Event<'a>>,
}

fn is(e: &BytesStart<'_>, name: &str) -> bool {
    e.local_name().as_ref() == name
}

fn split(xml: &str) -> anyhow::Result<Parts<'_>> {
    enum At {
        Head,
        Inner(usize),
        Tail,
    }
    let mut reader = quick_xml::Reader::from_str(xml);
    let mut parts = Parts {
        head: Vec::new(),
        inner: Vec::new(),
        tail: Vec::new(),
    };
    let mut at = At::Head;
    loop {
        let ev = reader.read_event()?;
        if matches!(ev, Event::Eof) {
            break;
        }
        at = match (at, ev) {
            (At::Head, Event::Start(e)) if is(&e, "PrintSpace") => {
                parts.head.push(Event::Start(e));
                At::Inner(0)
            }
            (At::Head, Event::Empty(e)) if is(&e, "PrintSpace") => {
                let name = e.name().as_ref().to_owned();
                parts.head.push(Event::Start(e));
                parts.tail.push(Event::End(BytesEnd::new(name)));
                At::Tail
            }
            (At::Head, ev) => {
                parts.head.push(ev);
                At::Head
            }
            (At::Inner(d), Event::Start(e)) => {
                parts.inner.push(Event::Start(e));
                At::Inner(d + 1)
            }
            (At::Inner(0), Event::End(e)) => {
                parts.tail.push(Event::End(e));
                At::Tail
            }
            (At::Inner(d), Event::End(e)) => {
                parts.inner.push(Event::End(e));
                At::Inner(d - 1)
            }
            (At::Inner(d), ev) => {
                parts.inner.push(ev);
                At::Inner(d)
            }
            (At::Tail, ev) => {
                parts.tail.push(ev);
                At::Tail
            }
        };
    }
    ensure!(matches!(at, At::Tail), "no closed PrintSpace");
    Ok(parts)
}

/// Fresh element IDs: an engine ID `<prefix>_<n>` becomes the prefix's next
/// unused number, so the first strip keeps Tesseract's own IDs and the
/// others continue its numbering; any other ID gets `_<n>` after it.
#[derive(Default)]
struct Ids {
    next: BTreeMap<String, u64>,
    used: HashSet<String>,
}

impl Ids {
    fn fresh(&mut self, old: &str) -> String {
        let prefix = match old.rsplit_once('_') {
            Some((p, n)) if !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()) => p,
            _ => old,
        };
        let next = self.next.entry(prefix.to_owned()).or_default();
        loop {
            let id = format!("{prefix}_{next}");
            *next += 1;
            if self.used.insert(id.clone()) {
                return id;
            }
        }
    }

    /// Keeps the IDs in `events` from being handed out.
    fn reserve(&mut self, events: &[Event<'_>]) {
        for ev in events {
            if let Event::Start(e) | Event::Empty(e) = ev {
                for a in e.attributes().flatten() {
                    if a.key.local_name().as_ref() == "ID" {
                        self.used.insert(a.value.into_owned());
                    }
                }
            }
        }
    }
}

/// `e` with its `HPOS` moved right by `dx`, its `ID` fresh (when `ids`) and
/// its `WIDTH` set to `width` (when given).
fn rewrite(
    e: &BytesStart<'_>,
    dx: u32,
    ids: Option<&mut Ids>,
    width: Option<u32>,
) -> anyhow::Result<BytesStart<'static>> {
    let name = e.name().as_ref().to_owned();
    let mut out = BytesStart::new(name);
    let mut ids = ids;
    for a in e.attributes().with_checks(true) {
        let a = a?;
        let value = match (a.key.local_name().as_ref(), &mut ids, width) {
            ("HPOS", _, _) if dx > 0 => Cow::Owned(shift(&a.value, dx)?),
            ("ID", Some(ids), _) => Cow::Owned(ids.fresh(&a.value)),
            ("WIDTH", _, Some(w)) => Cow::Owned(w.to_string()),
            _ => a.value,
        };
        out.push_attribute(Attribute { key: a.key, value });
    }
    Ok(out)
}

/// `v` moved right by `dx`. `usnm_alto::check` doesn't bound coordinates,
/// so a sum that overflows `i64`, or isn't a finite number, fails the merge
/// instead of panicking or wrapping.
fn shift(v: &str, dx: u32) -> anyhow::Result<String> {
    let v = v.trim();
    if let Ok(i) = v.parse::<i64>() {
        let x = i
            .checked_add(i64::from(dx))
            .with_context(|| format!("HPOS `{v}` moved by {dx} overflows"))?;
        return Ok(x.to_string());
    }
    let f: f64 = v
        .parse()
        .with_context(|| format!("HPOS `{v}` isn't a number"))?;
    let x = f + f64::from(dx);
    ensure!(
        f.is_finite() && x.is_finite(),
        "HPOS `{v}` moved by {dx} isn't a finite number"
    );
    Ok(x.to_string())
}

/// One page's ALTO from its strips' (each strip's left edge `x0` and the
/// ALTO the engine wrote for it, in the strip's pixels), strips left to
/// right: the first strip's description and page, as wide as the page
/// (`width`), holding every strip's content in strip order, each `HPOS`
/// moved by its strip's `x0` and every element ID unique.
///
/// `limits` are for the whole page: each strip's ALTO is checked against
/// what earlier strips left of them (bytes and elements) before any of it
/// is parsed into events, and the merged page is written up to
/// `limits.max_bytes`.
pub fn merge_alto(
    strips: &[(u32, Vec<u8>)],
    width: u32,
    limits: &usnm_alto::Limits,
) -> anyhow::Result<Vec<u8>> {
    ensure!(!strips.is_empty(), "no strips");
    let (mut bytes, mut elements) = (0usize, 0usize);
    for (k, (_, alto)) in strips.iter().enumerate() {
        let left = usnm_alto::Limits {
            max_bytes: limits.max_bytes.saturating_sub(bytes),
            max_elements: limits.max_elements.saturating_sub(elements),
            ..*limits
        };
        let page = usnm_alto::check(alto, &left)
            .with_context(|| format!("strip {k}'s ALTO, with what's left of the page's limits"))?;
        bytes += alto.len();
        elements += page.elements;
    }
    let texts = strips
        .iter()
        .map(|(_, alto)| std::str::from_utf8(alto).context("a strip's ALTO isn't UTF-8"))
        .collect::<anyhow::Result<Vec<_>>>()?;
    let parts = texts
        .iter()
        .map(|t| split(t))
        .collect::<anyhow::Result<Vec<_>>>()?;
    let mut ids = Ids::default();
    ids.reserve(&parts[0].head);
    ids.reserve(&parts[0].tail);
    let mut w = quick_xml::Writer::new(Capped {
        buf: Vec::new(),
        max: limits.max_bytes,
    });
    for ev in &parts[0].head {
        match ev {
            Event::Start(e) if is(e, "Page") || is(e, "PrintSpace") => {
                w.write_event(Event::Start(rewrite(e, 0, None, Some(width))?))?
            }
            ev => w.write_event(ev.borrow())?,
        }
    }
    for ((x0, _), p) in strips.iter().zip(&parts) {
        for ev in &p.inner {
            match ev {
                Event::Start(e) => {
                    w.write_event(Event::Start(rewrite(e, *x0, Some(&mut ids), None)?))?
                }
                Event::Empty(e) => {
                    w.write_event(Event::Empty(rewrite(e, *x0, Some(&mut ids), None)?))?
                }
                ev => w.write_event(ev.borrow())?,
            }
        }
    }
    for ev in &parts[0].tail {
        w.write_event(ev.borrow())?;
    }
    Ok(w.into_inner().buf)
}

/// A byte buffer that refuses to grow past `max`.
struct Capped {
    buf: Vec<u8>,
    max: usize,
}

impl std::io::Write for Capped {
    fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
        if self.buf.len().saturating_add(b.len()) > self.max {
            return Err(std::io::Error::other(format!(
                "the merged ALTO is over {} bytes",
                self.max
            )));
        }
        self.buf.extend_from_slice(b);
        Ok(b.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_alto::{Limits, ParseOptions};

    #[test]
    fn otsu_splits_two_levels() {
        let mut hist = [0u64; 256];
        hist[20] = 100;
        hist[220] = 300;
        // Every level from 20 to 219 splits them alike; the first is taken.
        assert_eq!(otsu(&hist), 20);
        hist[0] = 50;
        assert_eq!(otsu(&hist), 20);
        hist[200] = 400;
        assert_eq!(otsu(&hist), 20);
    }

    /// The Python prototype's `cuts_from_profile` on the same arrays.
    #[test]
    fn cuts_follow_the_prototype() {
        // 1000 columns, ink 0.2, gutters at [300, 310) and [600, 640).
        let mut p = vec![0.2; 1000];
        p[300..310].fill(0.0);
        p[600..640].fill(0.0);
        assert_eq!(
            cuts_from_profile(&p),
            vec![(0, 305), (305, 620), (620, 1000)]
        );
        // A gap under 0.4% of the width (3 < 4 px) is a gutter only when it is
        // clean, at or below a quarter of the median, and 0.15% wide.
        let mut p = vec![0.2; 1000];
        p[500..503].fill(0.06);
        assert_eq!(cuts_from_profile(&p), vec![(0, 1000)]);
        p[501] = 0.04;
        assert_eq!(cuts_from_profile(&p), vec![(0, 501), (501, 1000)]);
        let mut p = vec![0.2; 1000];
        p[500] = 0.0;
        assert_eq!(cuts_from_profile(&p), vec![(0, 1000)]);
        // Two gutters 6 px apart are one, cut midway; 7 px apart they are two,
        // and the sliver between them joins its narrower neighbour.
        let mut p = vec![0.2; 1000];
        p[299..301].fill(0.0);
        p[305..307].fill(0.0);
        assert_eq!(cuts_from_profile(&p), vec![(0, 303), (303, 1000)]);
        p[305] = 0.2;
        p[307] = 0.0;
        assert_eq!(cuts_from_profile(&p), vec![(0, 307), (307, 1000)]);
        // A low run touching an edge is a margin, not a gutter.
        let mut p = vec![0.2; 1000];
        p[..50].fill(0.0);
        p[950..].fill(0.0);
        assert_eq!(cuts_from_profile(&p), vec![(0, 1000)]);
        // Low is below half the median, not at it.
        let mut p = vec![0.2; 1000];
        p[400..420].fill(0.1);
        assert_eq!(cuts_from_profile(&p), vec![(0, 1000)]);
        p[400..420].fill(0.099);
        assert_eq!(cuts_from_profile(&p), vec![(0, 410), (410, 1000)]);
    }

    #[test]
    fn narrow_strips_merge_into_the_narrower_neighbour() {
        let gutter = |p: &mut Vec<f64>, at: usize| p[at - 3..at + 3].fill(0.0);
        // Strips [0,303) [303,333) [333,603) [603,1000): the 30 px strip joins the
        // narrower neighbour on its right.
        let mut p = vec![0.2; 1000];
        for at in [303, 333, 603] {
            gutter(&mut p, at);
        }
        assert_eq!(
            cuts_from_profile(&p),
            vec![(0, 303), (303, 603), (603, 1000)]
        );
        // A narrow last strip joins its left neighbour.
        let mut p = vec![0.2; 1000];
        for at in [500, 970] {
            gutter(&mut p, at);
        }
        assert_eq!(cuts_from_profile(&p), vec![(0, 500), (500, 1000)]);
        // A narrow first strip joins its right neighbour.
        let mut p = vec![0.2; 1000];
        for at in [20, 500] {
            gutter(&mut p, at);
        }
        assert_eq!(cuts_from_profile(&p), vec![(0, 500), (500, 1000)]);
        // On a tie the right neighbour takes it: [0,400) [400,430) [430,830) [830,1000)
        // has neighbours of 400 and 400.
        let mut p = vec![0.2; 1000];
        for at in [400, 430, 830] {
            gutter(&mut p, at);
        }
        assert_eq!(
            cuts_from_profile(&p),
            vec![(0, 400), (400, 830), (830, 1000)]
        );
        // All narrow, a gutter every 30 px: merged left to right in pairs, as
        // the prototype does.
        let mut p = vec![0.2; 1000];
        for at in (30..1000).step_by(30) {
            gutter(&mut p, at);
        }
        let mut want: Vec<(usize, usize)> = (0..15).map(|i| (60 * i, 60 * i + 60)).collect();
        want.push((900, 1000));
        assert_eq!(cuts_from_profile(&p), want);
    }

    #[test]
    fn smoothing_is_a_centred_box_with_zeros_past_the_edges() {
        let p = vec![9.0; 20];
        let s = smooth(&p, 9);
        assert_eq!(s.len(), 20);
        assert!((s[0] - 5.0).abs() < 1e-12);
        assert!((s[3] - 8.0).abs() < 1e-12);
        assert!((s[10] - 9.0).abs() < 1e-12);
        assert!((s[19] - 5.0).abs() < 1e-12);
    }

    /// A synthetic page: two columns of text-like ink, a gutter between
    /// them with a printed rule down it, and a margin each side. One pixel
    /// of grey 1 in the corner puts the threshold above the ink's 0.
    fn page() -> GrayImage {
        GrayImage::from_fn(1000, 1000, |x, y| {
            let text = (y % 20) < 10 && (x % 7) < 4;
            let col = (60..480).contains(&x) || (520..940).contains(&x);
            let rule = (499..501).contains(&x) && (50..950).contains(&y);
            let grey = match (x, y) {
                (0, 0) => 1,
                _ if (text && col) || rule => 0,
                _ => 255,
            };
            image::Luma([grey])
        })
    }

    #[test]
    fn a_rule_down_a_gutter_does_not_hide_it() {
        let g = page();
        // The prototype cuts this page at 501 too.
        let c = cut(&g);
        assert_eq!(c.strips, vec![(0, 501), (501, 1000)]);
        assert_eq!((c.slope, c.paper), (0.0, 255));
        // An upright strip is the page's own pixels.
        let (x0, strip) = c.crop(&g, 1);
        assert_eq!(x0, 501);
        assert_eq!(
            strip,
            image::imageops::crop_imm(&g, 501, 0, 499, 1000).to_image()
        );
        // Without the rule removal the rule's columns would read as ink.
        let mask = ink(g.as_raw(), 1000, 1000, 128);
        let p = profile(&mask, 1000, 1000, 0.0, 1.0);
        assert!(p[499] == 0.0 && p[501] == 0.0);
        assert_eq!(p[500], 0.0);
        assert!(p[100] > 0.2);
    }

    /// Two columns of irregular ink with 24 px between them, on a page leaning
    /// 0.02 either way.
    #[test]
    fn a_tilted_page_is_cut_along_its_gutter() {
        // Lines of 4 px strokes, three in four of them ink, each line its own.
        let upright = GrayImage::from_fn(1000, 1000, |x, y| {
            let col = (60..488).contains(&x) || (512..940).contains(&x);
            let mut n = (x / 4 * 200 + y / 8).wrapping_mul(0x9E37_79B1);
            n = (n ^ (n >> 15)).wrapping_mul(0x85EB_CA77);
            let ink = col && y % 8 < 4 && !(n ^ (n >> 13)).is_multiple_of(4);
            image::Luma([if ink { 0 } else { 255 }])
        });
        for tilt in [0.02, -0.02] {
            let from = |x: u32, y: u32| i64::from(x) - lean(tilt, y as usize, 1000);
            let mut g = GrayImage::from_fn(1000, 1000, |x, y| {
                u32::try_from(from(x, y))
                    .ok()
                    .and_then(|x| upright.get_pixel_checked(x, y).copied())
                    .unwrap_or(image::Luma([255]))
            });
            // The threshold's grey pixel can lean off the page.
            g.put_pixel(0, 0, image::Luma([1]));
            let c = cut(&g);
            assert!((c.slope - tilt).abs() <= 0.0025, "{tilt}: {}", c.slope);
            assert_eq!(c.strips.len(), 2, "{tilt}: {c:?}");
            assert!(c.strips[1].0.abs_diff(500) <= 3, "{tilt}: {c:?}");
            assert_eq!(c.describe(), c.strips[1].0.to_string());
            let crops: Vec<(u32, GrayImage)> = (0..2).map(|k| c.crop(&g, k)).collect();
            assert_eq!(crops[0].0, 0);
            // The slant: the strips' pictures overlap by the lean's 20 px.
            let overlap = crops[0].1.width() - crops[1].0;
            assert!((18..=22).contains(&overlap), "{tilt}: {overlap}");
            // Every pixel of ink is in one strip only, at its page place.
            for (x, y, p) in g.enumerate_pixels() {
                let dark = |(x0, im): &(u32, GrayImage)| {
                    x.checked_sub(*x0)
                        .and_then(|x| im.get_pixel_checked(x, y))
                        .is_some_and(|q| q.0[0] < 128)
                };
                let n = crops.iter().filter(|c| dark(c)).count();
                assert_eq!(n, usize::from(p.0[0] < 128), "{tilt}: {x},{y}");
            }
        }
    }

    #[test]
    fn a_page_of_one_grey_is_upright_and_whole() {
        let c = cut(&GrayImage::from_pixel(400, 300, image::Luma([200])));
        assert_eq!((c.strips, c.slope, c.paper), (vec![(0, 400)], 0.0, 200));
    }

    #[test]
    fn a_page_with_no_gutter_is_one_strip() {
        let g = GrayImage::from_fn(400, 300, |x, y| {
            image::Luma([if (y % 20) < 10 && (x % 7) < 4 { 0 } else { 255 }])
        });
        assert_eq!(cut(&g).strips, vec![(0, 400)]);
        assert_eq!(cut(&g).describe(), "none");
        assert_eq!(cut(&GrayImage::new(5, 5)).strips, vec![(0, 5)]);
        assert_eq!(cut(&GrayImage::new(0, 0)).strips, vec![(0, 0)]);
        let three = Cut {
            strips: vec![(0, 500), (500, 820), (820, 1000)],
            slope: 0.0,
            paper: 255,
        };
        assert_eq!(three.describe(), "500 820");
    }

    #[test]
    fn decodes_png_as_grey() {
        let g = page();
        let mut png = Vec::new();
        g.write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
            .unwrap();
        assert_eq!(decode_gray(&png).unwrap(), g);
        assert!(decode_gray(b"\x00\x00\x00\x0cjP  \r\n\x87\nnot a jp2").is_err());
    }

    /// Tesseract 5.5's ALTO for a strip, shape for shape.
    fn strip_alto(width: u32, words: &[(u32, &str)]) -> Vec<u8> {
        let strings: String = words
            .iter()
            .enumerate()
            .map(|(i, (x, w))| {
                format!(
                    "<String ID=\"string_{i}\" HPOS=\"{x}\" VPOS=\"10\" WIDTH=\"40\" HEIGHT=\"20\" WC=\"0.96\" CONTENT=\"{w}\"/><SP WIDTH=\"10\" VPOS=\"10\" HPOS=\"{}\"/>\n",
                    x + 40
                )
            })
            .collect();
        format!(
            r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="http://www.loc.gov/standards/alto/ns-v3# http://www.loc.gov/alto/v3/alto-3-0.xsd">
	<Description>
		<MeasurementUnit>pixel</MeasurementUnit>
		<sourceImageInformation>
			<fileName>strip.png</fileName>
		</sourceImageInformation>
		<OCRProcessing ID="OCR_0">
			<ocrProcessingStep>
				<processingSoftware>
					<softwareName>tesseract 5.5.0</softwareName>
				</processingSoftware>
			</ocrProcessingStep>
		</OCRProcessing>
	</Description>
	<Layout>
		<Page WIDTH="{width}" HEIGHT="400" PHYSICAL_IMG_NR="0" ID="page_0">
			<PrintSpace HPOS="0" VPOS="0" WIDTH="{width}" HEIGHT="400">
				<GraphicalElement ID="cblock_0" HPOS="0" VPOS="300" WIDTH="5" HEIGHT="80"></GraphicalElement >
				<ComposedBlock ID="cblock_1" HPOS="0" VPOS="10" WIDTH="{width}" HEIGHT="20">
					<TextBlock ID="block_0" HPOS="0" VPOS="10" WIDTH="{width}" HEIGHT="20">
						<TextLine ID="line_0" HPOS="{}" VPOS="10" WIDTH="100" HEIGHT="20">
{strings}						</TextLine>
					</TextBlock>
				</ComposedBlock>
			</PrintSpace>
		</Page>
	</Layout>
</alto>
"#,
            words[0].0
        )
        .into_bytes()
    }

    fn ids(xml: &[u8]) -> Vec<String> {
        let text = std::str::from_utf8(xml).unwrap();
        let mut r = quick_xml::Reader::from_str(text);
        let mut out = Vec::new();
        loop {
            match r.read_event().unwrap() {
                Event::Eof => return out,
                Event::Start(e) | Event::Empty(e) => {
                    for a in e.attributes().flatten() {
                        if a.key.as_ref() == "ID" {
                            out.push(a.value.into_owned());
                        }
                    }
                }
                _ => {}
            }
        }
    }

    #[test]
    fn merged_alto_moves_each_strip_and_keeps_ids_unique() {
        let a = strip_alto(300, &[(10, "one"), (60, "two")]);
        let b = strip_alto(200, &[(5, "three"), (55, "four")]);
        let merged = merge_alto(&[(0, a.clone()), (300, b)], 500, &Limits::default()).unwrap();
        let page = usnm_alto::parse(&merged, &ParseOptions::default()).unwrap();
        assert_eq!(page.width, 500.0);
        assert_eq!(page.height, 400.0);
        assert_eq!(usnm_alto::text(&page), "one two\n\nthree four");
        let words: Vec<(f64, &str)> = page
            .blocks
            .iter()
            .flat_map(|b| &b.lines)
            .flat_map(|l| &l.words)
            .map(|w| (w.rect.x0, w.text.as_str()))
            .collect();
        assert_eq!(
            words,
            [
                (10.0, "one"),
                (60.0, "two"),
                (305.0, "three"),
                (355.0, "four")
            ]
        );
        let all = ids(&merged);
        let unique: HashSet<&String> = all.iter().collect();
        assert_eq!(unique.len(), all.len(), "{all:?}");
        // The first strip keeps Tesseract's IDs; the second continues them.
        assert_eq!(
            all,
            [
                "OCR_0", "page_0", "cblock_0", "cblock_1", "block_0", "line_0", "string_0",
                "string_1", "cblock_2", "cblock_3", "block_1", "line_1", "string_2", "string_3"
            ]
        );
        let text = String::from_utf8(merged).unwrap();
        assert!(text.contains(r#"<Page WIDTH="500" HEIGHT="400""#), "{text}");
        assert!(text.contains(r#"<PrintSpace HPOS="0" VPOS="0" WIDTH="500""#));
        assert!(text.contains(r#"<SP WIDTH="10" VPOS="10" HPOS="345"/>"#));
        assert!(text.contains("<fileName>strip.png</fileName>"));
        assert!(text.contains("<softwareName>tesseract 5.5.0</softwareName>"));
        usnm_alto::check(text.as_bytes(), &usnm_alto::Limits::default()).unwrap();
    }

    #[test]
    fn one_strip_merges_to_the_same_page() {
        let a = strip_alto(300, &[(10, "one"), (60, "two")]);
        let merged = merge_alto(&[(0, a.clone())], 300, &Limits::default()).unwrap();
        let opts = ParseOptions::default();
        assert_eq!(
            usnm_alto::parse(&merged, &opts).unwrap(),
            usnm_alto::parse(&a, &opts).unwrap()
        );
        assert_eq!(ids(&merged), ids(&a));
    }

    #[test]
    fn a_strip_without_a_print_space_is_refused() {
        let bad = b"<alto><Layout><Page WIDTH=\"1\" HEIGHT=\"1\"/></Layout></alto>".to_vec();
        assert!(merge_alto(&[(0, bad)], 1, &Limits::default()).is_err());
        assert!(merge_alto(&[], 1, &Limits::default()).is_err());
    }

    #[test]
    fn the_page_limits_hold_for_all_the_strips_together() {
        let a = strip_alto(300, &[(10, "one"), (60, "two")]);
        let b = strip_alto(200, &[(5, "three"), (55, "four")]);
        let strips = [(0, a.clone()), (300, b.clone())];
        let page = usnm_alto::check(&a, &Limits::default()).unwrap();
        // Each strip fits alone; the two together don't.
        let bytes = Limits {
            max_bytes: a.len().max(b.len()) + 10,
            ..Limits::default()
        };
        assert!(merge_alto(&strips, 500, &bytes).is_err());
        let elements = Limits {
            max_elements: page.elements + 1,
            ..Limits::default()
        };
        assert!(merge_alto(&strips, 500, &elements).is_err());
        // The merged page is written up to the byte limit, no further.
        let tight = Limits {
            max_bytes: a.len() + b.len(),
            ..Limits::default()
        };
        let merged = merge_alto(&strips, 500, &tight).unwrap();
        assert!(merged.len() <= tight.max_bytes);
        let mut w = quick_xml::Writer::new(Capped {
            buf: Vec::new(),
            max: 4,
        });
        assert!(w
            .write_event(Event::Text(quick_xml::events::BytesText::new("five!")))
            .is_err());
    }

    #[test]
    fn an_hpos_that_would_overflow_fails_the_merge() {
        let a = strip_alto(300, &[(10, "one")]);
        let big = format!("HPOS=\"{}\"", i64::MAX);
        let b = String::from_utf8(strip_alto(200, &[(5, "two")]))
            .unwrap()
            .replace("HPOS=\"5\"", &big)
            .into_bytes();
        assert!(String::from_utf8_lossy(&b).contains(&big));
        // Alone, at offset 0, the value is kept as it is.
        let alone = merge_alto(&[(0, b.clone())], 200, &Limits::default()).unwrap();
        assert!(String::from_utf8_lossy(&alone).contains(&big));
        // Moved by a nonzero offset it would overflow: an error, no panic.
        let err = merge_alto(&[(0, a), (300, b)], 500, &Limits::default()).unwrap_err();
        assert!(format!("{err:#}").contains("overflows"), "{err:#}");
        assert!(shift("1e308", 1).is_ok());
        for v in ["inf", "-inf", "NaN", "1e309"] {
            assert!(shift(v, 1).is_err(), "{v}");
        }
        assert_eq!(shift("-5", 3).unwrap(), "-2");
    }

    #[test]
    fn text_is_read_strip_by_strip() {
        let t = merge_text(&["one\ntwo\n\x0c".into(), "three\n\x0c".into()]);
        assert_eq!(t, "one\ntwo\n\nthree\n\x0c");
        assert_eq!(merge_text(&["a\n".into()]), "a\n");
    }
}
