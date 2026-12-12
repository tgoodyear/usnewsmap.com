use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use anyhow::Context;
use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use usnm_core::names::{language_code, state_by_name, State, STATES};
use usnm_store::ObjectStore;

use super::{load_catalog, load_raw, RawTitle, PLACE_OVERRIDES};
use crate::audit::{self, Audit, Earlier};
use crate::catalog::{Catalog, Place, PlacePeriod, Title, Variant, PLACES, TITLES};
use crate::places::{self, CityName, Found, Geo};

/// One entry of [`PLACE_OVERRIDES`].
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlaceOverride {
    /// When it was decided (`YYYY-MM-DD`).
    pub added: String,
    pub city: String,
    /// Its earlier versions, oldest first (with `updated`).
    #[serde(default)]
    pub history: Vec<Earlier>,
    pub lat: f64,
    pub lon: f64,
    /// The place's name, when neither an alias, the gazetteer nor LoC has
    /// it right.
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default = "city_precision")]
    pub precision: String,
    /// Why the override exists: the titles it is for, and what `geocode`
    /// would do without it.
    pub reason: String,
    /// The issue or pull request where it was decided.
    #[serde(rename = "ref")]
    pub reference: u32,
    /// Where the coordinates (and name) come from.
    pub source: String,
    /// Postal code, e.g. `MD`.
    pub state: String,
    /// When it last changed (`YYYY-MM-DD`), with `history`.
    #[serde(default)]
    pub updated: Option<String>,
}

impl PlaceOverride {
    pub fn audit(&self) -> Audit<'_> {
        Audit {
            added: &self.added,
            history: &self.history,
            reason: &self.reason,
            reference: self.reference,
            source: &self.source,
            updated: self.updated.as_deref(),
        }
    }
}

fn city_precision() -> String {
    "city".into()
}

/// The place overrides in `json` (in the form of [`PLACE_OVERRIDES`]),
/// each checked: an audit trail ([`crate::audit`]), a known state,
/// coordinates in range and a known precision.
pub fn place_overrides(json: &str) -> anyhow::Result<Vec<PlaceOverride>> {
    let entries: Vec<PlaceOverride> =
        serde_json::from_str(json).context("catalog/overrides/places.json")?;
    for o in &entries {
        let at = || format!("catalog/overrides/places.json: `{}, {}`", o.city, o.state);
        anyhow::ensure!(!o.city.trim().is_empty(), "{}: no city", at());
        o.audit()
            .check(&[
                ("lat", audit::latitude),
                ("lon", audit::longitude),
                ("name", audit::optional_text),
                ("precision", audit::precision),
            ])
            .with_context(at)?;
        anyhow::ensure!(
            o.name.as_deref().is_none_or(|n| !n.trim().is_empty()),
            "{}: `name` is blank (leave it out to keep the place's name)",
            at()
        );
        anyhow::ensure!(
            STATES.iter().any(|s| s.code == o.state),
            "{}: unknown state",
            at()
        );
        anyhow::ensure!(
            (-90.0..=90.0).contains(&o.lat) && (-180.0..=180.0).contains(&o.lon),
            "{}: coordinates out of range",
            at()
        );
        anyhow::ensure!(
            ["city", "county", "state"].contains(&o.precision.as_str()),
            "{}: precision isn't city, county or state",
            at()
        );
    }
    Ok(entries)
}

/// Listed for review: a place whose LoC point (from records that list only
/// its city) is further than this from the gazetteer's, and one whose
/// point is the median of LoC points two of which are further apart than
/// this.
pub const DISAGREE_KM: f64 = 25.0;
/// "X City" and "X" in one state are one place when their points are
/// within this.
pub const CITY_SUFFIX_KM: f64 = 10.0;
/// A LoC point (from single-city records) further than this from the
/// gazetteer's town of the name (when the name isn't ambiguous there,
/// [`Found::One`]) gives way to the gazetteer's.
pub const FAR_KM: f64 = 100.0;
/// The report lists at most this many disagreements.
const MAX_LISTED: usize = 50;

#[derive(Debug, Default, Serialize)]
pub struct GeocodeReport {
    pub titles: usize,
    pub new_titles: usize,
    pub places: usize,
    pub new_places: usize,
    /// Places by how their coordinates were found (04 §4.6).
    pub from_override: usize,
    /// LoC's `latlong` on records that list only this city.
    pub from_loc: usize,
    pub from_gazetteer: usize,
    /// The gazetteer's point over LoC's single-city point, more than
    /// [`FAR_KM`] away (the name has one town in the state), and which.
    pub gazetteer_over_loc: usize,
    pub gazetteer_over_loc_places: Vec<String>,
    /// LoC's `latlong` on records that list several cities: one point for
    /// all of them, so only a last resort.
    pub from_loc_multi_city: usize,
    pub state_centroid: usize,
    /// Titles whose city an alias renamed.
    pub aliased: usize,
    /// Places some title named before this build and none names now
    /// (folded into another place). They stay in the catalog, so their ids
    /// are never reused.
    pub retired: Vec<String>,
    /// Places whose LoC point is more than [`DISAGREE_KM`] from the
    /// gazetteer's (LoC's is used), and the furthest of them.
    pub disagreements: usize,
    pub disagreement_examples: Vec<String>,
    /// Places whose point is the median of LoC points (from records that
    /// list only the city, else from records that list several) of which
    /// two are more than [`DISAGREE_KM`] apart, and the furthest of them:
    /// one of those records likely has another town's point.
    pub loc_apart: usize,
    pub loc_apart_examples: Vec<String>,
    /// Titles whose state couldn't be determined (left out).
    pub unresolved: Vec<String>,
    pub written: bool,
}

/// Rebuild the catalog from the cache and overrides, and write it if it
/// changed (places first, so titles never name a place that isn't there).
pub async fn geocode(reference: &dyn ObjectStore) -> anyhow::Result<GeocodeReport> {
    let raw = load_raw(reference).await?;
    let (titles, places) = load_catalog(reference).await?;
    let overrides = place_overrides(PLACE_OVERRIDES)?;
    let geo = Geo::compiled()?;
    let (catalog, mut report) = build(&raw, titles.clone(), places.clone(), &overrides, geo)?;
    let new_places = serde_json::to_vec_pretty(&catalog.places)?;
    let new_titles = serde_json::to_vec_pretty(&catalog.titles)?;
    // Compare against the stored files after the same sort Catalog applies.
    let (old_titles, old_places) = match Catalog::new(titles, places) {
        Ok(c) => (
            serde_json::to_vec_pretty(&c.titles)?,
            serde_json::to_vec_pretty(&c.places)?,
        ),
        Err(_) => (vec![], vec![]),
    };
    if new_places != old_places || new_titles != old_titles {
        reference
            .put(PLACES, new_places, "application/json")
            .await?;
        reference
            .put(TITLES, new_titles, "application/json")
            .await?;
        report.written = true;
    }
    Ok(report)
}

/// One title's catalog facts, derived from its record. A title with places
/// by date (`catalog/overrides/title-places.json`) has one for each, which
/// are the catalog's places for that title's pages in those dates.
struct Derived<'a> {
    raw: &'a RawTitle,
    name: String,
    place_label: Option<String>,
    /// Display name of the city, if the record has one.
    city: Option<String>,
    state: &'static State,
    /// The dates this is the title's place for, when the title has places
    /// by date.
    dated: Option<Dated>,
}

/// The dates (both days included) a title is in one of its places by date.
struct Dated {
    from: Option<NaiveDate>,
    to: Option<NaiveDate>,
    /// Whether it is the title's place (`Title::place_id`): where most of
    /// its pages were published.
    main: bool,
}

/// Where a place's coordinates came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Source {
    Override,
    Loc,
    Gazetteer,
    /// The gazetteer's town of the name (not ambiguous), over a LoC point
    /// more than [`FAR_KM`] from it.
    GazetteerOverLoc,
    LocMultiCity,
    StateCentroid,
}

impl Source {
    /// As the catalog records it (`Place::source`), named like the report's
    /// counts.
    fn as_str(self) -> &'static str {
        match self {
            Source::Override => "override",
            Source::Loc => "loc",
            Source::Gazetteer => "gazetteer",
            Source::GazetteerOverLoc => "gazetteer_over_loc",
            Source::LocMultiCity => "loc_multi_city",
            Source::StateCentroid => "state_centroid",
        }
    }
}

/// A LoC point and the LCCN of the record it is on.
type LocPoint<'a> = ((f64, f64), &'a str);

/// The two LoC points furthest apart among those a place's coordinates
/// are the median of, and how many there are.
struct Spread<'a> {
    km: f64,
    a: LocPoint<'a>,
    b: LocPoint<'a>,
    points: usize,
}

/// A place's coordinates.
struct Point<'a> {
    lat: f64,
    lon: f64,
    precision: String,
    source: Source,
    /// An override's name for the place.
    name: Option<String>,
    /// LoC's point and the gazetteer's, when both exist.
    check: Option<((f64, f64), (f64, f64))>,
    /// For a median of LoC's points, the two furthest apart.
    spread: Option<Spread<'a>>,
}

/// The two of `points` furthest apart, `None` for fewer than two.
fn spread<'a>(points: &[LocPoint<'a>]) -> Option<Spread<'a>> {
    let mut best: Option<Spread> = None;
    for (i, &a) in points.iter().enumerate() {
        for &b in &points[i + 1..] {
            let km = places::distance_km(a.0, b.0);
            if best.as_ref().is_none_or(|s| km > s.km) {
                best = Some(Spread {
                    km,
                    a,
                    b,
                    points: points.len(),
                });
            }
        }
    }
    best
}

/// The titles of one town: every spelling ("variant") that keys alike,
/// plus an "X City" next to an "X" (or the other way round).
struct Group {
    /// The variant with the most titles.
    key: String,
    code: &'static str,
    /// Its key first.
    variants: Vec<String>,
    /// Indexes into the derived titles, in LCCN order.
    members: Vec<usize>,
}

/// What resolving a place's coordinates looks at.
struct Places<'a> {
    derived: &'a [Derived<'a>],
    /// Each title's city, keyed; `None` for a title of a whole state.
    names: &'a [Option<CityName>],
    overrides: HashMap<(String, &'static str), &'a PlaceOverride>,
    geo: &'a Geo,
}

/// How the titles of one spelling variant name their town.
struct Spelling {
    /// An alias's name for it.
    alias: Option<String>,
    /// LoC's most frequent spelling among them, cleaned (the lowest
    /// LCCN's on a tie).
    loc: String,
}

impl Spelling {
    /// The spelling to look up in the gazetteer.
    fn lookup(&self) -> String {
        self.alias.clone().unwrap_or_else(|| self.loc.clone())
    }
}

impl<'a> Places<'a> {
    /// How the titles of `members` keyed `key` spell their town.
    fn spelling(&self, members: &[usize], key: &str) -> Option<Spelling> {
        // Spelling → (titles, first position); members are in LCCN order.
        let mut seen: HashMap<&str, (usize, usize)> = HashMap::new();
        let mut alias = None;
        for (pos, n) in members
            .iter()
            .filter_map(|&m| self.names[m].as_ref())
            .filter(|n| n.key == key)
            .enumerate()
        {
            seen.entry(n.clean.as_str()).or_insert((0, pos)).0 += 1;
            if alias.is_none() {
                alias = n.alias.clone();
            }
        }
        let (loc, _) = seen
            .into_iter()
            .max_by_key(|(_, (n, first))| (*n, std::cmp::Reverse(*first)))?;
        Some(Spelling {
            alias,
            loc: loc.to_owned(),
        })
    }

