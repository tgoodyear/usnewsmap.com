//! `v` validation and cache headers (06 §6.5).
//!
//! - `v` equals the serving version → cacheable for a day, with an ETag.
//! - `v` missing → served, cacheable for 5 minutes, `Content-Location` names the versioned URL.
//! - `v` differs → 307 to the same canonical query at the serving version, `no-store`.

use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use sha2::{Digest, Sha256};

pub enum Pinning {
    Current,
    Unversioned,
}

/// Returns `Err(redirect)` when the client asked for a different version.
pub fn check(
    requested: Option<&str>,
    serving: &str,
    path: &str,
    canonical: &str,
) -> Result<Pinning, Box<Response>> {
    match requested {
        None => Ok(Pinning::Unversioned),
        Some(v) if v == serving => Ok(Pinning::Current),
        Some(_) => {
            let location = format!("{path}?{}", with_version(canonical, serving));
            let mut resp = StatusCode::TEMPORARY_REDIRECT.into_response();
            let h = resp.headers_mut();
            h.insert(
                header::LOCATION,
                HeaderValue::from_str(&location).expect("ascii url"),
            );
            h.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            Err(Box::new(resp))
        }
    }
}

pub fn with_version(canonical: &str, version: &str) -> String {
    let mut s = form_urlencoded::Serializer::new(canonical.to_owned());
    s.append_pair("v", version);
    s.finish()
}

pub fn cache_headers(
    pinning: &Pinning,
    serving: &str,
    path: &str,
    canonical: &str,
    body: &[u8],
) -> HeaderMap {
    let mut h = HeaderMap::new();
    match pinning {
        Pinning::Current => {
            h.insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=86400"),
            );
            let digest = Sha256::digest(body);
            let tag = format!(
                "\"{serving}:{:x}\"",
                u64::from_be_bytes(digest[..8].try_into().expect("8 bytes"))
            );
            if let Ok(v) = HeaderValue::from_str(&tag) {
                h.insert(header::ETAG, v);
            }
        }
        Pinning::Unversioned => {
            h.insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=300"),
            );
            let loc = format!("{path}?{}", with_version(canonical, serving));
            if let Ok(v) = HeaderValue::from_str(&loc) {
                h.insert(header::CONTENT_LOCATION, v);
            }
        }
    }
    h
}

#[cfg(test)]
mod tests {
    use super::*;

    fn header(h: &HeaderMap, name: header::HeaderName) -> Option<&str> {
        h.get(name).and_then(|v| v.to_str().ok())
    }

    #[test]
    fn a_request_without_v_is_unversioned() {
        assert!(matches!(
            check(None, "pages-v2", "/v1/hits", "q=gold"),
            Ok(Pinning::Unversioned)
        ));
    }

    #[test]
    fn a_matching_v_is_current() {
        assert!(matches!(
            check(Some("pages-v2"), "pages-v2", "/v1/hits", "q=gold"),
            Ok(Pinning::Current)
        ));
    }

    #[test]
    fn a_different_v_redirects_to_the_serving_version_without_caching() {
        let Err(resp) = check(Some("pages-v1"), "pages-v2", "/v1/hits", "q=gold&state=GA") else {
            panic!("a stale version must redirect");
        };
        assert_eq!(resp.status(), StatusCode::TEMPORARY_REDIRECT);
        assert_eq!(
            header(resp.headers(), header::LOCATION),
            Some("/v1/hits?q=gold&state=GA&v=pages-v2")
        );
        assert_eq!(
            header(resp.headers(), header::CACHE_CONTROL),
            Some("no-store")
        );
    }

    #[test]
    fn an_empty_v_is_a_version_that_differs() {
        // `v=` names no version: it is redirected, not treated as absent.
        let Err(resp) = check(Some(""), "pages-v2", "/v1/meta", "") else {
            panic!("an empty version must redirect");
        };
        assert_eq!(
            header(resp.headers(), header::LOCATION),
            Some("/v1/meta?v=pages-v2")
        );
    }

    #[test]
    fn version_comparison_is_exact() {
        assert!(check(Some("Pages-V2"), "pages-v2", "/p", "").is_err());
        assert!(check(Some("pages-v2 "), "pages-v2", "/p", "").is_err());
    }

    #[test]
    fn with_version_appends_to_a_canonical_query() {
        assert_eq!(with_version("q=gold", "pages-v2"), "q=gold&v=pages-v2");
    }

    #[test]
    fn with_version_on_an_empty_query_has_no_leading_separator() {
        assert_eq!(with_version("", "pages-v2"), "v=pages-v2");
    }

    #[test]
    fn with_version_encodes_the_version() {
        assert_eq!(with_version("q=a", "v 1&x=2"), "q=a&v=v+1%26x%3D2");
    }

    #[test]
    fn a_current_response_is_cacheable_for_a_day_with_an_etag() {
        let h = cache_headers(&Pinning::Current, "v1", "/v1/hits", "q=a", b"");
        assert_eq!(
            header(&h, header::CACHE_CONTROL),
            Some("public, max-age=86400")
        );
        // The first eight bytes of the SHA-256 of an empty body.
        assert_eq!(header(&h, header::ETAG), Some("\"v1:e3b0c44298fc1c14\""));
        assert!(h.get(header::CONTENT_LOCATION).is_none());
    }

    #[test]
    fn the_etag_follows_the_body_and_the_version() {
        let tag = |version: &str, body: &[u8]| {
            let h = cache_headers(&Pinning::Current, version, "/p", "", body);
            header(&h, header::ETAG).map(str::to_owned)
        };
        assert_eq!(tag("v1", b"one"), tag("v1", b"one"));
        assert_ne!(tag("v1", b"one"), tag("v1", b"two"));
        assert_ne!(tag("v1", b"one"), tag("v2", b"one"));
    }

    #[test]
    fn an_unversioned_response_is_cacheable_briefly_and_names_its_versioned_url() {
        let h = cache_headers(&Pinning::Unversioned, "v1", "/v1/hits", "q=a", b"body");
        assert_eq!(
            header(&h, header::CACHE_CONTROL),
            Some("public, max-age=300")
        );
        assert_eq!(
            header(&h, header::CONTENT_LOCATION),
            Some("/v1/hits?q=a&v=v1")
        );
        assert!(h.get(header::ETAG).is_none());
    }

    #[test]
    fn a_version_that_cannot_be_an_etag_still_gets_cache_control() {
        let h = cache_headers(&Pinning::Current, "bad\nversion", "/p", "", b"x");
        assert_eq!(
            header(&h, header::CACHE_CONTROL),
            Some("public, max-age=86400")
        );
        assert!(h.get(header::ETAG).is_none());
    }
}
