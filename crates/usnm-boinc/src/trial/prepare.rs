//! What is done to a page's picture before Tesseract reads it, and what is measured of the
//! picture. Everything here works on 8-bit grey, on one thread, and keeps the size of the page.
//!
//! The arithmetic follows OpenCV's step by step, down to its rounding, because the forms were
//! chosen in a study that made them with OpenCV. In the notes on memory, a page is one byte for
//! each of its pixels.
use usnm_ocr_contract::trial_bundle::Preparation;

/// Wolf's window is twice this and one wide, in both directions.
const WOLF_HALF: usize = 25;
/// The same of the window in which a pixel must be dark to count as ink.
const INK_HALF: usize = 50;
/// The height of capitals that is assumed where none can be measured.
const DEFAULT_CAPITAL: f64 = 15.0;
/// Fewer letter-like parts than this say nothing of the height of capitals.
const MIN_PARTS: usize = 15;
const MAX_LETTER: usize = 200;

/// A grey picture: `width` times `height` bytes, row by row. Neither may be 0.
#[derive(Debug, Clone, Copy)]
pub struct Grey<'a> {
    pub width: usize,
    pub height: usize,
    pub pixels: &'a [u8],
}
impl Grey<'_> {
    fn row(&self, y: usize) -> &[u8] {
        &self.pixels[y * self.width..][..self.width]
    }
}

/// The prepared form of `page`. None when there is nothing to prepare. It needs one page of
/// memory beside `page`, two for `Clahewolf`.
pub fn prepare(page: Grey, preparation: Preparation) -> Option<Vec<u8>> {
    match preparation {
        Preparation::None => None,
        Preparation::Flat80 => Some(flat80(page)),
        Preparation::Wolf => Some(wolf(page)),
        Preparation::Clahewolf => {
            let pixels = clahe(page);
            Some(wolf(Grey {
                pixels: &pixels,
                ..page
            }))
        }
        Preparation::Bilateral => Some(bilateral(page)),
    }
}

/// The index that stands for `at` in a line of `length`, mirrored at its ends without repeating
/// the end itself.
fn mirrored(at: isize, length: usize) -> usize {
    let last = length as isize - 1;
    if last == 0 {
        return 0;
    }
    let mut at = at;
    while !(0..=last).contains(&at) {
        at = if at < 0 { -at } else { 2 * last - at };
    }
    at as usize
}

/// Gives `each` the rows one by one with, for every pixel, the sum of the window of
/// `2 * half + 1` around it and the sum of the squares. Outside the page the nearest pixel counts.
fn window_sums(page: Grey, half: usize, mut each: impl FnMut(&[u8], &[u32], &[u32])) {
    let (w, h) = (page.width, page.height);
    let (mut columns, mut columns2) = (vec![0u32; w], vec![0u32; w]);
    let (mut sums, mut sums2) = (vec![0u32; w], vec![0u32; w]);
    for d in 0..=2 * half {
        let row = page.row(d.saturating_sub(half).min(h - 1));
        for ((c, c2), &v) in columns.iter_mut().zip(&mut columns2).zip(row) {
            *c += u32::from(v);
            *c2 += u32::from(v) * u32::from(v);
        }
    }
    let along = |columns: &[u32], sums: &mut [u32]| {
        let mut sum: u32 = (0..=2 * half)
            .map(|d| columns[d.saturating_sub(half).min(w - 1)])
            .sum();
        for (x, s) in sums.iter_mut().enumerate() {
            *s = sum;
            sum = sum + columns[(x + half + 1).min(w - 1)] - columns[x.saturating_sub(half)];
        }
    };
    for y in 0..h {
        along(&columns, &mut sums);
        along(&columns2, &mut sums2);
        each(page.row(y), &sums, &sums2);
        let (new, old) = (
            page.row((y + half + 1).min(h - 1)),
            page.row(y.saturating_sub(half)),
        );
        let counts = columns.iter_mut().zip(&mut columns2);
        for ((c, c2), (&new, &old)) in counts.zip(new.iter().zip(old)) {
            let (new, old) = (u32::from(new), u32::from(old));
            *c = *c + new - old;
            *c2 = *c2 + new * new - old * old;
        }
    }
}

