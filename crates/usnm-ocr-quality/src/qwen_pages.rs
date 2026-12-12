//! The page images a `usnm_qwen` unit's crops are cut from, shared by the
//! container worker (`usnm-boinc qwen work`) and the native app
//! (`usnm-qwen-app`) (#794).
//!
//! A single-page unit decodes its page once, up front. A bundle checks every
//! page up front (slice checksum, size from the image header, every crop
//! inside its page) but decodes one page at a time, as the crops reach it,
//! and drops the previous page first. Decoded memory is therefore one page's
//! however many pages the bundle holds, and the `image` crate's default
//! 512 MiB allocation limit bounds that page.
//!
//! A pre-cut unit (#2089) carries no page: its blob is one image per crop,
//! cut when the unit was staged. Each is checked up front (checksum, and the
//! size of its crop's box from the image header) and decoded as its crop is
//! read. [`QwenPages::cut_for`] gives a reader the image and the box to cut
//! for either kind of unit.
use anyhow::{ensure, Context};
use image::GenericImageView as _;
use usnm_ocr_contract::qwen::{Crop, Job};

/// The decoded page for the crop being read: at most one at a time.
#[derive(Default)]
pub struct QwenPages {
    current: Option<(String, image::DynamicImage)>,
}

impl QwenPages {
    /// Checks `blob` (`page.jpg` as read: one page, or a bundle's pages end
    /// to end) against `job` before any model loads, and decodes a single
    /// page.
    pub fn open(job: &Job, blob: &[u8]) -> anyhow::Result<Self> {
        if let Some(precut) = &job.precut {
            for (s, c) in precut.snippets.iter().zip(&job.crops) {
                let bytes = s.extract(blob).with_context(|| format!("crop {}", c.id))?;
                let size = image::ImageReader::new(std::io::Cursor::new(bytes))
                    .with_guessed_format()
                    .context("reading a snippet header")?
                    .into_dimensions()
                    .with_context(|| format!("reading the size of crop {}", c.id))?;
                check_snippet_size(c, size)?;
            }
            return Ok(Self::default());
        }
        if job.pages.is_empty() {
            let page = image::load_from_memory(blob).context("decoding page.jpg")?;
            check_inside(&job.crops, page.dimensions(), "")?;
            return Ok(Self {
                current: Some((job.doc_id.clone(), page)),
            });
        }
        for bp in &job.pages {
            let slice = bp
                .input
                .extract(blob, "page")
                .with_context(|| format!("bundle page {}", bp.doc_id))?;
            let size = image::ImageReader::new(std::io::Cursor::new(slice))
                .with_guessed_format()
                .context("reading a bundle page header")?
                .into_dimensions()
                .with_context(|| format!("reading the size of {}", bp.doc_id))?;
            check_inside(&bp.crops, size, &bp.doc_id)?;
        }
        Ok(Self::default())
    }

    /// The decoded page `crop` is cut from. In a bundle the crop id is
    /// `<doc_id>:<crop id>`; moving to another page drops the decoded one
    /// before decoding the next.
    pub fn page_for(
        &mut self,
        job: &Job,
        blob: &[u8],
        crop: &Crop,
    ) -> anyhow::Result<&image::DynamicImage> {
        let Some(doc) = bundle_doc(job, crop)? else {
            return self.single_page();
        };
        if self.current.as_ref().is_none_or(|(d, _)| d != doc) {
            self.current = None;
            let page = decode_bundle_page(job, blob, doc)?;
            self.current = Some((doc.to_owned(), page));
        }
        self.current
            .as_ref()
            .map(|(_, page)| page)
            .context("missing decoded page")
    }

    /// The page of a single-page unit, decoded by [`QwenPages::open`]. Needs no `&mut`, so
    /// readers on several threads can cut from it at once.
    pub fn single_page(&self) -> anyhow::Result<&image::DynamicImage> {
        self.current
            .as_ref()
            .map(|(_, page)| page)
            .context("missing decoded page")
    }

