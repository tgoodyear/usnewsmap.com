use super::*;
use usnm_ocr_contract::trial_bundle::Prepared;

const FORMS: [Preparation; 4] = [
    Preparation::Flat80,
    Preparation::Wolf,
    Preparation::Clahewolf,
    Preparation::Bilateral,
];

/// Rows of letters of two heights, a third darker than paper that gets lighter to the right, and
/// noise. The sums in these tests are of what OpenCV 5.1 made of the same picture.
fn letters(width: usize, height: usize) -> Vec<u8> {
    let mut seed = 4u32;
    let mut pixels = vec![];
    for y in 0..height {
        for x in 0..width {
            seed = seed.wrapping_mul(1_103_515_245).wrapping_add(12_345);
            let noise = (seed >> 16) % 24;
            let (column, row) = (x % 22, (y % 36).wrapping_sub(5));
            let tall = [20, 14, 20][x / 22 % 3];
            let ink = (4..16).contains(&column) && row < tall && (column < 8 || row < 4);
            let paper = (60 + x * 150 / width) as u32;
            let grey = if ink { paper - paper / 3 } else { paper };
            pixels.push((grey + noise) as u8);
        }
    }
    pixels
}

fn sum(width: usize, height: usize, pixels: &[u8]) -> String {
    assert_eq!(pixels.len(), width * height);
    Prepared::sum(width as u32, height as u32, pixels)
}

fn made_as_opencv(width: usize, height: usize, page: &str, forms: [&str; 4]) {
    let pixels = letters(width, height);
    assert_eq!(sum(width, height, &pixels), page);
    let grey = Grey {
        width,
        height,
        pixels: &pixels,
    };
    for (form, expected) in FORMS.into_iter().zip(forms) {
        let made = prepare(grey, form).unwrap();
        assert_eq!(sum(width, height, &made), expected, "{form:?}");
    }
    assert!(prepare(grey, Preparation::None).is_none());
}

#[test]
fn a_form_is_what_opencv_makes() {
    made_as_opencv(
        300,
        260,
        "250e114a3225fdfcb2c6a8bb3e9a7b813836030e90c41c6af83192fe841f43cd",
        [
            "2e1a8846700d4b98f0e5ec76dd5607ea8d3a1e1fa6df2311050b554cc41c2535",
            "45fcdbcc3ab146683c23adcd4fb4b6506d1c18f5e5044d24e62739f8a3ce39c1",
            "eff83a92d8f1aec0e7d96bdf66b642681843aef7eea7c75ef3b99565909d2027",
            "33a1e6d9ca9f6dd9821e78b4fb7a62cedc8b66e912c5c889c7937de04d740761",
        ],
    );
}

#[test]
fn a_page_smaller_than_the_windows_is_made_alike() {
    made_as_opencv(
        40,
        30,
        "3de26c70ad68cc9e2371c5a284e176718464c993c31fdf82674d1c96a011ec4f",
        [
            "68a4cbf4238eb3656709b0f02db088862643d3a84d41b9cda7f7a41c28d58b3e",
            "d8a2af5817f62f5e48f6057d62f20ecf2d9c5f57ec9dc2211f7f010396c101ee",
            "1c7b389cee5765032dcf2c0b22fbf169aabfbd83b0b139e0f8c11df17d69a28c",
            "45c5d1ea6571df253dfa3b22a8c99d2a85fe9dbd2f3fc9c2e51da4b87c5aa156",
        ],
    );
}

fn measured(width: usize, height: usize, pixels: &[u8]) -> (Option<f64>, usize, [f64; 5]) {
    let m = measure(Grey {
        width,
        height,
        pixels,
    });
    let rest = [m.paper, m.unevenness, m.ink_share, m.contrast, m.stroke];
    (m.capital.height, m.capital.parts, rest)
}

fn near(found: [f64; 5], expected: [f64; 5]) {
    for (f, e) in found.into_iter().zip(expected) {
        assert!((f - e).abs() < 1e-9, "{found:?}");
    }
}

/// The figures are those of the study's own code.
#[test]
fn a_page_of_letters_is_measured() {
    let (capital, letters_found, rest) = measured(300, 260, &letters(300, 260));
    assert_eq!((capital, letters_found), (Some(20.0), 98));
    near(
        rest,
        [
            156.5,
            40.01937837294375,
            0.11955128205128206,
            42.695557795928494,
            1.2618403247631935,
        ],
    );
    let (capital, letters_found, rest) = measured(40, 30, &letters(40, 30));
    assert_eq!((capital, letters_found), (None, 2));
    near(
        rest,
        [
            195.0,
            0.4943429983321297,
            0.2775,
            76.65390650165737,
            2.0943396226415096,
        ],
    );
}

#[test]
fn a_page_of_one_grey_has_no_letters() {
    for (width, height) in [(1, 1), (1, 90), (90, 1), (90, 70)] {
        // What the paper's grey is at least: the ground is divided by it.
        for (grey, flat, paper) in [(0, 0, 1.0), (200, 255, 200.0), (255, 255, 255.0)] {
            let pixels = vec![grey; width * height];
            let page = Grey {
                width,
                height,
                pixels: &pixels,
            };
            let made = |form| prepare(page, form).unwrap();
            assert_eq!(made(Preparation::Flat80), vec![flat; pixels.len()]);
            // Nothing is lighter than a threshold that is the page's own grey.
            assert_eq!(made(Preparation::Wolf), vec![0; pixels.len()]);
            assert_eq!(made(Preparation::Clahewolf).len(), pixels.len());
            let smooth = made(Preparation::Bilateral);
            assert!(smooth.iter().all(|s| s.abs_diff(grey) <= 1));
            let (capital, letters, rest) = measured(width, height, &pixels);
            assert_eq!((capital, letters), (None, 0));
            near(rest, [paper, 0.0, 0.0, f64::from(grey), 0.0]);
        }
    }
}