/// Wolf's threshold with k = 0.5: gives `each` the rows, 0 for ink and 255 for paper.
fn wolf_rows(page: Grey, mut each: impl FnMut(&[u8])) {
    let part = 1.0 / ((2 * WOLF_HALF + 1) * (2 * WOLF_HALF + 1)) as f64;
    let mean_and_variance = |sum: u32, sum2: u32| {
        let mean = f64::from(sum) * part;
        (mean, (f64::from(sum2) * part - mean * mean).max(0.0))
    };
    let mut most = 0.0f64;
    window_sums(page, WOLF_HALF, |_, sums, sums2| {
        for (&s, &s2) in sums.iter().zip(sums2) {
            most = most.max(mean_and_variance(s, s2).1);
        }
    });
    let most = most.sqrt().max(1e-9);
    let darkest = f64::from(page.pixels.iter().copied().min().unwrap_or(0));
    let mut out = vec![0; page.width];
    window_sums(page, WOLF_HALF, |row, sums, sums2| {
        let sums = sums.iter().zip(sums2);
        for ((o, &v), (&s, &s2)) in out.iter_mut().zip(row).zip(sums) {
            let (mean, variance) = mean_and_variance(s, s2);
            let threshold = mean + 0.5 * (variance.sqrt() / most - 1.0) * (mean - darkest);
            *o = if f64::from(v) > threshold.round_ties_even() {
                255
            } else {
                0
            };
        }
        each(&out);
    });
}

fn wolf(page: Grey) -> Vec<u8> {
    let mut out = Vec::with_capacity(page.pixels.len());
    wolf_rows(page, |row| out.extend_from_slice(row));
    out
}

/// Evens out the contrast in tiles of about 128 pixels, with a clip limit of 2 (CLAHE).
fn clahe(page: Grey) -> Vec<u8> {
    let (w, h) = (page.width, page.height);
    let (across, down) = ((w / 128).max(1), (h / 128).max(1));
    // OpenCV makes the page larger in both directions when one of them doesn't divide evenly.
    let (pad_w, pad_h) = if w % across == 0 && h % down == 0 {
        (0, 0)
    } else {
        (across - w % across, down - h % down)
    };
    let (tile_w, tile_h) = ((w + pad_w) / across, (h + pad_h) / down);
    let area = tile_w * tile_h;
    let limit = ((2.0 * area as f64 / 256.0) as u32).max(1);
    let scale = 255.0 / area as f32;

    let mut tables = vec![[0u8; 256]; across * down];
    for (t, table) in tables.iter_mut().enumerate() {
        let (left, top) = (t % across * tile_w, t / across * tile_h);
        let mut counts = [0u32; 256];
        for y in top..top + tile_h {
            let row = page.row(mirrored(y as isize, h));
            for &v in &row[left.min(w)..(left + tile_w).min(w)] {
                counts[usize::from(v)] += 1;
            }
            for x in left.max(w)..(left + tile_w).max(w) {
                counts[usize::from(row[mirrored(x as isize, w)])] += 1;
            }
        }
        let mut over = 0;
        for c in &mut counts {
            over += c.saturating_sub(limit);
            *c = (*c).min(limit);
        }
        for c in &mut counts {
            *c += over / 256;
        }
        let rest = over as usize % 256;
        if let Some(step) = 256usize.checked_div(rest) {
            for c in counts.iter_mut().step_by(step.max(1)).take(rest) {
                *c += 1;
            }
        }
        let mut sum = 0;
        for (to, c) in table.iter_mut().zip(counts) {
            sum += c;
            *to = (sum as f32 * scale).round_ties_even() as u8;
        }
    }

    // The two nearest tiles of each place and the weight of the second.
    let between = |length: usize, tile: usize, tiles: usize| -> Vec<(usize, usize, f32)> {
        let part = 1.0 / tile as f32;
        (0..length)
            .map(|at| {
                let place = at as f32 * part - 0.5;
                let first = place.floor();
                let second = (first as isize + 1) as usize;
                (
                    first.max(0.0) as usize,
                    second.min(tiles - 1),
                    place - first,
                )
            })
            .collect()
    };
    let columns = between(w, tile_w, across);
    let mut out = Vec::with_capacity(page.pixels.len());
    for (y, (upper, lower, b)) in between(h, tile_h, down).into_iter().enumerate() {
        let (upper, lower) = (&tables[upper * across..], &tables[lower * across..]);
        out.extend(page.row(y).iter().zip(&columns).map(|(&v, &(x1, x2, a))| {
            let v = usize::from(v);
            let along = |t: &[[u8; 256]]| f32::from(t[x1][v]) * (1.0 - a) + f32::from(t[x2][v]) * a;
            (along(upper) * (1.0 - b) + along(lower) * b).round_ties_even() as u8
        }));
    }
    out
}

