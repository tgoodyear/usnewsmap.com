//! Engine ALTO (1.x, v2, v3 or v4, in `pixel`, `inch1200` or `mm10`) read into a
//! [`Page`] in pixels (13 §13.4.7 step 2). The file first passes
//! [`crate::check`]: no DOCTYPE, no entities, within depth, element and
//! attribute limits. Only values are taken from it; nothing of its XML is
//! kept but the `CONTENT` strings.

use quick_xml::events::{BytesStart, Event};
use quick_xml::name::{Namespace, ResolveResult};
use quick_xml::NsReader;

use crate::model::{Block, BlockKind, Granularity, Line, Page, Rect, Word};
use crate::{check, AltoError, Limits};

/// What [`parse`] allows besides [`Limits`].
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ParseOptions {
    pub limits: Limits,
    /// Bytes in one `CONTENT`.
    pub max_content: usize,
    /// `String` elements on the page.
    pub max_strings: usize,
    /// The image's dpi, needed for `inch1200` and `mm10`: the adapter's
    /// `alto_dpi`, or the dpi the worker sent.
    pub dpi: Option<f64>,
}

impl Default for ParseOptions {
    fn default() -> Self {
        Self {
            limits: Limits {
                max_bytes: 64 << 20,
                ..Limits::default()
            },
            max_content: 1024,
            max_strings: 500_000,
            dpi: None,
        }
    }
}

/// The `softwareName` of the `postProcessingStep` a line merge writes (#1621): the stored
/// file is LoC's page with some lines read again, not a reading of the whole page.
pub const LINE_MERGE_SOFTWARE: &str = "usnm-boinc line merge";

/// Whether stored ALTO says it is a line merge: its `Description` has a `postProcessingStep`
/// whose software is [`LINE_MERGE_SOFTWARE`]. `xml` is taken as already checked; one that
/// doesn't read is `false`. [`line_merge_lines`] says which lines were read again.
pub fn is_line_merge(xml: &[u8]) -> bool {
    line_merge_settings(xml).is_some()
}

/// The `processingStepSettings` of a line merge's `postProcessingStep`, empty when it has
/// none. `None` for a file that isn't a line merge.
fn line_merge_settings(xml: &[u8]) -> Option<String> {
    let text = std::str::from_utf8(xml).ok()?;
    let mut reader = quick_xml::Reader::from_str(text);
    let (mut in_post, mut in_name, mut in_settings) = (false, false, false);
    let (mut name, mut settings) = (String::new(), String::new());
    loop {
        match reader.read_event() {
            Ok(Event::Start(e)) => match e.local_name().as_ref() {
                // The steps are in the Description, which comes first.
                "Layout" => return None,
                "postProcessingStep" => {
                    in_post = true;
                    settings.clear();
                }
                "processingStepSettings" if in_post => in_settings = true,
                "softwareName" if in_post => {
                    in_name = true;
                    name.clear();
                }
                _ => {}
            },
            Ok(Event::Text(t)) if in_name || in_settings => {
                let t = t.xml_content(quick_xml::XmlVersion::Implicit1_0);
                if in_name {
                    name.push_str(&t);
                } else {
                    settings.push_str(&t);
                }
            }
            Ok(Event::End(e)) => match e.local_name().as_ref() {
                "postProcessingStep" => in_post = false,
                "processingStepSettings" => in_settings = false,
                "softwareName" if in_name => {
                    if name.trim() == LINE_MERGE_SOFTWARE {
                        return Some(settings);
                    }
                    in_name = false;
                }
                _ => {}
            },
            Ok(Event::Eof) | Err(_) => return None,
            Ok(_) => {}
        }
    }
}

/// The setting of a line merge's `postProcessingStep` that counts the lines whose text is
/// the model's.
pub const LINE_MERGE_MODEL_LINES: &str = "lines_model";