    /// The image to cut `crop` from, and the crop with its box in that image: the page and
    /// the crop as listed, or a pre-cut unit's snippet and the whole of it. The pixels are the
    /// same either way when the snippet was stored without loss.
    pub fn cut_for(
        &mut self,
        job: &Job,
        blob: &[u8],
        crop: &Crop,
    ) -> anyhow::Result<(&image::DynamicImage, Crop)> {
        let Some(precut) = &job.precut else {
            return Ok((self.page_for(job, blob, crop)?, crop.clone()));
        };
        self.current = None;
        let at = job
            .crops
            .iter()
            .position(|c| c.id == crop.id)
            .with_context(|| format!("crop {} is not in the job", crop.id))?;
        let bytes = precut
            .snippets
            .get(at)
            .context("missing snippet")?
            .extract(blob)?;
        let image = image::load_from_memory(bytes)
            .with_context(|| format!("decoding the snippet of crop {}", crop.id))?;
        let (w, h) = image.dimensions();
        check_snippet_size(crop, (w, h))?;
        let (_, image) = self.current.insert((crop.id.clone(), image));
        Ok((
            image,
            Crop {
                rect: [0, 0, w, h],
                ..crop.clone()
            },
        ))
    }

    /// The doc id of the page decoded now, if any.
    pub fn decoded(&self) -> Option<&str> {
        self.current.as_ref().map(|(d, _)| d.as_str())
    }
}

/// The doc id of the bundle page `crop` is cut from (its id is `<doc_id>:<crop id>`), or
/// `None` for a single-page unit. A pre-cut unit carries no page and is refused.
pub fn bundle_doc<'c>(job: &Job, crop: &'c Crop) -> anyhow::Result<Option<&'c str>> {
    ensure!(job.precut.is_none(), "a pre-cut unit carries no page");
    if job.pages.is_empty() {
        return Ok(None);
    }
    let (doc, _) = crop
        .id
        .split_once(':')
        .context("bundle crop id missing doc_id prefix")?;
    Ok(Some(doc))
}

/// Decodes bundle page `doc` from `blob` (a bundle's pages end to end). It holds no state, so a
/// caller that shares pages between threads can decode outside its own locks.
pub fn decode_bundle_page(
    job: &Job,
    blob: &[u8],
    doc: &str,
) -> anyhow::Result<image::DynamicImage> {
    let bp = job
        .pages
        .iter()
        .find(|p| p.doc_id == doc)
        .with_context(|| format!("bundle page {doc} not found"))?;
    let slice = bp.input.extract(blob, "page")?;
    image::load_from_memory(slice).with_context(|| format!("decoding page.jpg for {doc}"))
}

fn check_snippet_size(c: &Crop, (w, h): (u32, u32)) -> anyhow::Result<()> {
    let [x0, y0, x1, y1] = c.rect;
    ensure!(
        x1.checked_sub(x0) == Some(w) && y1.checked_sub(y0) == Some(h),
        "the snippet of crop {} is {w}x{h}, not its box {:?}",
        c.id,
        c.rect
    );
    Ok(())
}