/// Smooths a pixel with the 12 nearest around it, each weighed by its distance (sigma 3) and by
/// its difference in grey (sigma 35).
fn bilateral(page: Grey) -> Vec<u8> {
    const NEAR: [(isize, isize); 13] = [
        (0, 0),
        (-1, 0),
        (0, -1),
        (0, 1),
        (1, 0),
        (-1, -1),
        (-1, 1),
        (1, -1),
        (1, 1),
        (-2, 0),
        (0, -2),
        (0, 2),
        (2, 0),
    ];
    let (w, h) = (page.width, page.height);
    // By the square of the distance, then by the difference.
    let weights: Vec<[f32; 256]> = (0..5)
        .map(|square| {
            let distance = (f64::from(square) * (-0.5 / 9.0)).exp() as f32;
            std::array::from_fn(|d| {
                let grey = ((d * d) as f64 * (-0.5 / (35.0 * 35.0))).exp() as f32;
                distance * grey
            })
        })
        .collect();
    // Five rows, each with two more pixels at either end.
    let wide = |y: isize| -> Vec<u8> {
        let row = page.row(mirrored(y, h));
        (-2..w as isize + 2).map(|x| row[mirrored(x, w)]).collect()
    };
    let mut rows: std::collections::VecDeque<Vec<u8>> = (-2..=2).map(wide).collect();
    let (mut sums, mut totals) = (vec![0f32; w], vec![0f32; w]);
    let mut out = Vec::with_capacity(page.pixels.len());
    for y in 0..h {
        sums.fill(0.0);
        totals.fill(0.0);
        for (dy, dx) in NEAR {
            let weights = &weights[(dy * dy + dx * dx) as usize];
            let others = &rows[(2 + dy) as usize][(2 + dx) as usize..];
            let to = sums.iter_mut().zip(&mut totals);
            for ((sum, total), (&v, &other)) in to.zip(page.row(y).iter().zip(others)) {
                let weight = weights[usize::from(v.abs_diff(other))];
                *sum += weight * f32::from(other);
                *total += weight;
            }
        }
        // The study's OpenCV cuts the fraction off, but rounds in the two outermost columns.
        let inner = y >= 2 && y + 2 < h;
        out.extend(sums.iter().zip(&totals).enumerate().map(|(x, (s, t))| {
            let v = s / t;
            if inner && (x < 2 || x + 2 >= w) {
                v.round_ties_even() as u8
            } else {
                v as u8
            }
        }));
        rows.pop_front();
        rows.push_back(wide(y as isize + 3));
    }
    out
}