/// Which lines of a line merge are ours, for each line of each of `page`'s blocks, where
/// `page` is `xml` parsed.
///
/// The file has no mark on the lines, but the merge writes the ones the model read in one
/// way: every word has its line's box and no confidence. It also counts them
/// ([`LINE_MERGE_MODEL_LINES`]). Every line of ours has that form, so when as many lines have
/// it as the file counts, those are ours and no other is. A line of LoC's can have it too (one
/// word with no confidence, as wide as its line), and the count then differs: the answer is
/// `None`, as for a file that gives no count or isn't a line merge, and never a guess.
pub fn line_merge_lines(xml: &[u8], page: &Page) -> Option<Vec<Vec<bool>>> {
    let settings = line_merge_settings(xml)?;
    let count: usize = settings
        .lines()
        .filter_map(|l| l.trim().split_once('='))
        .find(|(k, _)| *k == LINE_MERGE_MODEL_LINES)?
        .1
        .parse()
        .ok()?;
    let ours: Vec<Vec<bool>> = page
        .blocks
        .iter()
        .map(|b| {
            b.lines
                .iter()
                .map(|l| {
                    !l.words.is_empty()
                        && l.words.iter().all(|w| w.conf.is_none() && w.rect == l.rect)
                })
                .collect()
        })
        .collect();
    (ours.iter().flatten().filter(|o| **o).count() == count).then_some(ours)
}