    /// Coordinates for the titles `members` of a place known by `keys`
    /// (04 §4.6): an override; else the median of LoC's points on records
    /// that list only this city; else the gazetteer; else the median of
    /// LoC's points on records that list several cities; else the state's
    /// centroid.
    fn resolve(&self, keys: &[String], members: &[usize], code: &'static str) -> Point<'a> {
        let point = |lat, lon, precision: &str, source| Point {
            lat,
            lon,
            precision: precision.to_owned(),
            source,
            name: None,
            check: None,
            spread: None,
        };
        if let Some(o) = keys
            .iter()
            .find_map(|k| self.overrides.get(&(k.clone(), code)))
        {
            return Point {
                name: o.name.clone(),
                ..point(o.lat, o.lon, &o.precision, Source::Override)
            };
        }
        let state = self.derived[members[0]].state;
        let centroid = point(state.lat, state.lon, "state", Source::StateCentroid);
        if self.names[members[0]].is_none() {
            return centroid;
        }
        let (mut single, mut multi): (Vec<LocPoint<'a>>, Vec<LocPoint<'a>>) = (vec![], vec![]);
        for &i in members {
            let d: &'a Derived<'a> = &self.derived[i];
            let (Some([lat, lon]), Some(own)) = (d.raw.latlong, &self.names[i]) else {
                continue;
            };
            // A record lists one latlong however many cities it lists: it
            // is this city's only if the record lists no other.
            let only_this = d
                .raw
                .cities
                .iter()
                .all(|c| self.geo.city(&title_case(c), d.state).key == own.key);
            let p = ((lat, lon), d.raw.lccn.as_str());
            if only_this {
                single.push(p);
            } else {
                multi.push(p);
            }
        }
        let gazetteer = &self.geo.gazetteer;
        // The gazetteer's town for the place's keys, spelled as its titles
        // (or an alias) spell them; an ambiguous name gives none.
        let lookup = |near: bool| {
            keys.iter()
                .map(|k| {
                    // A key that names its town is looked up by that name.
                    let s = match places::town_of(k) {
                        Some(town) => town.to_owned(),
                        None => self
                            .spelling(members, k)
                            .map(|s| s.lookup())
                            .unwrap_or_default(),
                    };
                    let k = places::plain_key(k);
                    if near {
                        gazetteer.find_near(code, k, &s)
                    } else {
                        gazetteer.find(code, k, &s)
                    }
                })
                .find(|f| *f != Found::None)
                .unwrap_or(Found::None)
        };
        let exact = lookup(false);
        let found = if exact == Found::None {
            lookup(true)
        } else {
            exact
        };
        let gaz = found.one().map(|g| (g.lat, g.lon));
        // For the review list, an ambiguous name is compared with its first town.
        let review = gaz.or_else(|| {
            keys.iter()
                .find_map(|k| gazetteer.near(code, places::plain_key(k)))
                .map(|g| (g.lat, g.lon))
        });
        let coords = |v: &[LocPoint]| v.iter().map(|p| p.0).collect::<Vec<_>>();
        if let Some((lat, lon)) = median(&coords(&single)) {
            // LoC's point far from the state's one town of the name is
            // LoC's mistake (a state's or another town's point).
            if let Found::One(g) = exact {
                let g = (g.lat, g.lon);
                if places::distance_km((lat, lon), g) > FAR_KM {
                    return Point {
                        check: Some(((lat, lon), g)),
                        ..point(g.0, g.1, "city", Source::GazetteerOverLoc)
                    };
                }
            }
            return Point {
                check: review.map(|g| ((lat, lon), g)),
                spread: spread(&single),
                ..point(lat, lon, "city", Source::Loc)
            };
        }
        if let Some((lat, lon)) = gaz {
            return point(lat, lon, "city", Source::Gazetteer);
        }
        if let Some((lat, lon)) = median(&coords(&multi)) {
            return Point {
                spread: spread(&multi),
                ..point(lat, lon, "city", Source::LocMultiCity)
            };
        }
        centroid
    }
}

/// A place whose LoC and gazetteer points are apart: km, name, state, LoC's
/// point, the gazetteer's.
type Gap<'a> = (f64, String, &'a str, (f64, f64), (f64, f64));

/// The median latitude and longitude, each on its own.
fn median(points: &[(f64, f64)]) -> Option<(f64, f64)> {
    if points.is_empty() {
        return None;
    }
    let mid = |mut v: Vec<f64>| {
        v.sort_by(f64::total_cmp);
        let n = v.len();
        if n % 2 == 1 {
            v[n / 2]
        } else {
            (v[n / 2 - 1] + v[n / 2]) / 2.0
        }
    };
    Some((
        mid(points.iter().map(|p| p.0).collect()),
        mid(points.iter().map(|p| p.1).collect()),
    ))
}