/// Divides the page by its paper, so that the paper is white everywhere. Four fifths of the
/// paper's grey are white too.
fn flat80(page: Grey) -> Vec<u8> {
    let mut out = background(page, capital(page).height);
    for (o, &v) in out.iter_mut().zip(page.pixels) {
        let part = f32::from(v) / f32::from(*o);
        // Converting cuts off at 255.
        *o = (part * 255.0 / 0.8 + 0.5) as u8;
    }
    out
}

/// The paper without its letters: a closing by a disc of three capitals' height, smoothed. Never 0.
fn background(page: Grey, capital: Option<f64>) -> Vec<u8> {
    let size = (3.0 * capital.unwrap_or(DEFAULT_CAPITAL)).round_ties_even() as usize | 1;
    let size = size.clamp(61, 201);
    let mut out = page.pixels.to_vec();
    let invert = |pixels: &mut [u8]| pixels.iter_mut().for_each(|v| *v = !*v);
    spread(&mut out, page.width, size);
    invert(&mut out);
    spread(&mut out, page.width, size);
    invert(&mut out);
    smooth(&mut out, page.width, size as f64 / 2.0);
    out.iter_mut().for_each(|v| *v = (*v).max(1));
    out
}

/// Gives each pixel the lightest value in the disc of `size` pixels around it. The work for a
/// pixel grows with `size`, not with the disc's area, and beside the page it needs `size` rows.
fn spread(pixels: &mut [u8], w: usize, size: usize) {
    let (r, h) = (size / 2, pixels.len() / w);
    // The rows of the disc, by how far they reach to either side.
    let mut reaching = vec![vec![]; r + 1];
    for dy in 0..=r {
        let part = ((r * r - dy * dy) as f64 * (1.0 / (r * r) as f64)).sqrt();
        reaching[(r as f64 * part).round_ties_even() as usize].push(dy);
    }
    let lighten = |to: &mut [u8], from: &[u8]| {
        for (t, &f) in to.iter_mut().zip(from) {
            *t = (*t).max(f);
        }
    };
    let mut row = vec![0u8; w + 2 * r];
    let mut widest = vec![0u8; w];
    // The rows that the disc around the current one reaches, as far as they are known.
    let mut open = vec![0u8; w * size];
    for y in 0..h + r {
        if y < h {
            row[r..r + w].copy_from_slice(&pixels[y * w..][..w]);
            widest.fill(0);
            for (reach, rows) in reaching.iter().enumerate() {
                lighten(&mut widest, &row[r - reach..]);
                lighten(&mut widest, &row[r + reach..]);
                for &dy in rows {
                    let above = y.checked_sub(dy);
                    let below = Some(y + dy).filter(|&to| dy > 0 && to < h);
                    for to in above.into_iter().chain(below) {
                        lighten(&mut open[to % size * w..][..w], &widest);
                    }
                }
            }
        }
        if let Some(done) = y.checked_sub(r) {
            let from = &mut open[done % size * w..][..w];
            pixels[done * w..][..w].copy_from_slice(from);
            from.fill(0);
        }
    }
}

/// Half of OpenCV's Gaussian kernel for 8-bit pictures, in 256ths: the middle, then outwards. The
/// whole kernel's sum is 256.
fn kernel(sigma: f64) -> Vec<u32> {
    let size = (sigma * 6.0 + 1.0).round_ties_even() as usize | 1;
    let r = size / 2;
    let exact: Vec<f64> = (0..size)
        .map(|i| {
            let x = 2.0 * i as f64 - (size - 1) as f64;
            (x * x * (-0.125 / (sigma * sigma))).exp()
        })
        .collect();
    let sum: f64 = exact.iter().sum();
    let mut half = vec![0; r + 1];
    let mut error = 0.0;
    for i in 0..r {
        let wanted = exact[i] / sum * 256.0 + error;
        let given = wanted.round_ties_even();
        error = wanted - given;
        half[r - i] = given as u32;
    }
    half[0] = 256 - 2 * half[1..].iter().sum::<u32>();
    half
}

