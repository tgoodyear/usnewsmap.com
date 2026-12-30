//! The notes our own OCR leaves in the header of a stored ALTO, read by their exact form.

/// The `fileIdentifierLocation` of the note the BOINC controller puts in the
/// published ALTO of a read made under a column-cut plan's pinned re-read
/// list (#2122). Its value is the list's sha256 (64 lowercase hex digits).
pub const COLUMN_CUT_REREAD_NOTE: &str = "usnm_column_cut_reread";

/// The re-read list's sha256 from a published ALTO's
/// [`COLUMN_CUT_REREAD_NOTE`], or none. Only the exact form the controller
/// writes counts, once, with a value of 64 lowercase hex digits: an ALTO
/// with no note, two notes or another value is not a re-read.
pub fn column_cut_reread(alto: &[u8]) -> Option<String> {
    let open = format!("fileIdentifierLocation=\"{COLUMN_CUT_REREAD_NOTE}\">");
    let name = COLUMN_CUT_REREAD_NOTE.as_bytes();
    let count = alto.windows(name.len()).filter(|w| *w == name).count();
    if count != 1 {
        return None;
    }
    let at = alto
        .windows(open.len())
        .position(|w| w == open.as_bytes())?
        + open.len();
    let rest = alto.get(at..)?;
    let end = rest.iter().position(|b| *b == b'<')?;
    let value = std::str::from_utf8(&rest[..end]).ok()?;
    is_sha256(value).then(|| value.to_owned())
}

/// 64 lowercase hex digits.
pub fn is_sha256(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// The `fileIdentifierLocation` of the BOINC host that read the page.
pub const BOINC_HOST_NOTE: &str = "usnm_boinc_host";

/// What a stored ALTO's header says about how the page was read.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Reading {
    /// The engine's full tag (`tesseract/5.5.0 profile=frak2021 ...`). BOINC reads don't hold
    /// one.
    pub engine: Option<String>,
    /// The program and its version as `<name>/<version>`, from a header with no full tag.
    pub software: Option<String>,
    /// When the page was read, as written in the header. BOINC reads don't hold it.
    pub processed: Option<String>,
    /// The BOINC hosts its notes name. The controller adds its note to the worker's own XML and
    /// leaves any the worker wrote, so a second one is the worker's word.
    pub hosts: Vec<u64>,
    /// The re-read list it was read under ([`column_cut_reread`]).
    pub column_cut_reread: Option<String>,
}

/// Reads [`Reading`] from `alto`. The controller's notes are looked for in all of it, as the
/// import does: nothing the worker wrote before them, such as a comment, hides them.
pub fn reading(alto: &[u8]) -> Reading {
    let text = String::from_utf8_lossy(alto);
    let head = text.split("<Layout").next().unwrap_or_default();
    let engine = between(head, "<processingStepSettings>", "<")
        .and_then(|s| s.lines().next())
        .and_then(|l| l.strip_prefix("ocr_engine=").or(l.strip_prefix("engine=")))
        .map(|tag| tag.trim().to_owned());
    let software = match engine {
        Some(_) => None,
        None => between(head, "<softwareName>", "<")
            .and_then(|s| s.trim().split_once(' '))
            .map(|(name, version)| format!("{name}/{version}")),
    };
    let processed = between(head, "<processingDateTime>", "<").map(|t| t.trim().to_owned());
    let hosts = text
        .split(&format!("fileIdentifierLocation=\"{BOINC_HOST_NOTE}\">"))
        .skip(1)
        .filter_map(|rest| rest.split_once('<')?.0.trim().parse().ok())
        .collect();
    Reading {
        engine,
        software,
        processed,
        hosts,
        column_cut_reread: column_cut_reread(alto),
    }
}

/// The text between the first `open` and the next `close`.
fn between<'a>(s: &'a str, open: &str, close: &str) -> Option<&'a str> {
    let (_, rest) = s.split_once(open)?;
    Some(rest.split_once(close)?.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_boinc_read_names_its_host_and_list_but_no_profile() {
        let list = "ab".repeat(32);
        let r = reading(
            format!(
                "<alto><Description><fileIdentifier \
                 fileIdentifierLocation=\"usnm_boinc_host\">208</fileIdentifier><fileIdentifier \
                 fileIdentifierLocation=\"usnm_column_cut_reread\">{list}</fileIdentifier>\
                 <softwareName>tesseract 5.5.0</softwareName></Description><Layout>"
            )
            .as_bytes(),
        );
        assert_eq!(
            r,
            Reading {
                engine: None,
                software: Some("tesseract/5.5.0".into()),
                processed: None,
                hosts: vec![208],
                column_cut_reread: Some(list),
            }
        );
    }

    #[test]
    fn a_note_the_worker_wrote_does_not_hide_the_controllers() {
        let note = |h: &str| {
            format!(
                "<fileIdentifier fileIdentifierLocation=\"usnm_boinc_host\">{h}</fileIdentifier>"
            )
        };
        let alto = format!("<alto>{}<!-- <Layout -->{}", note("999"), note("208"));
        assert_eq!(reading(alto.as_bytes()).hosts, [999, 208]);
        let list = "ab".repeat(32);
        let alto = format!(
            "<alto><!-- <Layout --><fileIdentifier \
             fileIdentifierLocation=\"usnm_column_cut_reread\">{list}</fileIdentifier>"
        );
        assert_eq!(reading(alto.as_bytes()).column_cut_reread, Some(list));
    }

    #[test]
    fn a_worker_read_names_its_engine_and_the_page_text_is_not_searched() {
        let r = reading(
            b"<alto><processingDateTime>2026-10-18T14:26:04Z</processingDateTime>\
              <processingStepSettings>ocr_engine=tesseract/5.5.0 profile=frak2021 image=x\n\
              granularity=word</processingStepSettings><softwareName>tesseract</softwareName>\
              <Layout><softwareName>other 1.0</softwareName>",
        );
        assert_eq!(
            r,
            Reading {
                engine: Some("tesseract/5.5.0 profile=frak2021 image=x".into()),
                processed: Some("2026-10-18T14:26:04Z".into()),
                ..Reading::default()
            }
        );
        assert_eq!(reading(b"not xml"), Reading::default());
    }
}