/// The pure part of [`geocode`].
pub fn build(
    raw: &BTreeMap<String, RawTitle>,
    titles: Vec<Title>,
    places: Vec<Place>,
    overrides: &[PlaceOverride],
    geo: &Geo,
) -> anyhow::Result<(Catalog, GeocodeReport)> {
    let mut report = GeocodeReport::default();
    let title_languages = super::languages::compiled()?;
    let derived: Vec<Derived> = raw
        .values()
        .flat_map(|r| {
            let d = derive_all(r, geo);
            if d.is_empty() {
                report.unresolved.push(r.lccn.clone());
            }
            d
        })
        .collect();

    // Each title's city, cleaned, renamed by any alias, and keyed.
    let names: Vec<Option<CityName>> = derived
        .iter()
        .map(|d| {
            d.city
                .as_deref()
                .map(|c| geo.city(c, d.state))
                .filter(|n| !n.key.is_empty())
        })
        .collect();
    report.aliased = names.iter().flatten().filter(|n| n.alias.is_some()).count();

    // Spellings that key alike are one variant; "" is the state itself.
    let mut variants: BTreeMap<(String, &'static str), Vec<usize>> = BTreeMap::new();
    for (i, d) in derived.iter().enumerate() {
        let key = names[i].as_ref().map(|n| n.key.clone()).unwrap_or_default();
        variants.entry((key, d.state.code)).or_default().push(i);
    }
    let ctx = Places {
        derived: &derived,
        names: &names,
        overrides: overrides
            .iter()
            .filter_map(|o| {
                let state = STATES
                    .iter()
                    .find(|s| s.code.eq_ignore_ascii_case(&o.state))?;
                Some(((geo.city(&o.city, state).key, state.code), o))
            })
            .collect(),
        geo,
    };

    // "X City" next to "X" in the same state is one town when their points
    // agree, under the name with more titles (on a tie, "X").
    let mut joins: HashMap<(String, &'static str), (String, &'static str)> = HashMap::new();
    for ((key, code), members) in &variants {
        let Some(base) = places::plain_key(key)
            .strip_suffix("city")
            .filter(|b| !b.is_empty())
        else {
            continue;
        };
        // The "X": the town named like this one without "City" when "X"
        // keys several towns, else the plain "X".
        let spelling = ctx
            .spelling(members, key)
            .map(|s| s.lookup())
            .unwrap_or_default();
        let bases: Vec<&(String, &'static str)> = variants
            .keys()
            .filter(|(k, c)| c == code && places::plain_key(k) == base)
            .collect();
        let Some(base_key) = bases
            .iter()
            .find(|(k, _)| {
                places::town_of(k)
                    .is_some_and(|t| places::same_words(&format!("{t} City"), &spelling))
            })
            .or_else(|| bases.iter().find(|(k, _)| places::town_of(k).is_none()))
            .map(|k| (*k).clone())
        else {
            continue;
        };
        let base_members = &variants[&base_key];
        let a = ctx.resolve(std::slice::from_ref(key), members, code);
        let b = ctx.resolve(std::slice::from_ref(&base_key.0), base_members, code);
        let placed = |p: &Point| p.source != Source::StateCentroid;
        if !placed(&a)
            || !placed(&b)
            || places::distance_km((a.lat, a.lon), (b.lat, b.lon)) > CITY_SUFFIX_KM
        {
            continue;
        }
        let this = (key.clone(), *code);
        if members.len() > base_members.len() {
            joins.insert(base_key, this);
        } else {
            joins.insert(this, base_key);
        }
    }
    let mut groups: BTreeMap<(String, &'static str), Group> = BTreeMap::new();
    for ((key, code), members) in variants {
        let mut target = (key.clone(), code);
        for _ in 0..4 {
            match joins.get(&target) {
                Some(next) => target = next.clone(),
                None => break,
            }
        }
        let g = groups.entry(target.clone()).or_insert_with(|| Group {
            key: target.0.clone(),
            code,
            variants: vec![target.0.clone()],
            members: Vec::new(),
        });
        if key != g.key {
            g.variants.push(key);
        }
        g.members.extend(members);
    }
    let groups: Vec<Group> = groups
        .into_values()
        .map(|mut g| {
            g.members.sort_unstable();
            g
        })
        .collect();

    // Stored places: each goes to the group with most of its titles (else
    // the one its name keys to), and each group keeps the place with most
    // of its titles (then the lowest ordinal). The others stay as they are.
    let stored_place_of: HashMap<&str, &str> = titles
        .iter()
        .map(|t| (t.lccn.as_str(), t.place_id.as_str()))
        .collect();
    // The places of titles with places by date, by the dates they are for.
    let stored_period_of: HashMap<(&str, Option<NaiveDate>, Option<NaiveDate>), &str> = titles
        .iter()
        .flat_map(|t| {
            t.place_periods
                .iter()
                .map(|p| ((t.lccn.as_str(), p.from, p.to), p.place_id.as_str()))
        })
        .collect();
    let index: HashMap<&str, usize> = places
        .iter()
        .enumerate()
        .map(|(i, p)| (p.id.as_str(), i))
        .collect();
    let mut by_key: HashMap<(String, String), Vec<usize>> = HashMap::new();
    for (i, p) in places.iter().enumerate() {
        if let Some(k) = place_key(p, geo) {
            by_key.entry(k).or_default().push(i);
        }
    }
    type Rank = (usize, bool, std::cmp::Reverse<usize>);
    let mut claims: HashMap<usize, (Rank, usize)> = HashMap::new();
    let mut counts: Vec<HashMap<usize, usize>> = Vec::with_capacity(groups.len());
    for (gi, g) in groups.iter().enumerate() {
        let mut c: HashMap<usize, (usize, bool)> = HashMap::new();
        for &m in &g.members {
            // A title's place is the one it is stored in. Its places by date
            // are the ones stored for the same dates: the title's own
            // place isn't theirs, and a place renamed by an override isn't
            // found by its name.
            let d = &derived[m];
            let stored = match &d.dated {
                Some(dated) if !dated.main => {
                    stored_period_of.get(&(d.raw.lccn.as_str(), dated.from, dated.to))
                }
                _ => stored_place_of.get(d.raw.lccn.as_str()),
            };
            // Only a place in the group's state: a title that moved state
            // starts a place there.
            if let Some(&pi) = stored
                .and_then(|id| index.get(id))
                .filter(|&&pi| places[pi].state == g.code)
            {
                c.entry(pi).or_default().0 += 1;
            }
        }
        for v in &g.variants {
            for &pi in by_key
                .get(&(v.clone(), g.code.to_owned()))
                .into_iter()
                .flatten()
            {
                c.entry(pi).or_default().1 = true;
            }
        }
        for (&pi, &(n, named)) in &c {
            let rank = (n, named, std::cmp::Reverse(gi));
            if claims.get(&pi).is_none_or(|(r, _)| rank > *r) {
                claims.insert(pi, (rank, gi));
            }
        }
        counts.push(c.into_iter().map(|(pi, (n, _))| (pi, n)).collect());
    }
    let mut chosen: Vec<Option<usize>> = vec![None; groups.len()];
    for (&pi, &(_, gi)) in &claims {
        let rank = |p: usize| (counts[gi][&p], std::cmp::Reverse(places[p].ordinal));
        if chosen[gi].is_none_or(|cur| rank(pi) > rank(cur)) {
            chosen[gi] = Some(pi);
        }
    }
    // The places a group took but didn't keep (folded into its place).
    let mut folded: Vec<Vec<usize>> = vec![Vec::new(); groups.len()];
    for (&pi, &(_, gi)) in &claims {
        if chosen[gi] != Some(pi) {
            folded[gi].push(pi);
        }
    }

    let referenced_before: BTreeSet<String> = titles.iter().map(|t| t.place_id.clone()).collect();
    let mut next_place = places.iter().map(|p| p.ordinal).max().unwrap_or(0);
    let mut used_ids: HashSet<String> = places.iter().map(|p| p.id.clone()).collect();
    let mut slots: Vec<Option<Place>> = places.into_iter().map(Some).collect();
    let mut kept = Vec::new();
    let mut place_of: HashMap<usize, String> = HashMap::new();
    let mut disagreements = Vec::new();
    let mut over_loc = Vec::new();
    let mut apart = Vec::new();
    for (gi, g) in groups.iter().enumerate() {
        let point = ctx.resolve(&g.variants, &g.members, g.code);
        match point.source {
            Source::Override => report.from_override += 1,
            Source::Loc => report.from_loc += 1,
            Source::Gazetteer => report.from_gazetteer += 1,
            Source::GazetteerOverLoc => report.gazetteer_over_loc += 1,
            Source::LocMultiCity => report.from_loc_multi_city += 1,
            Source::StateCentroid => report.state_centroid += 1,
        }
        let first = g.members[0];
        let state = derived[first].state;
        let name = match &names[first] {
            None => format!("{} (state)", state.name),
            Some(_) => {
                // The name: an override's, else an alias's, else the
                // gazetteer's spelling of LoC's, else LoC's (its most
                // frequent spelling among the titles of the variant with
                // most titles, the lowest LCCN's on a tie), tidied.
                let own = ctx
                    .spelling(&g.members, &g.key)
                    .expect("the group's own key has a title");
                let loc = &own.loc;
                point
                    .name
                    .clone()
                    .or_else(|| own.alias.clone())
                    .or_else(|| {
                        let plain = places::plain_key(&g.key);
                        let spelled = places::town_of(&g.key).unwrap_or(loc);
                        let found = match geo.gazetteer.find(g.code, plain, spelled) {
                            Found::One(p) => Some(p),
                            Found::Ambiguous => geo.gazetteer.get(g.code, plain),
                            Found::None => None,
                        };
                        found
                            .filter(|p| places::respelling(loc, &p.name))
                            .map(|p| p.name.clone())
                    })
                    .unwrap_or_else(|| places::unhyphenate(loc))
            }
        };
        if let Some((loc, gaz)) = point.check {
            let km = places::distance_km(loc, gaz);
            if point.source == Source::GazetteerOverLoc {
                over_loc.push((km, name.clone(), g.code, loc, gaz));
            } else if km > DISAGREE_KM {
                disagreements.push((km, name.clone(), g.code, loc, gaz));
            }
        }
        if let Some(s) = point.spread.as_ref().filter(|s| s.km > DISAGREE_KM) {
            let kind = match point.source {
                Source::LocMultiCity => "multi-city",
                _ => "single-city",
            };
            let at = |(ll, lccn): LocPoint| format!("{lccn} {:.4},{:.4}", ll.0, ll.1);
            apart.push((
                s.km,
                format!(
                    "{name}, {}: LoC {kind} points {:.0} km apart: {} and {} ({} points)",
                    g.code,
                    s.km,
                    at(s.a),
                    at(s.b),
                    s.points
                ),
            ));
        }
        // The other names its titles use, and the rule that put each here.
        let mut variants: Vec<Variant> = g
            .members
            .iter()
            .filter_map(|&m| {
                let d = &derived[m];
                let (spelled, rule) = if geo.title_place(&d.raw.lccn).is_some() {
                    // LoC's city for the title, before the override placed it.
                    let loc = d
                        .place_label
                        .as_deref()
                        .and_then(city_from_label)
                        .filter(|c| !names_a_state(c))
                        .or_else(|| d.raw.cities.first().map(|c| title_case(c)))?;
                    (loc, "title_place")
                } else {
                    let n = names[m].as_ref()?;
                    let rule = if n.alias.is_some() {
                        "alias"
                    } else if n.key != g.key {
                        "x_city"
                    } else {
                        "spelling"
                    };
                    (n.clean.clone(), rule)
                };
                (spelled != name).then(|| Variant {
                    name: spelled,
                    rule: rule.to_owned(),
                })
            })
            .collect();
        variants.sort();
        variants.dedup();
        // A folded place shows the same town until a full release moves
        // its published titles (an incremental release keeps them there).
        for &pi in &folded[gi] {
            if let Some(p) = slots[pi].as_mut() {
                p.name = name.clone();
                p.lat = point.lat;
                p.lon = point.lon;
                p.precision = point.precision.clone();
                p.coordinates_from = Some(point.source.as_str().to_owned());
                p.variants = variants.clone();
            }
        }
        let place = match chosen[gi].and_then(|pi| slots[pi].take()) {
            Some(mut p) => {
                p.name = name;
                p.lat = point.lat;
                p.lon = point.lon;
                p.precision = point.precision;
                p.coordinates_from = Some(point.source.as_str().to_owned());
                p.variants = variants;
                p
            }
            None => {
                report.new_places += 1;
                let (ordinal, id) = loop {
                    next_place += 1;
                    let id = format!("P{next_place:05}");
                    if used_ids.insert(id.clone()) {
                        break (next_place, id);
                    }
                };
                Place {
                    id,
                    ordinal,
                    name,
                    state: g.code.to_owned(),
                    lat: point.lat,
                    lon: point.lon,
                    precision: point.precision,
                    coordinates_from: Some(point.source.as_str().to_owned()),
                    variants,
                }
            }
        };
        for &m in &g.members {
            place_of.insert(m, place.id.clone());
        }
        kept.push(place);
    }
    // Places no group took (hand-written ones, and places folded into
    // another) are kept as they are: ids are never reused.
    kept.extend(slots.into_iter().flatten());
    let listed = |mut v: Vec<Gap>| {
        v.sort_by(|a, b| b.0.total_cmp(&a.0));
        v.iter()
            .take(MAX_LISTED)
            .map(|(km, name, code, loc, gaz)| {
                format!(
                    "{name}, {code}: LoC {:.4},{:.4}, gazetteer {:.4},{:.4} ({km:.0} km)",
                    loc.0, loc.1, gaz.0, gaz.1
                )
            })
            .collect::<Vec<_>>()
    };
    report.disagreements = disagreements.len();
    report.disagreement_examples = listed(disagreements);
    report.gazetteer_over_loc_places = listed(over_loc);
    apart.sort_by(|a, b| b.0.total_cmp(&a.0));
    report.loc_apart = apart.len();
    report.loc_apart_examples = apart
        .into_iter()
        .take(MAX_LISTED)
        .map(|(_, line)| line)
        .collect();

    // Titles. A title with places by date has an entry of `derived` for
    // each: its own place is the title's, the others its periods.
    let mut periods: HashMap<&str, Vec<PlacePeriod>> = HashMap::new();
    for (i, d) in derived.iter().enumerate() {
        if let Some(dated) = &d.dated {
            periods
                .entry(d.raw.lccn.as_str())
                .or_default()
                .push(PlacePeriod {
                    place_id: place_of[&i].clone(),
                    from: dated.from,
                    to: dated.to,
                });
        }
    }
    let mut by_lccn: BTreeMap<String, Title> =
        titles.into_iter().map(|t| (t.lccn.clone(), t)).collect();
    let mut next_title = by_lccn.values().map(|t| t.ordinal).max().unwrap_or(0);
    for (i, d) in derived.iter().enumerate() {
        if d.dated.as_ref().is_some_and(|dated| !dated.main) {
            continue;
        }
        let place_id = place_of[&i].clone();
        let place_periods = periods
            .get(d.raw.lccn.as_str())
            .cloned()
            .unwrap_or_default();
        let mut extra = BTreeMap::new();
        extra.insert("loc_title".into(), Value::from(d.raw.title.clone()));
        if let Some(r) = &d.raw.record {
            extra.insert("loc_record".into(), Value::from(r.clone()));
        }
        if let Some(p) = &d.place_label {
            extra.insert("place_of_publication".into(), Value::from(p.clone()));
        }
        if let Some(dates) = &d.raw.dates {
            extra.insert("dates".into(), Value::from(dates.clone()));
            let (first, last) = years(dates);
            if let Some(y) = first {
                extra.insert("first_year".into(), Value::from(y));
            }
            if let Some(y) = last {
                extra.insert("last_year".into(), Value::from(y));
            }
        }
        // Two of LoC's names can be one language (navaho, navajo): one code
        // each.
        let mut languages: Vec<String> = Vec::new();
        for code in d.raw.languages.iter().map(|l| language_code(l)) {
            if !languages.contains(&code) {
                languages.push(code);
            }
        }
        match by_lccn.get_mut(&d.raw.lccn) {
            Some(t) => {
                t.name = d.name.clone();
                t.place_id = place_id;
                t.place_periods = place_periods;
                t.state = d.state.code.into();
                t.languages = languages;
                // Replace what geocode derives (a refreshed record may lack
                // some of it); keep any other, hand-written fields.
                t.extra.retain(|k, _| !DERIVED_KEYS.contains(&k.as_str()));
                t.extra.extend(extra);
            }
            None => {
                report.new_titles += 1;
                next_title += 1;
                by_lccn.insert(
                    d.raw.lccn.clone(),
                    Title {
                        lccn: d.raw.lccn.clone(),
                        name: d.name.clone(),
                        ordinal: next_title,
                        place_id,
                        state: d.state.code.into(),
                        languages,
                        place_periods,
                        extra,
                    },
                );
            }
        }
    }
    // A title whose record lists the wrong languages takes those of
    // catalog/overrides/title-languages.json instead (#2443). This runs on
    // every title in the catalog, so one kept without a fresh record in the
    // cache is corrected too.
    for (lccn, codes) in title_languages {
        if let Some(t) = by_lccn.get_mut(lccn) {
            t.languages = codes.clone();
        }
    }
    let referenced: HashSet<&str> = by_lccn.values().map(|t| t.place_id.as_str()).collect();
    report.retired = referenced_before
        .into_iter()
        .filter(|id| !referenced.contains(id.as_str()))
        .collect();
    let catalog = Catalog::new(by_lccn.into_values().collect(), kept)?;
    report.titles = catalog.titles.len();
    report.places = catalog.places.len();
    Ok((catalog, report))
}

/// The (city, state) key of a stored place, or `None` for one in no known state.
fn place_key(p: &Place, geo: &Geo) -> Option<(String, String)> {
    let state = STATES.iter().find(|s| s.code == p.state)?;
    Some(if p.name == format!("{} (state)", state.name) {
        (String::new(), state.code.to_owned())
    } else {
        (geo.city(&p.name, state).key, state.code.to_owned())
    })
}

/// The `extra` fields geocode owns on a title.
const DERIVED_KEYS: &[&str] = &[
    "loc_record",
    "loc_title",
    "place_of_publication",
    "dates",
    "first_year",
    "last_year",
];

fn derive<'a>(r: &'a RawTitle, geo: &Geo) -> Option<Derived<'a>> {
    let (name, place_label) = split_title(&r.title);
    // A title placed by hand (catalog/overrides/title-places.json).
    if let Some((city, state)) = geo.title_place(&r.lccn) {
        return Some(Derived {
            raw: r,
            name,
            place_label,
            city: Some(city.to_owned()),
            state,
            dated: None,
        });
    }
    // The city the title names, else LoC's first listed city. A label that
    // names only a state ("(Nebraska)") has no city.
    let city = place_label
        .as_deref()
        .and_then(city_from_label)
        .filter(|c| !names_a_state(c))
        .or_else(|| r.cities.first().map(|c| title_case(c)));
    // LoC lists a record's cities and states by position: when the lists
    // line up, the city's state is the one at its position (the first, if
    // it is listed twice).
    let aligned = (r.cities.len() == r.states.len() && r.states.len() > 1)
        .then_some(city.as_deref())
        .flatten()
        .and_then(|c| {
            r.cities.iter().zip(&r.states).find_map(|(lc, ls)| {
                let s = state_by_name(ls)?;
                (geo.city(&title_case(lc), s).key == geo.city(c, s).key).then_some(s)
            })
        });
    let mut state = aligned.or_else(|| choose_state(&r.states, place_label.as_deref()))?;
    // Never a city in a state the gazetteer lacks it in, when another
    // listed state has it ("Salt Lake City" with Illinois and Utah listed).
    if let Some(c) = city.as_deref() {
        if !geo.has(c, state) {
            if let Some(other) = r
                .states
                .iter()
                .filter_map(|s| state_by_name(s))
                .find(|s| geo.has(c, s))
            {
                state = other;
            }
        }
    }
    Some(Derived {
        raw: r,
        name,
        place_label,
        city,
        state,
        dated: None,
    })
}

/// [`derive`] for each place of a title with places by date, else for the
/// title: none if its state can't be determined.
fn derive_all<'a>(r: &'a RawTitle, geo: &Geo) -> Vec<Derived<'a>> {
    let periods = geo.title_periods(&r.lccn);
    if periods.is_empty() {
        return derive(r, geo).into_iter().collect();
    }
    let (name, place_label) = split_title(&r.title);
    periods
        .iter()
        .map(|p| Derived {
            raw: r,
            name: name.clone(),
            place_label: place_label.clone(),
            city: Some(p.city.clone()),
            state: p.state,
            dated: Some(Dated {
                from: p.from,
                to: p.to,
                main: p.main,
            }),
        })
        .collect()
}