/// A Gaussian blur, in place. Beside the page it needs as many rows of 16 bits as the kernel is long.
fn smooth(pixels: &mut [u8], w: usize, sigma: f64) {
    let h = pixels.len() / w;
    let half = kernel(sigma);
    let (middle, r) = (half[0], half.len() - 1);
    // Most weights are equal, so their pixels are added up first.
    let heaviest = half[1..].iter().copied().max().unwrap_or(0);
    let by_weight: Vec<(u32, Vec<usize>)> = (1..=heaviest)
        .map(|weight| (weight, (1..=r).filter(|&d| half[d] == weight).collect()))
        .collect();

    let kept = h.min(2 * r + 1);
    let mut rows = vec![0u16; kept * w];
    let mut wide = vec![0u8; w + 2 * r];
    let (mut sums, mut total) = (vec![0u32; w], vec![0u32; w]);
    let mut sums16 = vec![0u16; w];
    let mut next = 0;
    for y in 0..h {
        while next < h && next <= y + r {
            let from = &pixels[next * w..][..w];
            wide[r..r + w].copy_from_slice(from);
            for d in 1..=r {
                wide[r - d] = from[mirrored(-(d as isize), w)];
                wide[r + w - 1 + d] = from[mirrored((w - 1 + d) as isize, w)];
            }
            // No sum is over 255 times 256, so 16 bits hold it.
            let to = &mut rows[next % kept * w..][..w];
            for (t, &v) in to.iter_mut().zip(from) {
                *t = middle as u16 * u16::from(v);
            }
            for (weight, distances) in &by_weight {
                sums16.fill(0);
                for &d in distances {
                    let pairs = wide[r - d..].iter().zip(&wide[r + d..]);
                    for (s, (&a, &b)) in sums16.iter_mut().zip(pairs) {
                        *s += u16::from(a) + u16::from(b);
                    }
                }
                for (t, &s) in to.iter_mut().zip(&sums16) {
                    *t += *weight as u16 * s;
                }
            }
            next += 1;
        }
        let row = |at: isize| &rows[mirrored(at, h) % kept * w..][..w];
        for (t, &v) in total.iter_mut().zip(row(y as isize)) {
            *t = middle * u32::from(v);
        }
        for (weight, distances) in &by_weight {
            sums.fill(0);
            for &d in distances {
                let pairs = row(y as isize - d as isize)
                    .iter()
                    .zip(row((y + d) as isize));
                for (s, (&a, &b)) in sums.iter_mut().zip(pairs) {
                    *s += u32::from(a) + u32::from(b);
                }
            }
            for (t, &s) in total.iter_mut().zip(&sums) {
                *t += weight * s;
            }
        }
        for (to, &t) in pixels[y * w..][..w].iter_mut().zip(&total) {
            *to = ((t + (1 << 15)) >> 16) as u8;
        }
    }
}

/// How tall the capitals of a page are, in pixels.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Capital {
    /// None when the page has too few letters to tell.
    pub height: Option<f64>,
    /// The parts of the page that look like a letter.
    pub parts: usize,
}

/// A connected part of the ink, as far as it was seen.
#[derive(Debug, Clone, Copy)]
struct Part {
    left: usize,
    right: usize,
    top: usize,
    bottom: usize,
    area: usize,
}
impl Part {
    fn join(self, other: Self) -> Self {
        Self {
            left: self.left.min(other.left),
            right: self.right.max(other.right),
            top: self.top.min(other.top),
            bottom: self.bottom.max(other.bottom),
            area: self.area + other.area,
        }
    }

    /// Its height when it can be a letter.
    fn letter(&self) -> Option<usize> {
        let (w, h) = (self.right - self.left + 1, self.bottom - self.top + 1);
        let (box_area, area) = ((w * h) as f64, self.area as f64);
        let fits = (8..=MAX_LETTER).contains(&h)
            && w >= 3
            && w <= 2 * h
            && w * 5 >= h
            && area >= 0.15 * box_area
            && area <= 0.95 * box_area;
        fits.then_some(h)
    }
}

