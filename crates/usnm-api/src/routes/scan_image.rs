//! The address of a page's scan, from its stored ALTO (#2044).
//!
//! Our OCR writes the URL of the image it read into the ALTO's
//! `sourceImageInformation/fileName`: LoC's IIIF full JPEG
//! (`<iiif base>/full/full/0/default.jpg`) or the JP2 on LoC's storage
//! service, which names the same image (the IIIF id is the JP2's path with
//! `:` for `/`). The layout route already reads that file, so the address
//! costs no lookup and no request to loc.gov. Anything else in `fileName`
//! (another host, a reduced rendition, a local path) gives no address: the
//! boxes of a layout are in pixels of the full image, and only an address
//! known to name that image is handed to a browser.

/// Where LoC's IIIF image service keeps a page (`<root><id>`).
const IIIF_ROOT: &str = "https://tile.loc.gov/image-services/iiif/";
/// Where LoC's storage service keeps a page's JP2 (`<root><path>.jp2`).
const STORAGE_ROOT: &str = "https://tile.loc.gov/storage-services/service/";
/// The renditions of the IIIF service that are the whole image at full size.
const FULL: [&str; 2] = ["/full/full/0/default.jpg", "/full/max/0/default.jpg"];
/// `fileName` is in the ALTO's `Description`, ahead of the layout.
const HEAD: usize = 64 * 1024;
const MAX_ID: usize = 512;

/// The full-size JPEG of the image at `base`.
pub(super) fn full(base: &str) -> String {
    format!("{base}{}", FULL[0])
}

/// The IIIF base of the scan a stored ALTO was read from, if its
/// `fileName` is one of the two LoC addresses our OCR writes.
pub(super) fn iiif_base(xml: &[u8]) -> Option<String> {
    let head = &xml[..xml.len().min(HEAD)];
    let head = std::str::from_utf8(head)
        .or_else(|e| std::str::from_utf8(&head[..e.valid_up_to()]))
        .ok()?;
    let info = head.split_once("<sourceImageInformation>")?.1;
    let info = info.split_once("</sourceImageInformation>")?.0;
    let name = info.split_once("<fileName>")?.1;
    let name = name.split_once("</fileName>")?.0.trim();
    of_url(name)
}

fn of_url(url: &str) -> Option<String> {
    let id = if let Some(rest) = url.strip_prefix(IIIF_ROOT) {
        let id = FULL.iter().find_map(|f| rest.strip_suffix(f))?;
        id.strip_prefix("service:")?.to_owned()
    } else {
        let path = url.strip_prefix(STORAGE_ROOT)?.strip_suffix(".jp2")?;
        if path.contains(':') {
            return None;
        }
        path.replace('/', ":")
    };
    let safe = |s: &str| {
        !s.is_empty()
            && !s.starts_with('.')
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
    };
    (id.len() <= MAX_ID && id.split(':').all(safe)).then(|| format!("{IIIF_ROOT}service:{id}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE: &str = "https://tile.loc.gov/image-services/iiif/service:ndnp:az:batch_az_agave_ver01:data:sn84024828:00211100618:1894062301:0285";

    fn alto(name: &str) -> Vec<u8> {
        format!(
            "<alto><Description><sourceImageInformation>\n<fileName>{name}</fileName>\
             <fileIdentifier fileIdentifierLocation=\"sha256\">ab12</fileIdentifier>\
             </sourceImageInformation></Description><Layout/></alto>"
        )
        .into_bytes()
    }

    #[test]
    fn both_addresses_our_ocr_writes_name_the_same_image() {
        assert_eq!(iiif_base(&alto(&full(BASE))).as_deref(), Some(BASE));
        assert_eq!(
            iiif_base(&alto(&format!("{BASE}/full/max/0/default.jpg"))).as_deref(),
            Some(BASE)
        );
        let jp2 = "https://tile.loc.gov/storage-services/service/ndnp/az/batch_az_agave_ver01/data/sn84024828/00211100618/1894062301/0285.jp2";
        assert_eq!(iiif_base(&alto(jp2)).as_deref(), Some(BASE));
    }

    #[test]
    fn anything_else_gives_no_address() {
        for name in [
            "fixture.jp2",
            "/tmp/x/page.jpg",
            "",
            // A reduced rendition: the boxes aren't in its pixels.
            &format!("{BASE}/full/pct:50/0/default.jpg"),
            &format!("{BASE}/full/2000,/0/default.jpg"),
            // The bare base, and a base that isn't a service id.
            BASE,
            "https://tile.loc.gov/image-services/iiif/public:x/full/full/0/default.jpg",
            // Another host, a look-alike host, and plain http.
            "https://example.org/image-services/iiif/service:a/full/full/0/default.jpg",
            "https://tile.loc.gov.example.org/storage-services/service/a/b.jp2",
            "http://tile.loc.gov/storage-services/service/a/b.jp2",
            // Paths that climb, are empty in part, or carry a query or markup.
            "https://tile.loc.gov/storage-services/service/a/../b.jp2",
            "https://tile.loc.gov/storage-services/service/a//b.jp2",
            "https://tile.loc.gov/storage-services/service/a/b.jp2?x=1",
            "https://tile.loc.gov/storage-services/service/a:b/c.jp2",
            "https://tile.loc.gov/storage-services/service/a/b&amp;c.jp2",
            "https://tile.loc.gov/image-services/iiif/service:a%2F..:b/full/full/0/default.jpg",
        ] {
            assert_eq!(iiif_base(&alto(name)), None, "{name}");
        }
        assert_eq!(iiif_base(b"<alto/>"), None);
        // Only the name inside sourceImageInformation counts.
        let stray = format!("<alto><fileName>{}</fileName></alto>", full(BASE));
        assert_eq!(iiif_base(stray.as_bytes()), None);
        let long = format!("{STORAGE_ROOT}{}.jp2", "a/".repeat(300) + "b");
        assert_eq!(iiif_base(&alto(&long)), None);
    }

    #[test]
    fn the_name_is_looked_for_only_at_the_head_of_the_file() {
        let mut xml = vec![b' '; HEAD];
        xml.extend(alto(&full(BASE)));
        assert_eq!(iiif_base(&xml), None);
        // A multi-byte character cut by the head's end doesn't lose the name.
        let mut xml = alto(&full(BASE));
        xml.extend("é".repeat(HEAD).as_bytes());
        assert_eq!(iiif_base(&xml[..HEAD + 1]).as_deref(), Some(BASE));
    }
}