/// "Name (City, St.) 1890-1894" → ("Name", Some("City, St.")).
fn split_title(title: &str) -> (String, Option<String>) {
    let mut t = title.trim();
    // A trailing date range: digits, `?` and `-`, or "…-Current".
    if let Some((rest, last)) = t.rsplit_once(' ') {
        let is_dates = last.contains('-')
            && last
                .to_ascii_lowercase()
                .trim_end_matches("current")
                .chars()
                .all(|c| c.is_ascii_digit() || c == '?' || c == '-');
        if is_dates {
            t = rest.trim_end();
        }
    }
    if let Some(body) = t.strip_suffix(')') {
        let mut depth = 1;
        for (i, c) in body.char_indices().rev() {
            match c {
                ')' => depth += 1,
                '(' => {
                    depth -= 1;
                    if depth == 0 {
                        let name = body[..i].trim();
                        if !name.is_empty() {
                            return (name.to_owned(), Some(body[i + 1..].trim().to_owned()));
                        }
                        break;
                    }
                }
                _ => {}
            }
        }
    }
    (t.to_owned(), None)
}

/// "Canton, Dakota Territory, [S.D.]" → "Canton"; "Cincinnati [Ohio]" → "Cincinnati".
fn city_from_label(label: &str) -> Option<String> {
    // The first place named: "Minneapolis ; St. Paul" → "Minneapolis".
    let first = label.split([',', ';']).next()?;
    let mut out = String::new();
    let mut depth = 0;
    for c in first.chars() {
        match c {
            // Editorial notes: "[Ohio]", "(Oahu)".
            '[' | '(' => depth += 1,
            ']' | ')' => depth -= 1,
            _ if depth == 0 => out.push(c),
            _ => {}
        }
    }
    let city = out.split_whitespace().collect::<Vec<_>>().join(" ");
    // "the Dalles, Or." → "The Dalles".
    let mut chars = city.chars();
    let city: String = chars
        .next()
        .map(|f| f.to_uppercase().chain(chars).collect())
        .unwrap_or_default();
    (!city.is_empty()).then_some(city)
}

fn names_a_state(s: &str) -> bool {
    STATES.iter().any(|st| {
        st.name.eq_ignore_ascii_case(s) || st.abbrevs.iter().any(|a| a.eq_ignore_ascii_case(s))
    })
}

fn choose_state(states: &[String], label: Option<&str>) -> Option<&'static State> {
    let candidates: Vec<&'static State> = states.iter().filter_map(|s| state_by_name(s)).collect();
    match candidates.as_slice() {
        [] => None,
        [one] => Some(one),
        many => {
            // Several states: the one the title's own place label names.
            let label = label.unwrap_or("");
            let score = |s: &State| {
                std::iter::once(s.name)
                    .chain(s.abbrevs.iter().copied())
                    .filter(|a| contains_word(label, a))
                    .map(str::len)
                    .max()
                    .unwrap_or(0)
            };
            let best = many.iter().map(|s| score(s)).max().unwrap_or(0);
            many.iter().find(|s| score(s) == best).copied()
        }
    }
}

/// `needle` in `hay`, not as part of a longer word ("Va." in "W. Va." counts,
/// "Va." in "Nev." doesn't).
fn contains_word(hay: &str, needle: &str) -> bool {
    let hay_l = hay.to_lowercase();
    let needle = needle.to_lowercase();
    hay_l.match_indices(&needle).any(|(i, _)| {
        let before = hay_l[..i].chars().next_back();
        let after = hay_l[i + needle.len()..].chars().next();
        before.is_none_or(|c| !c.is_alphanumeric()) && after.is_none_or(|c| !c.is_alphanumeric())
    })
}