fn root(parents: &mut [usize], mut at: usize) -> usize {
    while parents[at] != at {
        parents[at] = parents[parents[at]];
        at = parents[at];
    }
    at
}

/// Joins the runs of ink of each row to those of the row before, also at their corners, and
/// keeps only the parts that reach the current row.
#[derive(Default)]
struct Parts {
    row: usize,
    /// The runs of the last row: where each starts and ends, and its part.
    runs: Vec<(usize, usize, usize)>,
    open: Vec<Part>,
    /// How many finished parts that can be letters have each height.
    heights: Vec<usize>,
}
impl Parts {
    fn finish(&mut self, part: Part) {
        if let Some(height) = part.letter() {
            self.heights[height] += 1;
        }
    }

    /// The next row, in which 0 is ink.
    fn add(&mut self, row: &[u8]) {
        let y = self.row;
        self.row += 1;
        let mut parts = std::mem::take(&mut self.open);
        let before = std::mem::take(&mut self.runs);
        let known = parts.len();
        let mut parents: Vec<usize> = (0..known).collect();
        let (mut x, mut first) = (0, 0);
        while let Some(start) = row[x..].iter().position(|&v| v == 0).map(|n| x + n) {
            let length = row[start..].iter().position(|&v| v != 0);
            let end = start + length.unwrap_or(row.len() - start);
            x = end;
            let new = parts.len();
            parents.push(new);
            parts.push(Part {
                left: start,
                right: end - 1,
                top: y,
                bottom: y,
                area: end - start,
            });
            self.runs.push((start, end, new));
            while first < before.len() && before[first].1 < start {
                first += 1;
            }
            for &(from, _, part) in &before[first..] {
                if from > end {
                    break;
                }
                let (a, b) = (root(&mut parents, part), root(&mut parents, new));
                if a != b {
                    parents[b] = a;
                    parts[a] = parts[a].join(parts[b]);
                }
            }
        }
        // Those that this row reaches go on, under new numbers.
        let mut numbers = vec![None; parts.len()];
        for run in &mut self.runs {
            let part = root(&mut parents, run.2);
            run.2 = *numbers[part].get_or_insert_with(|| {
                self.open.push(parts[part]);
                self.open.len() - 1
            });
        }
        for part in 0..known {
            if parents[part] == part && numbers[part].is_none() {
                self.finish(parts[part]);
            }
        }
    }
}

/// The height of capitals: the most frequent height of a letter-like part is that of small
/// letters when enough parts are taller, and then the capitals are those.
pub fn capital(page: Grey) -> Capital {
    let mut parts = Parts {
        heights: vec![0; MAX_LETTER + 1],
        ..Parts::default()
    };
    wolf_rows(page, |row| parts.add(row));
    for part in std::mem::take(&mut parts.open) {
        parts.finish(part);
    }
    let heights = parts.heights;
    let count = heights.iter().sum();
    if count < MIN_PARTS {
        return Capital {
            height: None,
            parts: count,
        };
    }
    // Tall parts count for more, and a height also for its neighbours'.
    let weight = |height: usize| (height as f64).sqrt();
    let mut weights = [0.0; 260];
    for (height, &n) in heights.iter().enumerate() {
        weights[height] = (0..n).fold(0.0, |sum, _| sum + weight(height));
    }
    let (mut most, mut common) = (0.0, 0);
    for at in 0..weights.len() {
        let near: f64 = [1.0, 2.0, 3.0, 2.0, 1.0]
            .iter()
            .enumerate()
            .filter_map(|(i, by)| Some(by * weights.get((at + i).checked_sub(2)?)?))
            .sum();
        if near > most {
            (most, common) = (near, at);
        }
    }
    let common = common as f64;
    let taller = |height: usize| {
        let height = height as f64;
        height >= 1.25 * common && height <= 1.8 * common
    };
    let of_taller: f64 = (0..heights.len())
        .filter(|&h| taller(h))
        .map(|h| weights[h])
        .sum();
    let height = if of_taller / weights.iter().sum::<f64>() >= 0.10 {
        median((0..heights.len()).map(|h| if taller(h) { heights[h] } else { 0 }))
    } else {
        common
    };
    Capital {
        height: Some(height),
        parts: count,
    }
}

