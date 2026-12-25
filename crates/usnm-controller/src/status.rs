//! BOINC's own count of unsent and running jobs, from `server_status.php?xml=1`.
//!
//! The same rules as `parse_server_status` in `boinc/scripts/batch_scheduler.py`, for as long as
//! both read the page: a page that breaks one is refused whole, so a half-written page never
//! looks like an empty queue.

use std::collections::BTreeMap;
use std::time::Duration;

use anyhow::{bail, ensure, Context};
use quick_xml::events::Event;

const MAX_BYTES: usize = 1024 * 1024;
const MAX_COUNT: u64 = 10_000_000;
const MAX_APPS: usize = 100;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AppCounts {
    pub unsent: u64,
    pub in_progress: u64,
}

pub type Apps = BTreeMap<String, AppCounts>;

/// Reads the page over HTTPS. Redirects are refused: the counts come from the configured host.
#[derive(Clone, Debug)]
pub struct StatusPage {
    url: String,
    http: reqwest::Client,
}

impl StatusPage {
    pub fn new(url: &str) -> anyhow::Result<Self> {
        Ok(Self {
            url: url.to_owned(),
            http: reqwest::Client::builder()
                .timeout(Duration::from_secs(15))
                .redirect(reqwest::redirect::Policy::none())
                .user_agent("usnm-controller")
                .build()?,
        })
    }

    pub async fn read(&self) -> anyhow::Result<Apps> {
        let mut response = self
            .http
            .get(&self.url)
            .send()
            .await
            .context("asking for the server status")?;
        ensure!(
            response.status() == reqwest::StatusCode::OK,
            "the server status answered {}",
            response.status()
        );
        let mut body = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .context("reading the server status")?
        {
            ensure!(
                body.len() + chunk.len() <= MAX_BYTES,
                "oversized server status"
            );
            body.extend_from_slice(&chunk);
        }
        parse(std::str::from_utf8(&body).context("the server status is not UTF-8")?)
    }
}

#[derive(Default)]
struct App {
    name: Option<String>,
    unsent: Option<String>,
    in_progress: Option<String>,
}

fn valid_name(name: &str) -> bool {
    (1..=80).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn count(app: &str, tag: &str, text: Option<String>) -> anyhow::Result<u64> {
    let text = text.with_context(|| format!("{app}: no <{tag}>"))?;
    ensure!(
        !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()),
        "{app}: <{tag}> is not a count"
    );
    let n: u64 = text
        .parse()
        .with_context(|| format!("{app}: <{tag}> is out of range"))?;
    ensure!(n <= MAX_COUNT, "{app}: <{tag}> is out of range");
    Ok(n)
}