fn title_case(s: &str) -> String {
    s.split_whitespace()
        .map(|w| {
            let mut c = w.chars();
            c.next().map_or_else(String::new, |f| {
                f.to_uppercase().chain(c).collect::<String>()
            })
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// "1890-1894" → (1890, 1894); unknown digits ("18??") give `None`.
fn years(dates: &str) -> (Option<u16>, Option<u16>) {
    let mut parts = dates.split('-');
    let year = |p: Option<&str>| {
        p.and_then(|s| s.trim().parse::<u16>().ok())
            .filter(|y| *y >= 1600)
    };
    (year(parts.next()), year(parts.next()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::places::{Gazetteer, PlaceAlias};

    fn geo() -> &'static Geo {
        Geo::compiled().unwrap()
    }

    fn raw(
        lccn: &str,
        title: &str,
        cities: &[&str],
        states: &[&str],
        ll: Option<[f64; 2]>,
    ) -> RawTitle {
        RawTitle {
            lccn: lccn.into(),
            title: title.into(),
            cities: cities.iter().map(|s| s.to_string()).collect(),
            states: states.iter().map(|s| s.to_string()).collect(),
            latlong: ll,
            dates: Some("1890-18??".into()),
            languages: vec!["english".into(), "german".into()],
            record: None,
        }
    }

    #[test]
    fn two_names_for_one_language_are_one_code() {
        let mut t = raw(
            "sn92024097",
            "Adahooniłigii (Phoenix, Ariz.) 1943-????",
            &["phoenix"],
            &["arizona"],
            Some([33.45, -112.07]),
        );
        t.languages = vec!["navaho".into(), "navajo".into(), "english".into()];
        let r = BTreeMap::from([(t.lccn.clone(), t)]);
        let (c, _) = build(&r, vec![], vec![], &[], geo()).unwrap();
        assert_eq!(c.title("sn92024097").unwrap().languages, ["nav", "eng"]);
    }

    #[test]
    fn a_title_languages_override_replaces_the_records_languages() {
        // The Rhode Island Israelite's record lists Hebrew and English; its
        // text is Yiddish with some English (#2443).
        let mut t = raw(
            "sn92063918",
            "Rhode Island Israelite (Providence, R.I.) 1894-1895",
            &["providence"],
            &["rhode island"],
            Some([41.82, -71.41]),
        );
        t.languages = vec!["hebrew".into(), "english".into()];
        let r = BTreeMap::from([(t.lccn.clone(), t)]);
        let (c, _) = build(&r, vec![], vec![], &[], geo()).unwrap();
        let first = c.title("sn92063918").unwrap().clone();
        assert_eq!(first.languages, ["yid", "eng"]);
        // A title already in the catalog under the record's languages takes
        // the override's on the next build too.
        let mut stale = first;
        stale.languages = vec!["heb".into(), "eng".into()];
        let (c, _) = build(&r, vec![stale.clone()], c.places.clone(), &[], geo()).unwrap();
        assert_eq!(c.title("sn92063918").unwrap().languages, ["yid", "eng"]);
        // So does one whose record is missing from the cache.
        let (c, _) = build(&BTreeMap::new(), vec![stale], c.places.clone(), &[], geo()).unwrap();
        assert_eq!(c.title("sn92063918").unwrap().languages, ["yid", "eng"]);
    }

    #[test]
    fn splits_titles_and_places() {
        assert_eq!(
            split_title("The North Platte Tribune (North Platte, Neb.) 1890-1894"),
            (
                "The North Platte Tribune".into(),
                Some("North Platte, Neb.".into())
            )
        );
        assert_eq!(
            split_title("Dirva = Field (Cleveland, Ohio) 1915-Current").0,
            "Dirva = Field"
        );
        assert_eq!(
            split_title("Sauk Rapids Frontierman (Sauk Rapids, M.T. [i.e. Minn.]) 1855-1860").1,
            Some("Sauk Rapids, M.T. [i.e. Minn.]".into())
        );
        assert_eq!(split_title("No Place 1901-1902"), ("No Place".into(), None));
        assert_eq!(
            city_from_label("Cincinnati [Ohio]").as_deref(),
            Some("Cincinnati")
        );
        assert_eq!(
            city_from_label("the Dalles, Or.").as_deref(),
            Some("The Dalles")
        );
        assert_eq!(city_from_label("[Topaz, Utah]"), None);
        assert_eq!(
            city_from_label("Minneapolis ; St. Paul").as_deref(),
            Some("Minneapolis")
        );
        assert_eq!(
            city_from_label("Honolulu (Oahu), Hawaii").as_deref(),
            Some("Honolulu")
        );
        assert_eq!(
            city_from_label("Canton, Dakota Territory, [S.D.]").as_deref(),
            Some("Canton")
        );
        assert_eq!(years("1???-1914"), (None, Some(1914)));
        assert_eq!(years("1915-current"), (Some(1915), None));
    }

    #[test]
    fn picks_the_state_the_title_names() {
        let s = |states: &[&str], label: &str| {
            choose_state(
                &states.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
                Some(label),
            )
            .map(|s| s.code)
        };
        assert_eq!(s(&["alabama", "mississippi"], "Petal, Miss."), Some("MS"));
        assert_eq!(
            s(&["virginia", "west virginia"], "Wheeling, W. Va."),
            Some("WV")
        );
        assert_eq!(
            s(&["virginia", "west virginia"], "Richmond, Va."),
            Some("VA")
        );
        assert_eq!(s(&["nebraska"], "anything"), Some("NE"));
        assert_eq!(s(&["atlantis"], "x"), None);
    }

    #[test]
    fn builds_a_stable_catalog() {
        let mut r = BTreeMap::new();
        for t in [
            raw(
                "sn2",
                "Miami Citizen (Miami, Fla.) 1937-1949",
                &["miami"],
                &["florida"],
                Some([25.77, -80.19]),
            ),
            raw(
                "sn1",
                "Miami Labor Citizen (Miami, Fla.) 1949-1956",
                &["miami"],
                &["florida"],
                Some([25.78, -80.2]),
            ),
            raw(
                "sn3",
                "Somewhere Gazette (Nowhere, Iowa) 1900-1901",
                &["nowhere"],
                &["iowa"],
                None,
            ),
            raw("sn4", "State Paper 1900-1901", &[], &["ohio"], None),
            raw(
                "sn5",
                "Lost Paper (Atlantis) 1900-1901",
                &["x"],
                &["atlantis"],
                None,
            ),
        ] {
            r.insert(t.lccn.clone(), t);
        }
        let (c, rep) = build(&r, vec![], vec![], &[], geo()).unwrap();
        assert_eq!(rep.unresolved, ["sn5"]);
        assert_eq!((rep.new_titles, rep.new_places), (4, 3));
        // Both Miami papers share one place, at the median of their points.
        let miami = c.place(&c.title("sn1").unwrap().place_id).unwrap();
        assert_eq!(c.title("sn2").unwrap().place_id, miami.id);
        assert_eq!((miami.name.as_str(), miami.state.as_str()), ("Miami", "FL"));
        assert!((miami.lat - 25.775).abs() < 1e-9 && (miami.lon + 80.195).abs() < 1e-9);
        assert_eq!(miami.precision, "city");
        let nowhere = c.place(&c.title("sn3").unwrap().place_id).unwrap();
        assert_eq!(
            (nowhere.name.as_str(), nowhere.precision.as_str()),
            ("Nowhere", "state")
        );
        let ohio = c.place(&c.title("sn4").unwrap().place_id).unwrap();
        assert_eq!(ohio.name, "Ohio (state)");
        let t1 = c.title("sn1").unwrap();
        assert_eq!(t1.name, "Miami Labor Citizen");
        assert_eq!(t1.languages, ["eng", "ger"]);
        assert_eq!(t1.extra["first_year"], 1890);

        // A rebuild with a new title and an override keeps every existing
        // ordinal and id, and moves Nowhere to its override.
        r.insert(
            "sn0".into(),
            raw(
                "sn0",
                "Early Bird (Akron, Ohio) 1850-1851",
                &["akron"],
                &["ohio"],
                Some([41.08, -81.51]),
            ),
        );
        let o = PlaceOverride {
            city: "Nowhere".into(),
            state: "IA".into(),
            lat: 42.0,
            lon: -93.0,
            name: None,
            added: "2026-10-06".into(),
            history: vec![],
            reason: "test".into(),
            reference: 1,
            source: "test".into(),
            updated: None,
            precision: "city".into(),
        };
        let (c2, rep2) = build(&r, c.titles.clone(), c.places.clone(), &[o], geo()).unwrap();
        assert_eq!(
            (rep2.new_titles, rep2.new_places, rep2.from_override),
            (1, 1, 1)
        );
        for t in &c.titles {
            let t2 = c2.title(&t.lccn).unwrap();
            assert_eq!((t2.ordinal, &t2.place_id), (t.ordinal, &t.place_id));
        }
        assert_eq!(c2.title("sn0").unwrap().ordinal, 5);
        let nowhere2 = c2.place(&nowhere.id).unwrap();
        assert_eq!((nowhere2.lat, nowhere2.precision.as_str()), (42.0, "city"));
    }

    #[test]
    fn the_city_comes_from_the_title_label() {
        // No location_city: the label still names the city.
        let r = raw(
            "sn1",
            "Weekly Star (Canton, Ohio) 1880-1881",
            &[],
            &["ohio"],
            None,
        );
        assert_eq!(derive(&r, geo()).unwrap().city.as_deref(), Some("Canton"));
        // A label naming only the state has no city: the state's place.
        let r = raw(
            "sn2",
            "State Journal (Nebraska) 1880-1881",
            &[],
            &["nebraska"],
            None,
        );
        assert_eq!(derive(&r, geo()).unwrap().city, None);
        // No label: LoC's first city.
        let r = raw("sn3", "Plain Name", &["north platte"], &["nebraska"], None);
        assert_eq!(
            derive(&r, geo()).unwrap().city.as_deref(),
            Some("North Platte")
        );
    }

    #[test]
    fn a_refresh_replaces_derived_fields_and_keeps_others() {
        let mut r = BTreeMap::new();
        let first = raw(
            "sn1",
            "Paper (Akron, Ohio) 1890-1900",
            &["akron"],
            &["ohio"],
            None,
        );
        r.insert("sn1".to_owned(), first);
        let (c, _) = build(&r, vec![], vec![], &[], geo()).unwrap();
        let mut titles = c.titles.clone();
        titles[0]
            .extra
            .insert("note".into(), Value::from("hand-written"));
        assert!(titles[0].extra.contains_key("place_of_publication"));
        // The refreshed record has no label and no dates.
        let mut refreshed = raw("sn1", "Paper", &["akron"], &["ohio"], None);
        refreshed.dates = None;
        r.insert("sn1".to_owned(), refreshed);
        let (c2, _) = build(&r, titles, c.places.clone(), &[], geo()).unwrap();
        let extra = &c2.title("sn1").unwrap().extra;
        for gone in ["place_of_publication", "dates", "first_year", "last_year"] {
            assert!(!extra.contains_key(gone), "{gone} should be gone");
        }
        assert_eq!(extra["loc_title"], "Paper");
        assert_eq!(extra["note"], "hand-written");
    }

    #[test]
    fn the_overrides_in_git_parse() {
        let o = place_overrides(PLACE_OVERRIDES).unwrap();
        assert!(o.iter().any(|p| p.city == "New Echota" && p.state == "GA"));
        let ok = |json: &str| place_overrides(json).is_ok();
        let entry = |more: &str| {
            format!(
                r#"[{{"added": "2026-10-07", "city": "X", "lat": 1, "lon": 2, "reason": "Why.", "ref": 223, "source": "Where from.", "state": "IL"{more}}}]"#
            )
        };
        assert!(ok(&entry("")));
        // The audit fields are required, and checked.
        for field in ["added", "reason", "ref", "source"] {
            let mut v: serde_json::Value = serde_json::from_str(&entry("")).unwrap();
            v[0].as_object_mut().unwrap().remove(field);
            assert!(!ok(&v.to_string()), "without {field}");
        }
        assert!(!ok(&entry("").replace("Where from.", " ")));
        assert!(!ok(&entry("").replace("2026-10-07", "10/7/2026")));
        assert!(!ok(&entry("").replace("223", "0")));
        assert!(!ok(&entry(r#", "updated": "2026-10-08""#)));
        assert!(ok(&entry(
            r#", "history": [{"lat": 0.5, "reason": "Old.", "ref": 1, "source": "Old.", "updated": "2026-10-07"}], "updated": "2026-10-08""#
        )));
        // A name added later: the earlier version had none.
        assert!(ok(&entry(
            r#", "history": [{"name": null, "reason": "Old.", "ref": 1, "source": "Old.", "updated": "2026-10-07"}], "updated": "2026-10-08""#
        )));
        // An earlier version's values have the entry's types.
        for bad in [
            r#""lat": "north""#,
            r#""lon": 200"#,
            r#""precision": "town""#,
            r#""name": 5"#,
            r#""name": " ""#,
        ] {
            assert!(
                !ok(&entry(&format!(
                    r#", "history": [{{{bad}, "reason": "Old.", "ref": 1, "source": "Old.", "updated": "2026-10-07"}}], "updated": "2026-10-08""#
                ))),
                "{bad}"
            );
        }
        // Unknown fields, states, precisions and far-off coordinates too.
        assert!(!ok(&entry(r#", "note": "Why.""#)));
        assert!(!ok(&entry(r#", "name": " ""#)));
        assert!(ok(&entry(r#", "name": "Echota""#)));
        assert!(!ok(&entry("").replace(r#""IL""#, r#""XX""#)));
        assert!(!ok(&entry(r#", "precision": "town""#)));
        assert!(!ok(&entry("").replace(r#""lat": 1"#, r#""lat": 91"#)));
    }

    #[test]
    fn keeps_hand_written_titles_and_places() {
        let place = Place {
            id: "P00001".into(),
            ordinal: 1,
            name: "Fixture City A (Chicago area)".into(),
            state: "IL".into(),
            lat: 41.88,
            lon: -87.63,
            precision: "city".into(),
            coordinates_from: None,
            variants: vec![],
        };
        let title = Title {
            lccn: "sn99000001".into(),
            name: "The Fixture Gazette 1".into(),
            ordinal: 1,
            place_id: "P00001".into(),
            state: "IL".into(),
            languages: vec!["eng".into()],
            place_periods: vec![],
            extra: BTreeMap::new(),
        };
        let (c, _) = build(
            &BTreeMap::new(),
            vec![title.clone()],
            vec![place.clone()],
            &[],
            geo(),
        )
        .unwrap();
        assert_eq!(c.titles, vec![title]);
        assert_eq!(c.places, vec![place]);
    }

    const MEMPHIS: [f64; 2] = [35.1495, -90.0490];
    const SELMA: [f64; 2] = [32.4074, -87.0211];

    fn catalog_of(titles: Vec<RawTitle>, geo: &Geo) -> (Catalog, GeocodeReport) {
        let r: BTreeMap<String, RawTitle> =
            titles.into_iter().map(|t| (t.lccn.clone(), t)).collect();
        build(&r, vec![], vec![], &[], geo).unwrap()
    }

    fn place_of<'a>(c: &'a Catalog, lccn: &str) -> &'a Place {
        c.place(&c.title(lccn).unwrap().place_id).unwrap()
    }

    fn near(p: &Place, ll: [f64; 2]) -> bool {
        places::distance_km((p.lat, p.lon), (ll[0], ll[1])) < 1.0
    }

    /// A paper that moved lists every city but has one latlong (Selma's).
    fn memphis_daily_appeal() -> RawTitle {
        raw(
            "sn1",
            "Memphis Daily Appeal (Memphis, Tenn.) 1847-1886",
            &[
                "memphis",
                "grenada",
                "jackson",
                "atlanta",
                "montgomery",
                "columbus",
                "selma",
            ],
            &["tennessee", "mississippi", "georgia", "alabama"],
            Some(SELMA),
        )
    }

    #[test]
    fn a_multi_city_record_listed_first_no_longer_moves_its_place() {
        let gaz = Gazetteer::parse("state,name,lat,lon\nTN,Memphis,35.1,-89.97\n").unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        // With a single-city Memphis record: its point, whatever comes first.
        let (c, rep) = catalog_of(
            vec![
                memphis_daily_appeal(),
                raw(
                    "sn2",
                    "Public Ledger (Memphis, Tenn.) 1865-1893",
                    &["memphis"],
                    &["tennessee"],
                    Some(MEMPHIS),
                ),
            ],
            &geo,
        );
        let p = place_of(&c, "sn1");
        assert_eq!((p.name.as_str(), p.state.as_str()), ("Memphis", "TN"));
        assert!(near(p, MEMPHIS), "{p:?}");
        assert_eq!(c.title("sn2").unwrap().place_id, p.id);
        assert_eq!((rep.from_loc, rep.from_loc_multi_city), (1, 0));

        // Only the multi-city record: the gazetteer, not Selma.
        let (c, rep) = catalog_of(vec![memphis_daily_appeal()], &geo);
        let p = place_of(&c, "sn1");
        assert_eq!((p.lat, p.lon, p.precision.as_str()), (35.1, -89.97, "city"));
        assert_eq!(rep.from_gazetteer, 1);

        // Not in the gazetteer either: LoC's point after all, as a last resort.
        let (c, rep) = catalog_of(vec![memphis_daily_appeal()], &Geo::default());
        assert!(near(place_of(&c, "sn1"), SELMA));
        assert_eq!(rep.from_loc_multi_city, 1);
    }

    #[test]
    fn far_from_the_gazetteer() {
        let memphis = |ll| {
            vec![raw(
                "sn1",
                "Paper (Memphis, Tenn.) 1900-1901",
                &["memphis"],
                &["tennessee"],
                Some(ll),
            )]
        };
        // The state's only Memphis, 400 km from LoC's point: the gazetteer's.
        let gaz = Gazetteer::parse("state,name,lat,lon\nTN,Memphis,35.1,-89.97\n").unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        let (c, rep) = catalog_of(memphis(SELMA), &geo);
        let p = place_of(&c, "sn1");
        assert_eq!((p.lat, p.lon, p.precision.as_str()), (35.1, -89.97, "city"));
        assert_eq!((rep.gazetteer_over_loc, rep.disagreements), (1, 0));
        assert!(
            rep.gazetteer_over_loc_places[0].starts_with("Memphis, TN: LoC 32.4074,-87.0211"),
            "{:?}",
            rep.gazetteer_over_loc_places
        );

        // 50 km off: LoC's point is kept, and listed for review.
        let (c, rep) = catalog_of(memphis([35.1, -89.42]), &geo);
        assert!(near(place_of(&c, "sn1"), [35.1, -89.42]));
        assert_eq!((rep.gazetteer_over_loc, rep.disagreements), (0, 1));
        assert!(rep.disagreement_examples[0].starts_with("Memphis, TN: "));

        // Two towns of the name in the state: LoC's point, for review.
        let gaz =
            Gazetteer::parse("state,name,lat,lon\nTN,Memphis,35.1,-89.97\nTN,Memphis,36.0,-84.0\n")
                .unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        let (c, rep) = catalog_of(memphis(SELMA), &geo);
        assert!(near(place_of(&c, "sn1"), SELMA));
        assert_eq!((rep.gazetteer_over_loc, rep.disagreements), (0, 1));
    }

    /// The two Cherokee Phoenix records (#223), as LoC has them.
    fn cherokee_phoenix() -> Vec<RawTitle> {
        vec![
            raw(
                "sn83020866",
                "Cherokee Phoenix (New Echota [Ga.]) 1828-1829",
                &["new town"],
                &["georgia"],
                Some([34.018537, -84.263583]),
            ),
            raw(
                "sn83020874",
                "Cherokee Phoenix, and Indians' Advocate (New Echota [Ga.]) 1829-1834",
                &["echota"],
                &["georgia"],
                Some([34.520087, -84.942443]),
            ),
        ]
    }

    #[test]
    fn new_echota_without_its_override() {
        // Both titles are New Echota, from their labels; their records list
        // the city as "new town" and "echota", neither of which keys as New
        // Echota, so neither record counts as listing only this city.
        let geo = geo();
        let ga = STATES.iter().find(|s| s.code == "GA").unwrap();
        assert_eq!(geo.city("New Echota", ga).key, "newechota");
        assert_eq!(geo.city("New Town", ga).key, "newtown");
        assert_eq!(geo.city("Echota", ga).key, "echota");
        assert!(
            !geo.has("New Echota", ga),
            "the gazetteer has no New Echota"
        );

        let (c, rep) = catalog_of(cherokee_phoenix(), geo);
        let p = place_of(&c, "sn83020866");
        assert_eq!(c.title("sn83020874").unwrap().place_id, p.id);
        assert_eq!((p.name.as_str(), p.state.as_str()), ("New Echota", "GA"));
        // So no single-city point and no gazetteer point: the median of the
        // two multi-city points, about 42 km from each. (Before October
        // 2026 a place took its first title's point, by LCCN: sn83020866's,
        // the point the site shows.)
        assert_eq!((rep.from_loc, rep.from_loc_multi_city), (0, 1));
        assert_eq!(p.coordinates_from.as_deref(), Some("loc_multi_city"));
        // Both records' titles name it New Echota.
        assert!(p.variants.is_empty());
        assert!(near(p, [34.269312, -84.603013]), "{p:?}");
        // The report lists the two points, 84 km apart.
        assert_eq!(rep.loc_apart, 1);
        assert_eq!(
            rep.loc_apart_examples,
            ["New Echota, GA: LoC multi-city points 84 km apart: sn83020866 34.0185,-84.2636 and sn83020874 34.5201,-84.9424 (2 points)"]
        );

        // The override in git puts it at sn83020874's point, and the
        // report no longer lists it.
        let r: BTreeMap<String, RawTitle> = cherokee_phoenix()
            .into_iter()
            .map(|t| (t.lccn.clone(), t))
            .collect();
        let overrides = place_overrides(PLACE_OVERRIDES).unwrap();
        let (c, rep) = build(&r, vec![], vec![], &overrides, geo).unwrap();
        let p = place_of(&c, "sn83020866");
        assert_eq!((p.lat, p.lon), (34.520087, -84.942443));
        assert_eq!(
            (p.name.as_str(), p.coordinates_from.as_deref()),
            ("New Echota", Some("override"))
        );
        assert_eq!((rep.from_override, rep.loc_apart), (1, 0));
    }

    #[test]
    fn single_city_points_far_apart_are_listed() {
        let paper = |lccn: &str, ll| {
            raw(
                lccn,
                "Paper (Memphis, Tenn.) 1900-1901",
                &["memphis"],
                &["tennessee"],
                Some(ll),
            )
        };
        // Not in the gazetteer: the median of the three single-city points,
        // one of them Selma's, about 400 km off.
        let (c, rep) = catalog_of(
            vec![
                paper("sn1", MEMPHIS),
                paper("sn2", [35.15, -90.05]),
                paper("sn3", SELMA),
            ],
            &Geo::default(),
        );
        assert_eq!(place_of(&c, "sn1").coordinates_from.as_deref(), Some("loc"));
        assert_eq!(rep.loc_apart, 1);
        assert!(
            rep.loc_apart_examples[0].starts_with("Memphis, TN: LoC single-city points 4"),
            "{:?}",
            rep.loc_apart_examples
        );
        assert!(rep.loc_apart_examples[0].ends_with("(3 points)"));

        // Within 25 km of each other: not listed.
        let (_, rep) = catalog_of(
            vec![paper("sn1", MEMPHIS), paper("sn2", [35.2, -89.9])],
            &Geo::default(),
        );
        assert_eq!(rep.loc_apart, 0);

        // A multi-city point far off isn't listed when single-city points
        // place the city (it isn't used).
        let (_, rep) = catalog_of(
            vec![memphis_daily_appeal(), paper("sn2", MEMPHIS)],
            &Geo::default(),
        );
        assert_eq!((rep.from_loc, rep.loc_apart), (1, 0));
    }

    #[test]
    fn multi_city_records_pair_cities_and_states_by_position() {
        let gaz = Gazetteer::parse(
            "state,name,lat,lon\nIL,Chicago,41.88,-87.63\nUT,Salt Lake City,40.76,-111.89\n",
        )
        .unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        let state = |r: &RawTitle| derive(r, &geo).unwrap().state.code;
        // The label names Salt Lake City and both states: the position pairs it with Utah.
        let r = raw(
            "sn1",
            "The Broad Ax (Salt Lake City, Utah ; Chicago, Ill.) 1895-19??",
            &["chicago", "salt lake city"],
            &["illinois", "utah"],
            None,
        );
        assert_eq!(state(&r), "UT");
        // No label: the record's first city, in its own state.
        let r = raw(
            "sn2",
            "The Broad Ax",
            &["salt lake city", "chicago"],
            &["utah", "illinois"],
            None,
        );
        let d = derive(&r, &geo).unwrap();
        assert_eq!(
            (d.city.as_deref(), d.state.code),
            (Some("Salt Lake City"), "UT")
        );
        // Lists that don't line up: never a state the gazetteer lacks the
        // city in, when another listed state has it.
        let r = raw(
            "sn3",
            "Intermountain Catholic (Salt Lake City, Colo.) 1899-1926",
            &["salt lake city"],
            &["colorado", "utah"],
            None,
        );
        assert_eq!(state(&r), "UT");
        // A city no gazetteer lists keeps the state its label names.
        let r = raw(
            "sn4",
            "Paper (Nowhere, Colo.) 1899-1926",
            &["nowhere"],
            &["colorado", "utah"],
            None,
        );
        assert_eq!(state(&r), "CO");
    }

    #[test]
    fn a_title_place_overrides_the_record() {
        let geo = Geo::default()
            .with_title_places(&[places::TitlePlace {
                city: "Chicago".into(),
                lccn: "sn84024055".into(),
                added: "2026-10-06".into(),
                history: vec![],
                places: vec![],
                reason: "test".into(),
                reference: 1,
                source: "test".into(),
                updated: None,
                state: "IL".into(),
            }])
            .unwrap();
        let r = raw(
            "sn84024055",
            "The Broad Ax (Salt Lake City, Utah) 1895-19??",
            &["chicago", "salt lake city"],
            &["illinois", "utah"],
            Some([40.76, -111.89]),
        );
        let d = derive(&r, &geo).unwrap();
        assert_eq!((d.city.as_deref(), d.state.code), (Some("Chicago"), "IL"));
        assert_eq!(d.place_label.as_deref(), Some("Salt Lake City, Utah"));
        // Its record lists two cities, so its latlong doesn't place Chicago.
        let (c, rep) = catalog_of(vec![r], &geo);
        let p = place_of(&c, "sn84024055");
        assert_eq!(p.name, "Chicago");
        assert_eq!(
            p.variants,
            [Variant {
                name: "Salt Lake City".into(),
                rule: "title_place".into()
            }]
        );
        assert_eq!(rep.from_loc_multi_city, 1);
    }

    /// The Morning Star's entry as `title-places.json` has it, less the
    /// audit trail's later changes: Limerick, Maine, to Nov. 13, 1833, then
    /// Dover, N.H., its own place.
    fn dated_geo(with_entry: bool) -> Geo {
        let entry: Vec<places::TitlePlace> = serde_json::from_str(
            r#"[{"added": "2026-10-10", "city": "Dover", "lccn": "sn84024361",
                "places": [{"city": "Limerick", "state": "ME", "to": "1833-11-13"},
                           {"city": "Dover", "from": "1833-11-14", "state": "NH"}],
                "reason": "test", "ref": 1066, "source": "test", "state": "NH"}]"#,
        )
        .unwrap();
        let gaz = Gazetteer::parse("state,name,lat,lon\nNH,Dover,43.19,-70.87\n").unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        if with_entry {
            geo.with_title_places(&entry).unwrap()
        } else {
            geo
        }
    }

    fn limerick_override() -> PlaceOverride {
        PlaceOverride {
            city: "Limerick".into(),
            state: "ME".into(),
            lat: 43.69,
            lon: -70.79,
            name: None,
            added: "2026-10-24".into(),
            history: vec![],
            reason: "test".into(),
            reference: 1066,
            source: "test".into(),
            updated: None,
            precision: "city".into(),
        }
    }

    fn morning_star_records() -> BTreeMap<String, RawTitle> {
        // The record lists Dover only, at Dover's point, whatever the label.
        [
            raw(
                "sn84024361",
                "Morning Star (Limerick, Me.) 1826-1857",
                &["dover"],
                &["new hampshire"],
                Some([43.19, -70.87]),
            ),
            raw(
                "sn2",
                "Dover Enquirer (Dover, N.H.) 1840-1850",
                &["dover"],
                &["new hampshire"],
                Some([43.19, -70.87]),
            ),
        ]
        .into_iter()
        .map(|t| (t.lccn.clone(), t))
        .collect()
    }

    #[test]
    fn a_title_with_places_by_date_has_a_place_for_each() {
        let geo = dated_geo(true);
        let r = morning_star_records();
        let (c, rep) = build(&r, vec![], vec![], &[limerick_override()], &geo).unwrap();
        assert_eq!((rep.titles, rep.places, rep.new_places), (2, 2, 2));
        let day = |s: &str| Some(s.parse::<NaiveDate>().unwrap());

        // The title's place is the one its entry names, shared with the
        // other titles of the town.
        let t = c.title("sn84024361").unwrap();
        let own = c.place(&t.place_id).unwrap();
        assert_eq!((own.name.as_str(), own.state.as_str()), ("Dover", "NH"));
        assert_eq!(t.state, "NH");
        assert_eq!(c.title("sn2").unwrap().place_id, t.place_id);
        assert!(c.title("sn2").unwrap().place_periods.is_empty());

        // And each page's place is the one of its date.
        assert_eq!(t.place_periods.len(), 2);
        let (early, late) = (&t.place_periods[0], &t.place_periods[1]);
        assert_eq!((early.from, early.to), (None, day("1833-11-13")));
        assert_eq!((late.from, late.to), (day("1833-11-14"), None));
        assert_eq!(late.place_id, t.place_id);
        let maine = c.place(&early.place_id).unwrap();
        assert_eq!(
            (maine.name.as_str(), maine.state.as_str()),
            ("Limerick", "ME")
        );
        assert_ne!(maine.id, own.id);
        assert_eq!(maine.coordinates_from.as_deref(), Some("override"));
        assert!(
            near(maine, [43.69, -70.79]),
            "Limerick isn't pinned at the record's point in Dover"
        );
        assert_eq!(rep.from_override, 1);
        assert_eq!(
            c.place_on(t, "1828-05-14".parse().unwrap()).unwrap().id,
            maine.id
        );
        assert_eq!(
            c.place_on(t, "1840-01-01".parse().unwrap()).unwrap().id,
            own.id
        );

        // Dover's variants name the label the title was given.
        assert_eq!(
            own.variants,
            [Variant {
                name: "Limerick".into(),
                rule: "title_place".into()
            }]
        );
        assert!(maine.variants.is_empty());

        // Run again on its own catalog: nothing changes, no id is new.
        let (again, rep) = build(
            &r,
            c.titles.clone(),
            c.places.clone(),
            &[limerick_override()],
            &geo,
        )
        .unwrap();
        assert_eq!((again.titles, again.places), (c.titles, c.places));
        assert_eq!(
            (rep.new_titles, rep.new_places, rep.retired.len()),
            (0, 0, 0)
        );
    }

    /// An override that names a place differently than its city is found by
    /// the titles stored in it, not by its name, which keys differently.
    #[test]
    fn a_renamed_place_by_date_keeps_its_id_in_every_build() {
        let geo = dated_geo(true);
        let r = morning_star_records();
        let renamed = PlaceOverride {
            name: Some("Historic Limerick".into()),
            ..limerick_override()
        };
        let (first, rep) = build(&r, vec![], vec![], std::slice::from_ref(&renamed), &geo).unwrap();
        assert_eq!((rep.titles, rep.places, rep.new_places), (2, 2, 2));
        let t = first.title("sn84024361").unwrap();
        let maine = first.place(&t.place_periods[0].place_id).unwrap();
        assert_eq!(maine.name, "Historic Limerick");
        // No title has it as its own place, so only its period names it.
        assert_ne!(maine.id, t.place_id);
        let mut now = first;
        for _ in 0..2 {
            let (next, rep) = build(
                &r,
                now.titles.clone(),
                now.places.clone(),
                std::slice::from_ref(&renamed),
                &geo,
            )
            .unwrap();
            assert_eq!(
                (rep.new_titles, rep.new_places, rep.retired.len()),
                (0, 0, 0)
            );
            assert_eq!((&next.titles, &next.places), (&now.titles, &now.places));
            now = next;
        }
    }

    #[test]
    fn a_title_loses_its_periods_with_its_entry() {
        let r = morning_star_records();
        let (c, _) = build(&r, vec![], vec![], &[limerick_override()], &dated_geo(true)).unwrap();
        assert_eq!(c.title("sn84024361").unwrap().place_periods.len(), 2);
        // Placed as its record says again: one place, and the periods gone.
        let (c2, _) = build(
            &r,
            c.titles.clone(),
            c.places.clone(),
            &[limerick_override()],
            &dated_geo(false),
        )
        .unwrap();
        let t = c2.title("sn84024361").unwrap();
        assert!(t.place_periods.is_empty());
        assert_eq!(t.ordinal, c.title("sn84024361").unwrap().ordinal);
    }

    #[test]
    fn spelling_variants_and_aliases_share_a_place() {
        let alias = PlaceAlias {
            from: "Skaguay".into(),
            added: "2026-10-06".into(),
            history: vec![],
            reason: "old spelling".into(),
            reference: 1,
            source: "test".into(),
            updated: None,
            state: "AK".into(),
            to: "Skagway".into(),
        };
        let geo = Geo::new(Gazetteer::default(), &[alias]).unwrap();
        let (c, rep) = catalog_of(
            vec![
                raw(
                    "sn1",
                    "A (St. Paul, Minn.) 1900-1901",
                    &["st. paul"],
                    &["minnesota"],
                    Some([44.95, -93.09]),
                ),
                raw(
                    "sn2",
                    "B (Saint Paul, Minn.) 1900-1901",
                    &["saint paul"],
                    &["minnesota"],
                    Some([44.94, -93.1]),
                ),
                raw(
                    "sn3",
                    "C (Chicago Ill.) 1900-1901",
                    &["chicago"],
                    &["illinois"],
                    Some([41.88, -87.63]),
                ),
                raw(
                    "sn4",
                    "D (Chicago, Ill.) 1900-1901",
                    &["chicago"],
                    &["illinois"],
                    Some([41.88, -87.63]),
                ),
                raw(
                    "sn5",
                    "E (Skaguay, Alaska) 1900-1901",
                    &["skaguay"],
                    &["alaska"],
                    Some([59.45, -135.31]),
                ),
                raw(
                    "sn6",
                    "F (Skagway, Alaska) 1900-1901",
                    &["skagway"],
                    &["alaska"],
                    Some([59.46, -135.31]),
                ),
                raw(
                    "sn7",
                    "G (Anderson Court House, S.C.) 1860-1861",
                    &["anderson court house"],
                    &["south carolina"],
                    Some([34.5, -82.65]),
                ),
                raw(
                    "sn8",
                    "H (Anderson, S.C.) 1900-1901",
                    &["anderson"],
                    &["south carolina"],
                    Some([34.5, -82.65]),
                ),
                raw(
                    "sn9",
                    "I (East Providence, R.I.) 1900-1901",
                    &["east providence"],
                    &["rhode island"],
                    Some([41.81, -71.37]),
                ),
                raw(
                    "sn10",
                    "J (Providence, R.I.) 1900-1901",
                    &["providence"],
                    &["rhode island"],
                    Some([41.82, -71.41]),
                ),
            ],
            &geo,
        );
        for (a, b) in [
            ("sn1", "sn2"),
            ("sn3", "sn4"),
            ("sn5", "sn6"),
            ("sn7", "sn8"),
        ] {
            assert_eq!(place_of(&c, a).id, place_of(&c, b).id, "{a} {b}");
        }
        assert_ne!(place_of(&c, "sn9").id, place_of(&c, "sn10").id);
        assert_eq!(place_of(&c, "sn5").name, "Skagway");
        assert_eq!(place_of(&c, "sn3").name, "Chicago");
        // Each place records the other names its titles use, and the rule.
        assert_eq!(
            place_of(&c, "sn5").variants,
            [Variant {
                name: "Skaguay".into(),
                rule: "alias".into()
            }]
        );
        let st_paul = place_of(&c, "sn1");
        assert_eq!(
            st_paul.name, "St. Paul",
            "the lowest LCCN's spelling on a tie"
        );
        assert_eq!(
            st_paul.variants,
            [Variant {
                name: "Saint Paul".into(),
                rule: "spelling".into()
            }]
        );
        assert!(
            place_of(&c, "sn3").variants.is_empty(),
            "Chicago Ill. is Chicago"
        );
        assert!(place_of(&c, "sn10").variants.is_empty());
        assert_eq!(rep.aliased, 1);
        assert_eq!(c.places.len(), 6);
    }

    #[test]
    fn x_city_joins_x_only_when_close() {
        let yazoo = [32.855, -90.405];
        let (c, _) = catalog_of(
            vec![
                raw(
                    "sn1",
                    "A (Yazoo City, Miss.) 1900-1901",
                    &["yazoo city"],
                    &["mississippi"],
                    Some(yazoo),
                ),
                raw(
                    "sn2",
                    "B (Yazoo City, Miss.) 1900-1901",
                    &["yazoo city"],
                    &["mississippi"],
                    Some(yazoo),
                ),
                // 3 km away: the same town.
                raw(
                    "sn3",
                    "C (Yazoo, Miss.) 1900-1901",
                    &["yazoo"],
                    &["mississippi"],
                    Some([32.88, -90.41]),
                ),
                // 50 km apart: two towns.
                raw(
                    "sn4",
                    "D (Foo City, Iowa) 1900-1901",
                    &["foo city"],
                    &["iowa"],
                    Some([42.0, -93.0]),
                ),
                raw(
                    "sn5",
                    "E (Foo, Iowa) 1900-1901",
                    &["foo"],
                    &["iowa"],
                    Some([42.45, -93.0]),
                ),
                // Neither placed (state centroids): not joined.
                raw(
                    "sn6",
                    "F (Bar City, Ohio) 1900-1901",
                    &["bar city"],
                    &["ohio"],
                    None,
                ),
                raw("sn7", "G (Bar, Ohio) 1900-1901", &["bar"], &["ohio"], None),
            ],
            &Geo::default(),
        );
        let y = place_of(&c, "sn3");
        assert_eq!(y.id, place_of(&c, "sn1").id);
        // The name with more titles.
        assert_eq!(y.name, "Yazoo City");
        assert!(near(y, yazoo), "the median of the three points");
        // The catalog records the name it took in, and by which rule.
        assert_eq!(
            y.variants,
            [Variant {
                name: "Yazoo".into(),
                rule: "x_city".into()
            }]
        );
        assert_ne!(place_of(&c, "sn4").id, place_of(&c, "sn5").id);
        assert_ne!(place_of(&c, "sn6").id, place_of(&c, "sn7").id);
    }

    #[test]
    fn merged_places_keep_the_id_with_most_titles() {
        let titles = |cities: &[(&str, &str)]| -> BTreeMap<String, RawTitle> {
            cities
                .iter()
                .map(|(lccn, city)| {
                    let t = raw(
                        lccn,
                        &format!("Paper ({city}, Minn.) 1900-1901"),
                        &[&city.to_lowercase()],
                        &["minnesota"],
                        Some([44.95, -93.09]),
                    );
                    (t.lccn.clone(), t)
                })
                .collect()
        };
        // Before: "St. Paul" and "Saint Paul" were two places (as on the live
        // site, which keyed only by letters), and another place came later.
        let place = |id: &str, ordinal, name: &str| Place {
            id: id.into(),
            ordinal,
            name: name.into(),
            state: "MN".into(),
            lat: 44.95,
            lon: -93.09,
            precision: "city".into(),
            coordinates_from: None,
            variants: vec![],
        };
        let title = |lccn: &str, ordinal, place_id: &str| Title {
            lccn: lccn.into(),
            name: "Paper".into(),
            ordinal,
            place_id: place_id.into(),
            state: "MN".into(),
            languages: vec![],
            place_periods: vec![],
            extra: BTreeMap::new(),
        };
        let stored_places = vec![
            place("P00001", 1, "Saint Paul"),
            place("P00002", 2, "St. Paul"),
            place("P00003", 3, "Duluth"),
        ];
        let stored_titles = vec![
            title("sn1", 1, "P00001"),
            title("sn2", 2, "P00002"),
            title("sn3", 3, "P00002"),
            title("sn4", 4, "P00003"),
        ];
        let r = titles(&[
            ("sn1", "Saint Paul"),
            ("sn2", "St. Paul"),
            ("sn3", "St. Paul"),
            ("sn4", "Duluth"),
            ("sn5", "Winona"),
        ]);
        let (c, rep) = build(
            &r,
            stored_titles.clone(),
            stored_places.clone(),
            &[],
            &Geo::default(),
        )
        .unwrap();
        // The variant with more titles keeps its id; the other is retired
        // but stays in the catalog, so no new place takes its id.
        for lccn in ["sn1", "sn2", "sn3"] {
            assert_eq!(c.title(lccn).unwrap().place_id, "P00002");
        }
        assert_eq!(rep.retired, ["P00001"]);
        // It shows the same town as the place it was folded into.
        let (kept, folded) = (c.place("P00002").unwrap(), c.place("P00001").unwrap());
        assert_eq!(
            (&folded.name, folded.lat, folded.lon),
            (&kept.name, kept.lat, kept.lon)
        );
        assert_eq!(c.title("sn5").unwrap().place_id, "P00004");
        assert_eq!(c.title("sn4").unwrap().place_id, "P00003");
        // A second build changes nothing.
        let (c2, rep2) =
            build(&r, c.titles.clone(), c.places.clone(), &[], &Geo::default()).unwrap();
        assert_eq!((c2.titles, c2.places), (c.titles.clone(), c.places.clone()));
        assert!(rep2.retired.is_empty());

        // A tie goes to the lower ordinal.
        let r = titles(&[("sn1", "Saint Paul"), ("sn2", "St. Paul")]);
        let (c, rep) = build(
            &r,
            vec![title("sn1", 1, "P00002"), title("sn2", 2, "P00001")],
            stored_places[..2].to_vec(),
            &[],
            &Geo::default(),
        )
        .unwrap();
        assert_eq!(c.title("sn2").unwrap().place_id, "P00001");
        assert_eq!(rep.retired, ["P00002"]);
    }

    #[test]
    fn display_names() {
        let gaz = Gazetteer::parse("state,name,lat,lon\nMN,St. Paul,44.95,-93.09\n").unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        let (c, _) = catalog_of(
            vec![
                raw(
                    "sn1",
                    "A (New-York, N.Y.) 1800-1801",
                    &["new york"],
                    &["new york"],
                    Some([40.71, -74.0]),
                ),
                raw(
                    "sn2",
                    "B (Winston-Salem, N.C.) 1920-1921",
                    &["winston-salem"],
                    &["north carolina"],
                    Some([36.1, -80.24]),
                ),
                raw(
                    "sn3",
                    "C (Saint Paul, Minn.) 1900-1901",
                    &["saint paul"],
                    &["minnesota"],
                    Some([44.95, -93.09]),
                ),
                raw(
                    "sn4",
                    "D (M'arthur, Ohio) 1850-1851",
                    &["m'arthur"],
                    &["ohio"],
                    Some([39.25, -82.48]),
                ),
                raw(
                    "sn5",
                    "E (Rohwer Ark.) 1943-1945",
                    &["rohwer"],
                    &["arkansas"],
                    Some([33.77, -91.27]),
                ),
            ],
            &geo,
        );
        let name = |lccn| place_of(&c, lccn).name.clone();
        assert_eq!(name("sn1"), "New York");
        assert_eq!(name("sn2"), "Winston-Salem");
        // The gazetteer's spelling.
        assert_eq!(name("sn3"), "St. Paul");
        assert_eq!(name("sn4"), "McArthur");
        assert_eq!(name("sn5"), "Rohwer");

        // An override's name wins.
        let o = PlaceOverride {
            city: "Saint Paul".into(),
            state: "MN".into(),
            lat: 44.9,
            lon: -93.1,
            name: Some("Saint Paul".into()),
            added: "2026-10-06".into(),
            history: vec![],
            reason: "test".into(),
            reference: 1,
            source: "test".into(),
            updated: None,
            precision: "city".into(),
        };
        let r: BTreeMap<String, RawTitle> = [raw(
            "sn3",
            "C (Saint Paul, Minn.) 1900-1901",
            &["saint paul"],
            &["minnesota"],
            None,
        )]
        .into_iter()
        .map(|t| (t.lccn.clone(), t))
        .collect();
        let (c, rep) = build(&r, vec![], vec![], &[o], &geo).unwrap();
        let p = place_of(&c, "sn3");
        assert_eq!(
            (p.name.as_str(), p.lat, rep.from_override),
            ("Saint Paul", 44.9, 1)
        );
    }

    #[test]
    fn towns_that_key_alike_are_told_apart_by_spelling() {
        let gaz = Gazetteer::parse(
            "state,name,lat,lon\nAL,Lake View,33.28,-87.14\nAL,Lakeview,34.39,-85.98\nOH,Oakwood,39.72,-84.17\nOH,Oakwood,41.37,-81.5\n",
        )
        .unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        // No LoC point: the town spelled alike.
        let (c, rep) = catalog_of(
            vec![raw(
                "sn1",
                "A (Lake View, Ala.) 1900-1901",
                &["lake view"],
                &["alabama"],
                None,
            )],
            &geo,
        );
        let p = place_of(&c, "sn1");
        assert_eq!((p.name.as_str(), p.lat), ("Lake View", 33.28));
        assert_eq!(rep.from_gazetteer, 1);
        let (c, _) = catalog_of(
            vec![raw(
                "sn1",
                "A (Lakeview, Ala.) 1900-1901",
                &["lakeview"],
                &["alabama"],
                None,
            )],
            &geo,
        );
        assert_eq!(place_of(&c, "sn1").lat, 34.39);
        // A LoC point 130 km from the town spelled alike gives way to it.
        let (c, rep) = catalog_of(
            vec![raw(
                "sn1",
                "A (Lake View, Ala.) 1900-1901",
                &["lake view"],
                &["alabama"],
                Some([34.39, -85.98]),
            )],
            &geo,
        );
        assert_eq!(
            (place_of(&c, "sn1").lat, rep.gazetteer_over_loc),
            (33.28, 1)
        );

        // Ambiguous (two Oakwoods): no gazetteer point, and no replacement.
        let (c, rep) = catalog_of(
            vec![raw(
                "sn1",
                "A (Oakwood, Ohio) 1900-1901",
                &["oakwood"],
                &["ohio"],
                None,
            )],
            &geo,
        );
        assert_eq!(place_of(&c, "sn1").precision, "state");
        assert_eq!((rep.from_gazetteer, rep.state_centroid), (0, 1));
        let moved = raw(
            "sn1",
            "A (Oakwood, Ohio) 1900-1901",
            &["oakwood", "dayton"],
            &["ohio"],
            Some([39.76, -84.19]),
        );
        let (c, rep) = catalog_of(vec![moved], &geo);
        assert_eq!(
            (place_of(&c, "sn1").lat, rep.from_loc_multi_city),
            (39.76, 1)
        );
        let (c, rep) = catalog_of(
            vec![raw(
                "sn1",
                "A (Oakwood, Ohio) 1900-1901",
                &["oakwood"],
                &["ohio"],
                Some([40.5, -84.5]),
            )],
            &geo,
        );
        assert_eq!((place_of(&c, "sn1").lat, rep.gazetteer_over_loc), (40.5, 0));
        assert_eq!(rep.disagreements, 1, "still listed for review");
    }

    #[test]
    fn a_place_is_named_by_its_most_frequent_spelling() {
        let title = |lccn: &str, city: &str| {
            raw(
                lccn,
                &format!("Paper ({city}, Iowa) 1900-1901"),
                &[&city.to_lowercase()],
                &["iowa"],
                Some([43.0, -91.18]),
            )
        };
        let (c, _) = catalog_of(
            vec![
                title("sn1", "Mc Gregor"),
                title("sn2", "McGregor"),
                title("sn3", "McGregor"),
            ],
            &Geo::default(),
        );
        assert_eq!(place_of(&c, "sn1").name, "McGregor");
        // A tie: the lowest LCCN's.
        let (c, _) = catalog_of(
            vec![title("sn1", "Mc Gregor"), title("sn2", "McGregor")],
            &Geo::default(),
        );
        assert_eq!(place_of(&c, "sn2").name, "Mc Gregor");
    }

    #[test]
    fn towns_that_key_alike_are_separate_places() {
        let gaz = Gazetteer::parse(
            "state,name,lat,lon\nAL,Lake View,33.28,-87.14\nAL,Lakeview,34.39,-85.98\nNY,New York,40.71,-74.0\n",
        )
        .unwrap();
        let geo = Geo::new(gaz, &[]).unwrap();
        let titles = vec![
            raw(
                "sn1",
                "A (Lake View, Ala.) 1900-1901",
                &["lake view"],
                &["alabama"],
                None,
            ),
            raw(
                "sn2",
                "B (Lakeview, Ala.) 1900-1901",
                &["lakeview"],
                &["alabama"],
                None,
            ),
            raw(
                "sn3",
                "C (Lake View, Ala.) 1900-1901",
                &["lake view"],
                &["alabama"],
                None,
            ),
            // "Lake View City" is the Lake View next to it.
            raw(
                "sn4",
                "D (Lake View City, Ala.) 1900-1901",
                &["lake view city"],
                &["alabama"],
                Some([33.285, -87.14]),
            ),
            raw(
                "sn5",
                "E (New-York, N.Y.) 1800-1801",
                &["new york"],
                &["new york"],
                None,
            ),
            raw(
                "sn6",
                "F (New York, N.Y.) 1900-1901",
                &["new york"],
                &["new york"],
                None,
            ),
        ];
        let (c, _) = catalog_of(titles.clone(), &geo);
        let (a, b) = (place_of(&c, "sn1"), place_of(&c, "sn2"));
        assert_ne!(a.id, b.id);
        assert_eq!(a.name, "Lake View");
        assert!(near(a, [33.28, -87.14]), "{a:?}");
        assert_eq!((b.name.as_str(), b.lat), ("Lakeview", 34.39));
        assert_eq!(place_of(&c, "sn3").id, a.id);
        assert_eq!(place_of(&c, "sn4").id, a.id, "the X City rule");
        // Spelling variants of one town still merge.
        let ny = place_of(&c, "sn5");
        assert_eq!(place_of(&c, "sn6").id, ny.id);
        assert_eq!(ny.name, "New York");

        // A catalog that had both in one place: Lake View, whose name the
        // place has, keeps the id; Lakeview gets a new one.
        let place = Place {
            id: "P00001".into(),
            ordinal: 1,
            name: "Lake View".into(),
            state: "AL".into(),
            lat: 33.28,
            lon: -87.14,
            precision: "city".into(),
            coordinates_from: None,
            variants: vec![],
        };
        let title = |lccn: &str, ordinal| Title {
            lccn: lccn.into(),
            name: "Paper".into(),
            ordinal,
            place_id: "P00001".into(),
            state: "AL".into(),
            languages: vec![],
            place_periods: vec![],
            extra: BTreeMap::new(),
        };
        let r: BTreeMap<String, RawTitle> = titles[..2]
            .iter()
            .map(|t| (t.lccn.clone(), t.clone()))
            .collect();
        let (c, rep) = build(
            &r,
            vec![title("sn1", 1), title("sn2", 2)],
            vec![place],
            &[],
            &geo,
        )
        .unwrap();
        assert_eq!(c.title("sn1").unwrap().place_id, "P00001");
        assert_eq!(c.title("sn2").unwrap().place_id, "P00002");
        assert_eq!((rep.new_places, rep.retired.len()), (1, 0));
        // And a rebuild changes nothing.
        let (c2, _) = build(&r, c.titles.clone(), c.places.clone(), &[], &geo).unwrap();
        assert_eq!((c2.titles, c2.places), (c.titles.clone(), c.places.clone()));
    }
}