/// The median of values from 0 up, by how often each is there. 0 when none is.
fn median(counts: impl Iterator<Item = usize> + Clone) -> f64 {
    let total: usize = counts.clone().sum();
    let nth = |n: usize| {
        let mut seen = 0;
        counts.clone().position(|c| {
            seen += c;
            seen > n
        })
    };
    let middle = [nth(total.saturating_sub(1) / 2), nth(total / 2)];
    middle.iter().flatten().sum::<usize>() as f64 / 2.0
}

/// What the page's picture is like (docs/boinc/apps/trial-models.md).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Measures {
    pub capital: Capital,
    pub paper: f64,
    pub unevenness: f64,
    pub ink_share: f64,
    pub contrast: f64,
    pub stroke: f64,
}

/// Measures `page`. It needs one page of memory beside it.
pub fn measure(page: Grey) -> Measures {
    let capital = capital(page);
    let paper = background(page, capital.height);
    let mut greys = [0usize; 256];
    for &v in &paper {
        greys[usize::from(v)] += 1;
    }
    drop(paper);
    let pixels = page.pixels.len() as f64;
    let sum = |of: fn(f64) -> f64| -> f64 {
        let each = greys.iter().enumerate();
        each.map(|(v, &n)| of(v as f64) * n as f64).sum()
    };
    let mean = sum(|v| v) / pixels;
    let unevenness = (sum(|v| v * v) / pixels - mean * mean).max(0.0).sqrt();

    // Ink is darker than four fifths of the mean around it.
    let part = 1.0 / ((2 * INK_HALF + 1) * (2 * INK_HALF + 1)) as f64;
    let (mut inks, mut dark, mut light, mut edge) = (0usize, 0u64, 0u64, 0usize);
    let w = page.width;
    // Of each pixel in the last two rows: whether it or a neighbour in its row is ink, and
    // whether all of them are.
    let mut last = [vec![(false, true); w], vec![(false, true); w]];
    let mut ink = vec![false; w];
    let mut count_edges = |rows: [&[(bool, bool)]; 3]| {
        for ((a, b), c) in rows[0].iter().zip(rows[1]).zip(rows[2]) {
            edge += usize::from((a.0 || b.0 || c.0) && !(a.1 && b.1 && c.1));
        }
    };
    let mut y = 0;
    window_sums(page, INK_HALF, |row, sums, _| {
        for ((i, &v), &s) in ink.iter_mut().zip(row).zip(sums) {
            *i = f32::from(v) < 0.8 * (f64::from(s) * part) as f32;
            if *i {
                inks += 1;
                dark += u64::from(v);
            } else {
                light += u64::from(v);
            }
        }
        let near: Vec<(bool, bool)> = (0..w)
            .map(|x| {
                let near = &ink[x.saturating_sub(1)..(x + 2).min(w)];
                (near.contains(&true), !near.contains(&false))
            })
            .collect();
        if y > 0 {
            count_edges([&last[0], &last[1], &near]);
        }
        y += 1;
        last.swap(0, 1);
        last[1] = near;
    });
    count_edges([&last[0], &last[1], &vec![(false, true); w]]);

    let mean_of = |sum: u64, n: usize| if n > 0 { sum as f64 / n as f64 } else { 0.0 };
    Measures {
        capital,
        paper: median(greys.iter().copied()),
        unevenness,
        ink_share: inks as f64 / pixels,
        contrast: mean_of(light, page.pixels.len() - inks) - mean_of(dark, inks),
        stroke: 2.0 * inks as f64 / edge.max(1) as f64,
    }
}

#[cfg(test)]
mod tests;