fn check_inside(crops: &[Crop], (w, h): (u32, u32), doc: &str) -> anyhow::Result<()> {
    for c in crops {
        let [_, _, x1, y1] = c.rect;
        let id = if doc.is_empty() {
            c.id.clone()
        } else {
            format!("{doc}:{}", c.id)
        };
        ensure!(
            x1 <= w && y1 <= h,
            "crop {id} {:?} is outside a {w}x{h} page",
            c.rect
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_ocr_contract::{
        quality::{BundleSlice, Input},
        qwen::{BundlePage, Engine, VERSION},
    };

    fn jpeg(w: u32, h: u32, shade: u8) -> Vec<u8> {
        let img = image::GrayImage::from_pixel(w, h, image::Luma([shade]));
        let mut out = std::io::Cursor::new(Vec::new());
        image::DynamicImage::ImageLuma8(img)
            .write_to(&mut out, image::ImageFormat::Jpeg)
            .unwrap();
        out.into_inner()
    }

    fn crop(id: &str, rect: [u32; 4]) -> Crop {
        Crop {
            rect,
            id: id.into(),
            loc_text: String::new(),
            stratum: "body".into(),
        }
    }

    fn bundle(pages: &[(&str, Vec<u8>, [u32; 4])]) -> (Job, Vec<u8>) {
        let mut blob = Vec::new();
        let mut bundle_pages = Vec::new();
        let mut crops = Vec::new();
        for (doc, bytes, rect) in pages {
            bundle_pages.push(BundlePage {
                crops: vec![crop("c01", *rect)],
                doc_id: (*doc).into(),
                group: "g".into(),
                input: BundleSlice::of(blob.len() as u64, bytes, "test"),
                language: "eng".into(),
            });
            crops.push(crop(&format!("{doc}:c01"), *rect));
            blob.extend_from_slice(bytes);
        }
        let job = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: 60,
            crops,
            doc_id: pages[0].0.into(),
            engine: Engine {
                image: String::new(),
                llama: String::new(),
                models: vec![],
                weights: String::new(),
            },
            gpu_timeout_secs: 60,
            group: "g".into(),
            input: Input::of(&blob, "bundle:page.jpg"),
            language: "eng".into(),
            max_tokens_per_1000px2: 4,
            pages: bundle_pages,
            prompt_version: 1,
            model: None,
            page_mode: None,
            precut: None,
        };
        (job, blob)
    }

    #[test]
    fn bundle_decodes_one_page_at_a_time() {
        let (job, blob) = bundle(&[
            ("page_one", jpeg(40, 30, 10), [0, 0, 20, 10]),
            ("page_two", jpeg(64, 48, 200), [0, 0, 64, 48]),
        ]);
        let mut pages = QwenPages::open(&job, &blob).unwrap();
        assert_eq!(pages.decoded(), None, "a bundle decodes nothing up front");

        let first = pages.page_for(&job, &blob, &job.crops[0]).unwrap();
        assert_eq!(first.dimensions(), (40, 30));
        assert_eq!(pages.decoded(), Some("page_one"));

        let second = pages.page_for(&job, &blob, &job.crops[1]).unwrap();
        assert_eq!(second.dimensions(), (64, 48));
        assert_eq!(pages.decoded(), Some("page_two"), "the first page is gone");
    }

    #[test]
    fn bundle_pages_decode_without_the_cache() {
        let (job, blob) = bundle(&[
            ("page_one", jpeg(40, 30, 10), [0, 0, 20, 10]),
            ("page_two", jpeg(64, 48, 200), [0, 0, 64, 48]),
        ]);
        let pages = QwenPages::open(&job, &blob).unwrap();
        assert_eq!(bundle_doc(&job, &job.crops[1]).unwrap(), Some("page_two"));
        let page = decode_bundle_page(&job, &blob, "page_two").unwrap();
        assert_eq!(page.dimensions(), (64, 48));
        assert_eq!(pages.decoded(), None, "the shared pages are not touched");
        let err = decode_bundle_page(&job, &blob, "page_three").unwrap_err();
        assert!(
            format!("{err:#}").contains("page_three not found"),
            "{err:#}"
        );
        assert!(pages.single_page().is_err(), "a bundle has no single page");
    }

    #[test]
    fn bundle_crop_outside_its_page_fails_before_decoding() {
        let (job, blob) = bundle(&[
            ("page_one", jpeg(40, 30, 10), [0, 0, 20, 10]),
            ("page_two", jpeg(64, 48, 200), [0, 0, 65, 48]),
        ]);
        let err = QwenPages::open(&job, &blob).err().unwrap();
        assert!(format!("{err:#}").contains("page_two:c01"), "{err:#}");
    }

    #[test]
    fn single_page_decodes_up_front() {
        let page = jpeg(40, 30, 10);
        let (mut job, _) = bundle(&[("page_one", page.clone(), [0, 0, 20, 10])]);
        job.pages.clear();
        job.crops = vec![crop("c01", [0, 0, 20, 10])];
        job.input = Input::of(&page, "page.jpg");
        let mut pages = QwenPages::open(&job, &page).unwrap();
        assert_eq!(pages.decoded(), Some("page_one"));
        let p = pages.page_for(&job, &page, &job.crops[0]).unwrap();
        assert_eq!(p.dimensions(), (40, 30));
        assert_eq!(bundle_doc(&job, &job.crops[0]).unwrap(), None);
        assert_eq!(pages.single_page().unwrap().dimensions(), (40, 30));

        job.crops = vec![crop("c01", [0, 0, 41, 10])];
        assert!(QwenPages::open(&job, &page).is_err());
    }

    /// `job` with its crops cut ahead from `blob` as PNG, and the snippets end to end.
    fn precut(job: &Job, blob: &[u8]) -> (Job, Vec<u8>) {
        use usnm_ocr_contract::qwen::{Precut, Snippet, VERSION_PRECUT};
        let mut pages = QwenPages::open(job, blob).unwrap();
        let mut out = Vec::new();
        let mut snippets = Vec::new();
        for c in &job.crops {
            let [x0, y0, x1, y1] = c.rect;
            let page = pages.page_for(job, blob, c).unwrap();
            let mut png = std::io::Cursor::new(Vec::new());
            page.crop_imm(x0, y0, x1 - x0, y1 - y0)
                .write_to(&mut png, image::ImageFormat::Png)
                .unwrap();
            let png = png.into_inner();
            snippets.push(Snippet {
                bytes: png.len() as u64,
                offset: out.len() as u64,
                sha256: usnm_ocr_contract::boinc::sha256(&png),
            });
            out.extend_from_slice(&png);
        }
        let mut cut = job.clone();
        cut.v = VERSION_PRECUT;
        cut.precut = Some(Precut {
            input: Input::of(&out, "precut:png"),
            snippets,
        });
        (cut, out)
    }

    #[test]
    fn precut_snippets_are_the_crops_of_the_pages() {
        let (job, blob) = bundle(&[
            ("page_one", jpeg(40, 30, 10), [4, 2, 24, 12]),
            ("page_two", jpeg(64, 48, 200), [0, 0, 64, 48]),
        ]);
        let (cut, snippets) = precut(&job, &blob);
        let mut from_pages = QwenPages::open(&job, &blob).unwrap();
        let mut from_snippets = QwenPages::open(&cut, &snippets).unwrap();
        assert_eq!(from_snippets.decoded(), None);
        for c in &job.crops {
            let [x0, y0, x1, y1] = c.rect;
            let (page, at) = from_pages.cut_for(&job, &blob, c).unwrap();
            assert_eq!(at.rect, c.rect, "a page is cut at the crop's box");
            let want = page.crop_imm(x0, y0, x1 - x0, y1 - y0);
            let (image, at) = from_snippets.cut_for(&cut, &snippets, c).unwrap();
            assert_eq!(at.rect, [0, 0, x1 - x0, y1 - y0]);
            assert_eq!(at.id, c.id);
            assert_eq!(image.as_bytes(), want.as_bytes());
            assert_eq!(image.color(), want.color());
        }
        assert!(
            from_snippets
                .page_for(&cut, &snippets, &cut.crops[0])
                .is_err(),
            "a pre-cut unit has no page to give"
        );
    }

    #[test]
    fn precut_snippets_are_checked_before_any_is_read() {
        let (job, blob) = bundle(&[
            ("page_one", jpeg(40, 30, 10), [4, 2, 24, 12]),
            ("page_two", jpeg(64, 48, 200), [0, 0, 64, 48]),
        ]);
        let (cut, snippets) = precut(&job, &blob);

        let mut changed = snippets.clone();
        *changed.last_mut().unwrap() ^= 1;
        let err = QwenPages::open(&cut, &changed).err().unwrap();
        assert!(format!("{err:#}").contains("page_two:c01"), "{err:#}");

        assert!(QwenPages::open(&cut, &snippets[..snippets.len() - 1]).is_err());

        // A snippet that is not the size of its crop's box.
        let mut other = cut.clone();
        other.crops[0].rect = [4, 2, 25, 12];
        let err = QwenPages::open(&other, &snippets).err().unwrap();
        assert!(format!("{err:#}").contains("20x10"), "{err:#}");
    }
}