#[derive(Debug, Clone, PartialEq, thiserror::Error)]
pub enum ParseError {
    #[error("ALTO refused: {0}")]
    Alto(#[from] AltoError),
    #[error("ALTO in {0} needs the image's dpi")]
    NeedsDpi(String),
    #[error("ALTO MeasurementUnit `{0}` isn't pixel, inch1200 or mm10")]
    Unit(String),
    #[error("ALTO has more than one Page")]
    Pages,
    #[error("ALTO breaks a limit: {0}")]
    Limit(&'static str),
    #[error("ALTO has a bad value: {0}")]
    Value(String),
}

/// An attribute's value by local name, unescaped.
fn attr(e: &BytesStart<'_>, name: &str) -> Result<Option<String>, ParseError> {
    for a in e.attributes().with_checks(true) {
        let a = a.map_err(|_| AltoError::Malformed)?;
        if a.key.as_ref() == name {
            let v = a
                .normalized_value(quick_xml::XmlVersion::Implicit1_0)
                .map_err(|_| AltoError::Malformed)?;
            return Ok(Some(v.into_owned()));
        }
    }
    Ok(None)
}

fn num(e: &BytesStart<'_>, name: &str) -> Result<Option<f64>, ParseError> {
    match attr(e, name)? {
        None => Ok(None),
        Some(v) => v
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|x| x.is_finite())
            .map(Some)
            .ok_or_else(|| ParseError::Value(format!("{name}={v:?}"))),
    }
}

/// `HPOS`, `VPOS`, `WIDTH`, `HEIGHT` as a box in file units, when all four
/// are there and the size isn't negative.
fn rect(e: &BytesStart<'_>) -> Result<Option<Rect>, ParseError> {
    let (h, v, w, ht) = (
        num(e, "HPOS")?,
        num(e, "VPOS")?,
        num(e, "WIDTH")?,
        num(e, "HEIGHT")?,
    );
    Ok(match (h, v, w, ht) {
        (Some(h), Some(v), Some(w), Some(ht)) if w >= 0.0 && ht >= 0.0 => {
            Some(Rect::from_alto(h, v, w, ht))
        }
        _ => None,
    })
}

#[derive(Default)]
struct OpenLine {
    rect: Option<Rect>,
    words: Vec<RawWord>,
    hyphen: Option<String>,
}

/// A String as read: its box, if it had one, its text and confidence.
type RawWord = (Option<Rect>, String, Option<f64>);
/// A TextLine as read: its box, its Strings and its hyphen.
type RawLine = (Option<Rect>, Vec<RawWord>, Option<String>);

struct OpenBlock {
    rect: Option<Rect>,
    lines: Vec<RawLine>,
    /// The TextBlock's `LANGUAGE` (or `LANG`), for [`parse_with_languages`].
    lang: Option<String>,
    /// The TextBlock's `PROCESSINGREFS`, for [`parse_with_processing`].
    processing: Option<String>,
}

/// Reads ALTO into a page in pixels, in document order (the engine's
/// reading order). `ComposedBlock`s are flattened into their TextBlocks.
/// LANG attributes are ignored: the stored ALTO's languages come from the
/// page (13 §13.8.2). A String, line or block without a full box inherits
/// its parent's; the page's granularity is the finest level at which every
/// element had its own, or the `granularity` its `processingStepSettings`
/// declare if that is coarser (stored ALTO writes a box on every String).
pub fn parse(xml: &[u8], opts: &ParseOptions) -> Result<Page, ParseError> {
    parse_inner(xml, opts, false, false).map(|(page, _, _)| page)
}

/// The `Processing` id of a block that keeps LoC's words in ALTO we store,
/// because our reader gave nothing usable for it.
pub const PROC_LOC: &str = "PROC_LOC";

/// [`parse`], and whether each of the page's blocks keeps LoC's words: its
/// `PROCESSINGREFS` name [`PROC_LOC`]. For stored ALTO of ours, never an
/// engine's.
pub fn parse_with_loc_blocks(
    xml: &[u8],
    opts: &ParseOptions,
) -> Result<(Page, Vec<bool>), ParseError> {
    let (page, _, processing) = parse_inner(xml, opts, false, false)?;
    let loc = processing
        .iter()
        .map(|refs| {
            refs.as_deref()
                .is_some_and(|r| r.split_whitespace().any(|id| id == PROC_LOC))
        })
        .collect();
    Ok((page, loc))
}

/// [`parse`], keeping each TextBlock's `LANGUAGE` (or `LANG`) attribute, lowercased, as its
/// block's `lang`: for reading LoC's own ALTO, whose blocks say which are Cherokee (#1621),
/// never for an engine's.
pub fn parse_with_languages(xml: &[u8], opts: &ParseOptions) -> Result<Page, ParseError> {
    parse_inner(xml, opts, true, false).map(|(page, _, _)| page)
}

/// [`parse`], leaving every box in the file's own unit, and that unit
/// (`pixel`, `inch1200` or `mm10`): for a file whose image's dpi isn't known,
/// LoC's. `opts.dpi` isn't used. The unit is the one [`parse`] would have
/// converted from, so the two can't disagree about a file.
pub fn parse_in_file_units(xml: &[u8], opts: &ParseOptions) -> Result<(Page, String), ParseError> {
    parse_inner(xml, opts, false, true).map(|(page, unit, _)| (page, unit))
}

/// The page, the file's unit, and each block's `PROCESSINGREFS`.
type Parsed = (Page, String, Vec<Option<String>>);

fn parse_inner(
    xml: &[u8],
    opts: &ParseOptions,
    languages: bool,
    file_units: bool,
) -> Result<Parsed, ParseError> {
    let version = check(xml, &opts.limits)?.version;
    // Only elements in the document's own ALTO namespace count: ALTO
    // allows foreign XML (under `Tags/XmlData`), whose `Page` or
    // `MeasurementUnit` isn't the page's.
    let ns_uri = crate::NAMESPACES
        .iter()
        .find(|(_, v)| *v == version)
        .map(|(n, _)| *n)
        .ok_or(AltoError::NotAlto)?;
    let ours =
        |ns: &ResolveResult<'_>| matches!(ns, ResolveResult::Bound(Namespace(u)) if *u == ns_uri);
    let text = std::str::from_utf8(xml).map_err(|_| AltoError::NotUtf8)?;
    let mut reader = NsReader::from_str(text);
    reader.config_mut().trim_text(true);
    let mut unit: Option<String> = None;
    let mut in_unit = false;
    let mut page: Option<(f64, f64)> = None;
    let mut pages = 0usize;
    let mut raw: Vec<(BlockKind, Option<Rect>, Option<OpenBlock>)> = Vec::new();
    let mut block: Option<OpenBlock> = None;
    let mut line: Option<OpenLine> = None;
    let mut strings = 0usize;
    // The text of `processingStepSettings`, where stored ALTO declares its
    // granularity.
    let mut in_settings = false;
    let mut settings = String::new();
    loop {
        let (ns, event) = reader
            .read_resolved_event()
            .map_err(|_| AltoError::Malformed)?;
        let empty = matches!(event, Event::Empty(_));
        let ours = ours(&ns);
        match &event {
            Event::Start(e) | Event::Empty(e) if ours => {
                let name = e.local_name();
                match name.as_ref() {
                    "MeasurementUnit" => in_unit = !empty,
                    "processingStepSettings" => {
                        in_settings = !empty;
                        settings.push('\n');
                    }
                    "Page" => {
                        pages += 1;
                        if pages > 1 {
                            return Err(ParseError::Pages);
                        }
                        let (w, h) = (num(e, "WIDTH")?, num(e, "HEIGHT")?);
                        page = w.zip(h);
                    }
                    "TextBlock" => {
                        let lang = if languages {
                            match attr(e, "LANGUAGE")? {
                                Some(l) => Some(l),
                                None => attr(e, "LANG")?,
                            }
                            .map(|l| l.trim().to_lowercase())
                            .filter(|l| !l.is_empty() && l.len() <= 16)
                        } else {
                            None
                        };
                        let ob = OpenBlock {
                            rect: rect(e)?,
                            lines: Vec::new(),
                            lang,
                            processing: attr(e, "PROCESSINGREFS")?,
                        };
                        // A TextBlock inside another (not valid ALTO) ends
                        // the outer one, so no line goes to the wrong block.
                        if let Some(open) = block.take() {
                            raw.push((BlockKind::Text, open.rect, Some(open)));
                        }
                        line = None;
                        if empty {
                            raw.push((BlockKind::Text, ob.rect, Some(ob)));
                        } else {
                            block = Some(ob);
                        }
                    }
                    "TextLine" if block.is_some() => {
                        let ol = OpenLine {
                            rect: rect(e)?,
                            ..OpenLine::default()
                        };
                        if !empty {
                            line = Some(ol);
                        }
                    }
                    "String" => {
                        if let Some(l) = line.as_mut() {
                            strings += 1;
                            if strings > opts.max_strings {
                                return Err(ParseError::Limit("strings per page"));
                            }
                            let content = attr(e, "CONTENT")?.unwrap_or_default();
                            if content.len() > opts.max_content {
                                return Err(ParseError::Limit("CONTENT length"));
                            }
                            let wc = num(e, "WC")?.map(|c| c.clamp(0.0, 1.0));
                            l.words.push((rect(e)?, content, wc));
                        }
                    }
                    "HYP" => {
                        if let Some(l) = line.as_mut() {
                            let c = attr(e, "CONTENT")?.unwrap_or_else(|| "-".into());
                            if c.len() > opts.max_content {
                                return Err(ParseError::Limit("CONTENT length"));
                            }
                            l.hyphen = Some(c);
                        }
                    }
                    "Illustration" => raw.push((BlockKind::Illustration, rect(e)?, None)),
                    "GraphicalElement" => raw.push((BlockKind::Separator, rect(e)?, None)),
                    _ => {}
                }
            }
            Event::End(e) if ours => match e.local_name().as_ref() {
                "MeasurementUnit" => in_unit = false,
                "processingStepSettings" => in_settings = false,
                "TextLine" => {
                    if let (Some(l), Some(b)) = (line.take(), block.as_mut()) {
                        b.lines.push((l.rect, l.words, l.hyphen));
                    }
                }
                "TextBlock" => {
                    if let Some(b) = block.take() {
                        raw.push((BlockKind::Text, b.rect, Some(b)));
                    }
                }
                _ => {}
            },
            Event::Text(t) if in_unit => {
                let s = t.xml_content(quick_xml::XmlVersion::Implicit1_0);
                unit = Some(s.trim().to_owned());
            }
            Event::Text(t) if in_settings => {
                settings.push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0));
            }
            Event::GeneralRef(_) if in_settings => settings.push('&'),
            Event::Eof => break,
            _ => {}
        }
    }
    let unit = unit.unwrap_or_else(|| "pixel".into());
    if let Some(d) = opts.dpi.filter(|d| !(d.is_finite() && *d > 0.0)) {
        return Err(ParseError::Value(format!("dpi {d}")));
    }
    let scale = match unit.as_str() {
        "pixel" | "inch1200" | "mm10" if file_units => 1.0,
        "pixel" => 1.0,
        "inch1200" => opts.dpi.ok_or_else(|| ParseError::NeedsDpi(unit.clone()))? / 1200.0,
        "mm10" => opts.dpi.ok_or_else(|| ParseError::NeedsDpi(unit.clone()))? / 254.0,
        other => return Err(ParseError::Unit(other.to_owned())),
    };
    let (pw, ph) = page.ok_or(AltoError::NoPage)?;
    let page_rect = Rect::new(0.0, 0.0, pw * scale, ph * scale);
    // Boxes in pixels, clamped to the page: an engine's box past the
    // page's edge would make the stored ALTO describe pixels that aren't
    // there.
    let to_px = |r: Rect| {
        let r = r.map(scale, scale, 0.0, 0.0);
        let x0 = r.x0.clamp(0.0, page_rect.x1);
        let y0 = r.y0.clamp(0.0, page_rect.y1);
        Rect::new(
            x0,
            y0,
            r.x1.clamp(x0, page_rect.x1),
            r.y1.clamp(y0, page_rect.y1),
        )
    };
    // Whether every element at a level had its own box.
    let (mut all_words, mut all_lines, mut all_blocks) = (true, true, true);
    let mut blocks = Vec::new();
    let mut processing = Vec::new();
    for (kind, r, open) in raw {
        processing.push(open.as_ref().and_then(|b| b.processing.clone()));
        let lang = open.as_ref().and_then(|b| b.lang.clone());
        all_blocks &= r.is_some()
            || open
                .as_ref()
                .is_some_and(|b| b.lines.iter().any(|l| l.0.is_some()));
        let mut lines = Vec::new();
        for (lr, words, hyphen) in open.map(|b| b.lines).unwrap_or_default() {
            all_lines &= lr.is_some() || words.iter().any(|w| w.0.is_some());
            let mut out = Vec::new();
            for (wr, text, conf) in words {
                all_words &= wr.is_some();
                out.push((wr.map(to_px), text, conf));
            }
            let lrect = lr
                .map(to_px)
                .or_else(|| Rect::union_all(out.iter().filter_map(|w| w.0.as_ref())));
            lines.push((lrect, out, hyphen));
        }
        let brect = r
            .map(to_px)
            .or_else(|| Rect::union_all(lines.iter().filter_map(|l| l.0.as_ref())))
            .unwrap_or(page_rect);
        let lines: Vec<Line> = lines
            .into_iter()
            .map(|(lr, words, hyphen)| {
                let lrect = lr.unwrap_or(brect);
                Line {
                    rect: lrect,
                    words: words
                        .into_iter()
                        .map(|(wr, text, conf)| Word {
                            rect: wr.unwrap_or(lrect),
                            text,
                            conf,
                        })
                        .collect(),
                    hyphen,
                }
            })
            .collect();
        blocks.push(Block {
            kind,
            rect: brect,
            lang,
            lines,
        });
    }
    let granularity = if all_words {
        Granularity::Word
    } else if all_lines {
        Granularity::Line
    } else if all_blocks {
        Granularity::Block
    } else {
        Granularity::Page
    };
    // A stored file says at which level its engine gave real boxes, though
    // its writer put a rectangle on every String; the coarser of the two
    // is the truth.
    let declared = settings
        .lines()
        .find_map(|l| l.trim().strip_prefix("granularity="))
        .and_then(|g| match g.trim() {
            "word" => Some(Granularity::Word),
            "line" => Some(Granularity::Line),
            "block" => Some(Granularity::Block),
            "page" => Some(Granularity::Page),
            _ => None,
        });
    let granularity = declared.map_or(granularity, |d| d.max(granularity));
    Ok((
        Page {
            width: page_rect.x1,
            height: page_rect.y1,
            granularity,
            blocks,
        },
        unit,
        processing,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::text;

    #[test]
    fn blocks_that_keep_locs_words_are_told_by_their_processing() {
        let block = |refs: &str| {
            format!(
                "<TextBlock {refs}><TextLine>\
                 <String HPOS=\"1\" VPOS=\"1\" WIDTH=\"2\" HEIGHT=\"2\" CONTENT=\"w\"/>\
                 </TextLine></TextBlock>"
            )
        };
        let xml = format!(
            "<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v4#\"><Layout>\
             <Page WIDTH=\"10\" HEIGHT=\"10\"><PrintSpace>{}{}{}{}</PrintSpace></Page></Layout></alto>",
            block(""),
            block("PROCESSINGREFS=\"PROC_LOC\""),
            block("PROCESSINGREFS=\"PROC_X PROC_LOC\""),
            block("PROCESSINGREFS=\"PROC_LOCAL\""),
        );
        let (page, loc) = parse_with_loc_blocks(xml.as_bytes(), &ParseOptions::default()).unwrap();
        assert_eq!(page.blocks.len(), 4);
        assert_eq!(loc, [false, true, true, false]);
    }

    const KRAKEN: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v4#">
  <Description><MeasurementUnit>inch1200</MeasurementUnit></Description>
  <Layout><Page ID="p" WIDTH="2400" HEIGHT="3600" PHYSICAL_IMG_NR="1"><PrintSpace>
    <ComposedBlock ID="c"><TextBlock ID="b" HPOS="120" VPOS="120" WIDTH="1200" HEIGHT="400" LANG="eng">
      <TextLine ID="l" HPOS="120" VPOS="120" WIDTH="1200" HEIGHT="100">
        <Shape><Polygon POINTS="0 0 1 1"/></Shape>
        <String CONTENT="Ein&amp;" HPOS="120" VPOS="120" WIDTH="400" HEIGHT="100" WC="0.5"/><SP/>
        <String CONTENT="Wort" HPOS="600" VPOS="120" WIDTH="400" HEIGHT="100"/>
        <HYP CONTENT="¬"/>
      </TextLine>
      <TextLine ID="l2"><String CONTENT="ende"/></TextLine>
    </TextBlock></ComposedBlock>
    <Illustration ID="i" HPOS="0" VPOS="2400" WIDTH="2400" HEIGHT="1200"/>
  </PrintSpace></Page></Layout>
</alto>"#;

    #[test]
    fn reads_units_and_structure() {
        assert!(matches!(
            parse(KRAKEN.as_bytes(), &ParseOptions::default()),
            Err(ParseError::NeedsDpi(_))
        ));
        let opts = ParseOptions {
            dpi: Some(300.0),
            ..ParseOptions::default()
        };
        let p = parse(KRAKEN.as_bytes(), &opts).unwrap();
        assert_eq!((p.width, p.height), (600.0, 900.0));
        assert_eq!(
            p.granularity,
            Granularity::Block,
            "a line with no box of its own"
        );
        assert_eq!(p.blocks.len(), 2);
        let b = &p.blocks[0];
        assert_eq!(b.rect, Rect::new(30.0, 30.0, 330.0, 130.0));
        assert_eq!(b.lang, None, "LANG in engine ALTO is ignored");
        assert_eq!(b.lines[0].words[0].text, "Ein&");
        assert_eq!(b.lines[0].words[0].conf, Some(0.5));
        assert_eq!(b.lines[1].words[0].rect, b.rect, "inherits the block's box");
        assert_eq!(p.blocks[1].kind, BlockKind::Illustration);
        assert_eq!(text(&p), "Ein& Wort¬\nende");
        let mm = KRAKEN.replace("inch1200", "mm10");
        let p = parse(mm.as_bytes(), &opts).unwrap();
        assert!((p.width - 2400.0 * 300.0 / 254.0).abs() < 1e-9);
    }

    #[test]
    fn a_line_merge_is_told_by_its_post_processing_step() {
        let doc = |ocr: &str, post: &str, word: &str| {
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><MeasurementUnit>pixel</MeasurementUnit>
<OCRProcessing ID="OCR_0"><ocrProcessingStep><processingSoftware><softwareName>{ocr}</softwareName></processingSoftware></ocrProcessingStep>{post}</OCRProcessing></Description>
<Layout><Page ID="p" WIDTH="100" HEIGHT="100"><PrintSpace><TextBlock HPOS="0" VPOS="0" WIDTH="100" HEIGHT="50">
<TextLine HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"><String CONTENT="{word}" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"/></TextLine>
</TextBlock></PrintSpace></Page></Layout></alto>"#
            )
        };
        let post = |name: &str| {
            format!("<postProcessingStep><processingSoftware><softwareCreator>c</softwareCreator><softwareName>{name}</softwareName></processingSoftware></postProcessingStep>")
        };
        let merged = doc("tesseract", &post(LINE_MERGE_SOFTWARE), "a");
        parse(merged.as_bytes(), &ParseOptions::default()).unwrap();
        assert!(is_line_merge(merged.as_bytes()));
        // Another post step, no post step, and the name anywhere else are not a merge.
        assert!(!is_line_merge(
            doc("tesseract", &post("deskew"), "a").as_bytes()
        ));
        assert!(!is_line_merge(doc("tesseract", "", "a").as_bytes()));
        assert!(!is_line_merge(
            doc(LINE_MERGE_SOFTWARE, "", LINE_MERGE_SOFTWARE).as_bytes()
        ));
        assert!(!is_line_merge(b"not xml <"));
    }

    #[test]
    fn a_line_merges_lines_are_told_apart_only_when_the_count_agrees() {
        let doc = |settings: &str, software: &str| {
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><MeasurementUnit>pixel</MeasurementUnit>
<OCRProcessing ID="OCR_0"><ocrProcessingStep><processingStepSettings>lines_model=9</processingStepSettings></ocrProcessingStep><postProcessingStep>{settings}<processingSoftware><softwareName>{software}</softwareName></processingSoftware></postProcessingStep></OCRProcessing></Description>
<Layout><Page ID="p" WIDTH="100" HEIGHT="100"><PrintSpace><TextBlock HPOS="0" VPOS="0" WIDTH="100" HEIGHT="50">
<TextLine HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"><String CONTENT="a" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"/><SP/><String CONTENT="b" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"/></TextLine>
<TextLine HPOS="0" VPOS="10" WIDTH="100" HEIGHT="10"><String CONTENT="c" HPOS="0" VPOS="10" WIDTH="40" HEIGHT="10"/></TextLine>
<TextLine HPOS="0" VPOS="20" WIDTH="100" HEIGHT="10"><String CONTENT="d" WC="0.5" HPOS="0" VPOS="20" WIDTH="100" HEIGHT="10"/></TextLine>
</TextBlock></PrintSpace></Page></Layout></alto>"#
            )
        };
        let lines = |settings: &str, software: &str| {
            let xml = doc(settings, software);
            let page = parse(xml.as_bytes(), &ParseOptions::default()).unwrap();
            line_merge_lines(xml.as_bytes(), &page)
        };
        let set = |s: &str| format!("<processingStepSettings>{s}</processingStepSettings>");
        // A word with a box of its own, and one with a confidence, are LoC's.
        assert_eq!(
            lines(
                &set("lines_read=2\nlines_model=1\nlines_fallback=1"),
                LINE_MERGE_SOFTWARE
            ),
            Some(vec![vec![true, false, false]])
        );
        // Another count, no count, no settings, and a file that isn't a merge.
        for (settings, software) in [
            (set("lines_model=2"), LINE_MERGE_SOFTWARE),
            (set("lines_model=0"), LINE_MERGE_SOFTWARE),
            (set("lines_read=1"), LINE_MERGE_SOFTWARE),
            (set("lines_model=x"), LINE_MERGE_SOFTWARE),
            (String::new(), LINE_MERGE_SOFTWARE),
            (set("lines_model=1"), "deskew"),
        ] {
            assert_eq!(lines(&settings, software), None, "{settings} {software}");
        }
    }

    #[test]
    fn a_declared_granularity_is_kept_when_coarser() {
        let doc = |settings: &str| {
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v4#"><Description><MeasurementUnit>pixel</MeasurementUnit>
<Processing ID="p"><processingStep><processingStepSettings>{settings}</processingStepSettings></processingStep></Processing></Description>
<Layout><Page ID="p" WIDTH="100" HEIGHT="100"><PrintSpace><TextBlock HPOS="0" VPOS="0" WIDTH="100" HEIGHT="50">
<TextLine HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"><String CONTENT="a" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"/><SP/><String CONTENT="b" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="10"/></TextLine>
</TextBlock></PrintSpace></Page></Layout></alto>"#
            )
        };
        let g = |settings: &str| {
            parse(doc(settings).as_bytes(), &ParseOptions::default())
                .unwrap()
                .granularity
        };
        assert_eq!(
            g("ocr_engine=x&amp;y\ngranularity=line\ndpi=300"),
            Granularity::Line
        );
        assert_eq!(g("granularity=block"), Granularity::Block);
        assert_eq!(g("granularity=word"), Granularity::Word);
        assert_eq!(g("granularity=bogus"), Granularity::Word);
        assert_eq!(g("ocr_engine=x"), Granularity::Word);
    }

    #[test]
    fn written_line_level_pages_read_back_as_line_level() {
        let r = |x0, x1| Rect::new(x0, 0.0, x1, 10.0);
        let page = Page {
            width: 100.0,
            height: 100.0,
            granularity: Granularity::Line,
            blocks: vec![Block {
                kind: BlockKind::Text,
                rect: r(0.0, 100.0),
                lang: None,
                lines: vec![Line {
                    rect: r(0.0, 100.0),
                    words: ["a", "b"]
                        .map(|t| Word {
                            rect: r(0.0, 100.0),
                            text: t.into(),
                            conf: None,
                        })
                        .to_vec(),
                    hyphen: None,
                }],
            }],
        };
        let desc = crate::Description {
            ocr: crate::Step {
                settings: vec![("granularity".into(), "line".into())],
                ..crate::Step::default()
            },
            ..crate::Description::default()
        };
        let xml = crate::write(&page, &desc, "eng");
        let back = parse(xml.as_bytes(), &ParseOptions::default()).unwrap();
        assert_eq!(back.granularity, Granularity::Line);
    }

    #[test]
    fn refuses_bad_alto() {
        let opts = ParseOptions {
            dpi: Some(300.0),
            ..ParseOptions::default()
        };
        let err = |x: &str, o: &ParseOptions| parse(x.as_bytes(), o).unwrap_err();
        assert_eq!(
            err(&KRAKEN.replace("inch1200", "furlong"), &opts),
            ParseError::Unit("furlong".into())
        );
        assert_eq!(
            err(&KRAKEN.replace("</PrintSpace></Page>", "</PrintSpace></Page><Page ID=\"q\" WIDTH=\"1\" HEIGHT=\"1\" PHYSICAL_IMG_NR=\"2\"/>"), &opts),
            ParseError::Pages
        );
        assert!(matches!(
            err(&KRAKEN.replace("WC=\"0.5\"", "WC=\"x\""), &opts),
            ParseError::Value(_)
        ));
        let few = ParseOptions {
            max_strings: 2,
            ..opts
        };
        assert_eq!(err(KRAKEN, &few), ParseError::Limit("strings per page"));
        let short = ParseOptions {
            max_content: 3,
            ..opts
        };
        assert_eq!(err(KRAKEN, &short), ParseError::Limit("CONTENT length"));
        assert!(matches!(
            err("<x/>", &opts),
            ParseError::Alto(AltoError::NotAlto)
        ));
        let zero = ParseOptions {
            dpi: Some(0.0),
            ..opts
        };
        assert!(matches!(err(KRAKEN, &zero), ParseError::Value(_)));
        let nan = ParseOptions {
            dpi: Some(f64::NAN),
            ..opts
        };
        assert!(matches!(err(KRAKEN, &nan), ParseError::Value(_)));
        // Foreign XML with ALTO's element names is not the page.
        let foreign = KRAKEN.replace(
            "<Layout>",
            "<Tags><OtherTag ID=\"t\"><XmlData><x:Page xmlns:x=\"urn:x\" WIDTH=\"9\" HEIGHT=\"9\"/><x:MeasurementUnit xmlns:x=\"urn:x\">pixel</x:MeasurementUnit></XmlData></OtherTag></Tags><Layout>",
        );
        assert_eq!(parse(foreign.as_bytes(), &opts).unwrap().width, 600.0);
        // In the file's unit nothing is scaled, with or without a dpi,
        // and the unit is the page's, not the foreign one or a comment's.
        let noted = foreign.replace(
            "<Description>",
            "<!-- <MeasurementUnit>mm10</MeasurementUnit> --><Description>",
        );
        for o in [&opts, &ParseOptions::default()] {
            let (p, unit) = parse_in_file_units(noted.as_bytes(), o).unwrap();
            assert_eq!(
                (p.width, p.height, unit.as_str()),
                (2400.0, 3600.0, "inch1200")
            );
        }
        let spaced = KRAKEN.replace("<MeasurementUnit>", "<MeasurementUnit >");
        let (_, unit) = parse_in_file_units(spaced.as_bytes(), &opts).unwrap();
        assert_eq!(unit, "inch1200");
        let odd = KRAKEN.replace("inch1200", "furlong");
        assert!(matches!(
            parse_in_file_units(odd.as_bytes(), &opts),
            Err(ParseError::Unit(_))
        ));
        // Boxes past the page are clamped to it.
        let wide = KRAKEN.replace(
            "HPOS=\"600\" VPOS=\"120\" WIDTH=\"400\"",
            "HPOS=\"2000\" VPOS=\"120\" WIDTH=\"4000\"",
        );
        let p = parse(wide.as_bytes(), &opts).unwrap();
        assert_eq!(p.blocks[0].lines[0].words[1].rect.x1, 600.0);
        // A TextBlock inside another ends it.
        let nested = KRAKEN
            .replace(
                "<TextLine ID=\"l2\">",
                "<TextBlock ID=\"inner\"><TextLine ID=\"l2\">",
            )
            .replace(
                "</TextBlock></ComposedBlock>",
                "</TextBlock></TextBlock></ComposedBlock>",
            );
        let p = parse(nested.as_bytes(), &opts).unwrap();
        assert_eq!(text(&p), "Ein& Wort¬\n\nende");
    }

    #[test]
    fn languages_are_kept_only_when_asked() {
        let opts = ParseOptions {
            dpi: Some(300.0),
            ..ParseOptions::default()
        };
        let xml = KRAKEN.replace("LANG=\"eng\"", "LANGUAGE=\"CHR\"");
        assert_eq!(parse(xml.as_bytes(), &opts).unwrap().blocks[0].lang, None);
        let page = parse_with_languages(xml.as_bytes(), &opts).unwrap();
        assert_eq!(page.blocks[0].lang.as_deref(), Some("chr"));
        assert_eq!(page.blocks[1].lang, None);
        let page = parse_with_languages(KRAKEN.as_bytes(), &opts).unwrap();
        assert_eq!(page.blocks[0].lang.as_deref(), Some("eng"));
        // Otherwise the same page.
        let mut plain = parse(KRAKEN.as_bytes(), &opts).unwrap();
        plain.blocks[0].lang = Some("eng".into());
        assert_eq!(plain, page);
    }
}