/// The counts of every app on the page.
pub fn parse(xml: &str) -> anyhow::Result<Apps> {
    ensure!(xml.len() <= MAX_BYTES, "oversized server status");
    let mut reader = quick_xml::Reader::from_str(xml.trim());
    let mut path: Vec<String> = Vec::new();
    let mut rooted = false;
    let mut apps = Apps::new();
    let mut app: Option<App> = None;
    let in_app = |path: &[String]| {
        matches!(path, [root, .., list, item]
            if root == "server_status" && list == "tasks_by_app" && item == "app")
    };
    loop {
        match reader.read_event().context("invalid server status XML")? {
            Event::DocType(_) => bail!("the server status has a document type"),
            Event::Start(tag) => {
                let name = tag.name();
                let name = AsRef::<str>::as_ref(&name).to_owned();
                if path.is_empty() {
                    ensure!(
                        !rooted && name == "server_status",
                        "not a server status page"
                    );
                    rooted = true;
                }
                if app.is_some() && in_app(&path) {
                    // The first of a repeated field counts, as in the Python reader; an empty
                    // field stays an empty string, which is no count.
                    if let Some(field) = app.as_mut().and_then(|a| a.field(&name)) {
                        field.get_or_insert_with(String::new);
                    }
                }
                path.push(name);
                if in_app(&path) {
                    app = Some(App::default());
                }
            }
            Event::Empty(tag) => {
                let name = tag.name();
                ensure!(
                    !path.is_empty() || AsRef::<str>::as_ref(&name) == "server_status",
                    "not a server status page"
                );
                rooted = true;
            }
            Event::Text(text) => {
                if let ([parent @ .., tag], Some(app)) = (path.as_slice(), app.as_mut()) {
                    if in_app(parent) {
                        if let Some(field) = app.field(tag) {
                            field
                                .get_or_insert_with(String::new)
                                .push_str(&text.into_inner());
                        }
                    }
                }
            }
            Event::End(_) => {
                if in_app(&path) {
                    let done = app.take().unwrap_or_default();
                    let name = done.name.unwrap_or_default();
                    ensure!(
                        valid_name(&name) && !apps.contains_key(&name),
                        "invalid or repeated app in the server status"
                    );
                    let counts = AppCounts {
                        unsent: count(&name, "unsent", done.unsent)?,
                        in_progress: count(&name, "in_progress", done.in_progress)?,
                    };
                    apps.insert(name, counts);
                    ensure!(apps.len() <= MAX_APPS, "too many apps in the server status");
                }
                path.pop();
            }
            Event::Eof => break,
            _ => {}
        }
    }
    ensure!(rooted && path.is_empty(), "the server status is cut short");
    Ok(apps)
}

impl App {
    fn field(&mut self, tag: &str) -> Option<&mut Option<String>> {
        match tag {
            "name" => Some(&mut self.name),
            "unsent" => Some(&mut self.unsent),
            "in_progress" => Some(&mut self.in_progress),
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn page(apps: &str) -> String {
        format!(
            "<?xml version=\"1.0\" encoding=\"ISO-8859-1\" ?>\n<server_status>\n\
             <daemon_status><daemon><command>feeder</command><status>running</status></daemon></daemon_status>\n\
             <database_file_states><results_ready_to_send>7</results_ready_to_send>\n\
             <tasks_by_app>{apps}</tasks_by_app></database_file_states></server_status>"
        )
    }

    fn app(name: &str, unsent: &str, running: &str) -> String {
        format!("<app>\n   <id>1</id>\n   <name>{name}</name>\n   <unsent>{unsent}</unsent>\n   <in_progress>{running}</in_progress>\n   <avg_runtime>0.08</avg_runtime>\n</app>\n")
    }

    #[test]
    fn reads_each_apps_counts() {
        let apps = parse(&page(
            &(app("usnm_ocr", "140", "2348") + &app("usnm_ocr_native", "0", "3")),
        ))
        .unwrap();
        assert_eq!(apps.len(), 2);
        assert_eq!(
            apps["usnm_ocr"],
            AppCounts {
                unsent: 140,
                in_progress: 2348
            }
        );
        assert_eq!(apps["usnm_ocr_native"].unsent, 0);
        assert!(parse(&page("")).unwrap().is_empty());
    }

    #[test]
    fn refuses_a_page_it_cannot_trust() {
        let good = page(&app("usnm_ocr", "1", "2"));
        for bad in [
            String::new(),
            "<html></html>".into(),
            "Down for maintenance".into(),
            good[..good.len() - 40].to_owned(),
            good.replace("<server_status>", "<!DOCTYPE x><server_status>"),
            page(&app("usnm_ocr", "", "2")),
            page(&app("usnm_ocr", "-1", "2")),
            page(&app("usnm_ocr", "1.5", "2")),
            page(&app("usnm_ocr", "10000001", "2")),
            page(&app("usnm ocr", "1", "2")),
            page(&(app("a", "1", "2") + &app("a", "1", "2"))),
            page("<app><name>usnm_ocr</name><unsent>1</unsent></app>"),
        ] {
            assert!(parse(&bad).is_err(), "accepted {bad:?}");
        }
    }
}
