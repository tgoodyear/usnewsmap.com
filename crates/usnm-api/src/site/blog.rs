//! The blog's pages: `/blog`, and `/blog/<slug>` for each post in
//! `web/src/blog/posts.json`, the list the web app renders from
//! (`web/src/blog/posts.ts`). A post's text is in the app; here are only its
//! path, title, description and link preview image, for the status code and the
//! page's head.

use std::sync::LazyLock;

use serde::Deserialize;

const POSTS_JSON: &str = include_str!("../../../../web/src/blog/posts.json");

/// One entry of the posts file. Unknown fields are an error, so this
/// module's tests fail on an entry the web app's `Post` wouldn't have.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub(super) struct Post {
    /// The day it was published, `YYYY-MM-DD`. The web app shows it; here only
    /// the tests read it.
    #[cfg_attr(not(test), allow(dead_code))]
    pub(super) date: String,
    pub(super) description: String,
    /// The heading on the page, where it is longer than `title`. Only the web
    /// app shows it; the page's head has `title`.
    #[serde(default)]
    #[cfg_attr(not(test), allow(dead_code))]
    pub(super) headline: Option<String>,
    /// Describes the post's own link preview image, where it has one
    /// (`image_path`). A post without it has the site's.
    #[serde(default)]
    pub(super) image_alt: Option<String>,
    pub(super) slug: String,
    pub(super) title: String,
}

impl Post {
    /// The path of the image `image_alt` describes, a file in `web/public`.
    pub(super) fn image_path(&self) -> String {
        format!("/blog-images/{}.png", self.slug)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Posts {
    posts: Vec<Post>,
}

static POSTS: LazyLock<Vec<Post>> = LazyLock::new(|| {
    serde_json::from_str::<Posts>(POSTS_JSON)
        .map(|file| file.posts)
        .unwrap_or_else(|e| {
            // Checked by this module's tests; never block serving over it.
            tracing::error!(error = %e, "web/src/blog/posts.json is unreadable; the blog has no posts");
            Vec::new()
        })
});

/// Whether `path` is the list of posts, with or without a trailing slash.
pub(super) fn is_index(path: &str) -> bool {
    path.trim_end_matches('/') == "/blog"
}

/// The blog's canonical paths, for the sitemap: `/blog`, then each post's
/// `/blog/<slug>` in the order of the posts file.
pub(super) fn paths() -> impl Iterator<Item = String> {
    std::iter::once("/blog".to_owned())
        .chain(POSTS.iter().map(|post| format!("/blog/{}", post.slug)))
}

/// The post at `/blog/<slug>`, with or without a trailing slash.
pub(super) fn for_path(path: &str) -> Option<&'static Post> {
    let slug = path.strip_prefix("/blog/")?;
    let slug = slug.strip_suffix('/').unwrap_or(slug);
    POSTS.iter().find(|post| post.slug == slug)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_posts_file_parses_and_names_each_post_once() {
        let file: Posts = serde_json::from_str(POSTS_JSON)
            .unwrap_or_else(|e| panic!("web/src/blog/posts.json: {e}"));
        assert!(!file.posts.is_empty());
        let mut slugs = std::collections::BTreeSet::new();
        for post in &file.posts {
            assert!(slugs.insert(&post.slug), "{} is listed twice", post.slug);
            assert!(
                chrono::NaiveDate::parse_from_str(&post.date, "%Y-%m-%d").is_ok(),
                "{}",
                post.date
            );
            // The slug starts with the date and is one plain path segment.
            assert!(post.slug.starts_with(&post.date), "{}", post.slug);
            assert!(
                post.slug
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-'),
                "{}",
                post.slug
            );
            // With " · US News Map" the title stays within a search result's.
            assert!(
                (16..=46).contains(&post.title.chars().count()),
                "{}",
                post.title
            );
            if let Some(headline) = &post.headline {
                assert!(
                    headline.chars().count() > post.title.chars().count(),
                    "{headline}"
                );
            }
            // The preview image is there, at the size `index.html` states.
            let image = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("../../web/public")
                .join(&post.image_path()[1..]);
            assert_eq!(post.image_alt.is_some(), image.exists(), "{}", post.slug);
            if let Some(alt) = &post.image_alt {
                assert!(!alt.trim().is_empty(), "{}", post.slug);
                let png = std::fs::read(&image).unwrap();
                assert!(png.starts_with(b"\x89PNG\r\n\x1a\n"), "{}", post.slug);
                assert_eq!(&png[16..24], [0, 0, 4, 176, 0, 0, 2, 118], "{}", post.slug);
            }
            assert!(
                (110..=160).contains(&post.description.chars().count()),
                "{}",
                post.description
            );
        }
    }

    #[test]
    fn posts_are_found_by_path() {
        let post = &POSTS[0];
        for path in [
            format!("/blog/{}", post.slug),
            format!("/blog/{}/", post.slug),
        ] {
            assert_eq!(for_path(&path).map(|p| &p.slug), Some(&post.slug));
        }
        for path in ["/blog", "/blog/", "/blog/no-such-post", "/blog//", "/blogs"] {
            assert!(for_path(path).is_none(), "{path}");
        }
        assert!(is_index("/blog") && is_index("/blog/"));
        assert!(!is_index("/blog/x") && !is_index("/blogs"));
    }

    #[test]
    fn paths_are_the_index_then_each_post() {
        let paths: Vec<_> = paths().collect();
        assert_eq!(paths.len(), POSTS.len() + 1);
        assert_eq!(paths[0], "/blog");
        assert!(is_index(&paths[0]));
        for (path, post) in paths[1..].iter().zip(POSTS.iter()) {
            assert_eq!(for_path(path).map(|p| &p.slug), Some(&post.slug));
        }
    }
}
