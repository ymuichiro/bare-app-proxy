use crate::{
    auth::SESSION_COOKIE,
    error::{ApiError, ApiResult},
};
use http::{HeaderMap, Method};
use percent_encoding::percent_decode_str;
use std::{
    collections::BTreeMap,
    net::{IpAddr, Ipv6Addr},
};

/// Request-boundary types. Internal modules do not re-parse these values.
#[derive(Clone, Debug)]
pub struct FileId(String);
impl FileId {
    pub fn parse(value: &str) -> ApiResult<Self> {
        if value.is_empty()
            || value.len() > 128
            || !value
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
        {
            return Err(ApiError::new(400, "invalid_file_id"));
        }
        Ok(Self(value.to_owned()))
    }
    pub fn as_str(&self) -> &str {
        &self.0
    }
}
#[derive(Clone)]
pub struct ByteRange {
    header: String,
    suffix_length: Option<u64>,
}
impl ByteRange {
    pub fn parse(value: &str) -> ApiResult<Self> {
        let invalid = || ApiError::new(400, "invalid_range");
        let range = value.strip_prefix("bytes=").ok_or_else(invalid)?;
        if range.contains(',') || range.len() > 42 {
            return Err(invalid());
        }
        let (a, b) = range.split_once('-').ok_or_else(invalid)?;
        let integer = |v: &str| -> ApiResult<u64> {
            if v.is_empty() || !v.bytes().all(|c| c.is_ascii_digit()) {
                return Err(invalid());
            }
            v.parse().map_err(|_| invalid())
        };
        let suffix_length = match (a.is_empty(), b.is_empty()) {
            (true, true) => return Err(invalid()),
            (true, false) => {
                let length = integer(b)?;
                if length == 0 {
                    return Err(invalid());
                }
                Some(length)
            }
            (false, true) => {
                integer(a)?;
                None
            }
            (false, false) => {
                if integer(a)? > integer(b)? {
                    return Err(invalid());
                }
                None
            }
        };
        Ok(Self {
            header: value.to_owned(),
            suffix_length,
        })
    }
    pub fn as_str(&self) -> &str {
        &self.header
    }
    pub fn suffix_length(&self) -> Option<u64> {
        self.suffix_length
    }
    pub fn tail_of(object_length: u64, suffix_length: u64) -> Option<Self> {
        let end = object_length.checked_sub(1)?;
        let start = object_length.saturating_sub(suffix_length);
        Some(Self {
            header: format!("bytes={start}-{end}"),
            suffix_length: None,
        })
    }
}
#[derive(Clone)]
pub struct Incoming {
    pub method: Method,
    pub path: String,
    pub cookies: BTreeMap<String, String>,
    pub content_length: Option<u64>,
    pub origin: Option<String>,
    pub fetch_site: Option<String>,
    pub csrf: Option<String>,
    pub websocket: bool,
}
impl Incoming {
    pub fn parse(
        method: &Method,
        path: &str,
        headers: &HeaderMap,
        max_bytes: usize,
    ) -> ApiResult<Self> {
        let count: usize = headers
            .iter()
            .map(|(k, v)| k.as_str().len() + v.as_bytes().len() + 4)
            .sum();
        if count > max_bytes || headers.len() > 128 || path.len() > 4096 {
            return Err(ApiError::new(431, "headers_too_large"));
        }
        let path = canonical_path(path)?;
        let content_length = one(headers, "content-length")?
            .map(|s| {
                if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(ApiError::new(400, "invalid_content_length"));
                }
                s.parse::<u64>()
                    .map_err(|_| ApiError::new(400, "invalid_content_length"))
            })
            .transpose()?;
        if content_length.is_some() && headers.contains_key("transfer-encoding") {
            return Err(ApiError::new(400, "ambiguous_framing"));
        }
        let mut cookies = BTreeMap::new();
        for raw in headers.get_all("cookie") {
            let raw = raw
                .to_str()
                .map_err(|_| ApiError::new(400, "invalid_cookie"))?;
            for part in raw.split(';').filter(|v| !v.trim().is_empty()) {
                let cookie = cookie::Cookie::parse(part.trim())
                    .map_err(|_| ApiError::new(400, "invalid_cookie"))?;
                if cookies
                    .insert(cookie.name().to_owned(), cookie.value().to_owned())
                    .is_some()
                {
                    return Err(ApiError::new(400, "duplicate_cookie"));
                }
            }
        }
        if cookies.get(SESSION_COOKIE).is_some_and(|v| v.len() > 4096) {
            return Err(ApiError::new(400, "session_cookie_too_large"));
        }
        let upgrade = one(headers, "upgrade")?;
        let websocket = upgrade
            .as_deref()
            .is_some_and(|v| v.eq_ignore_ascii_case("websocket"));
        Ok(Self {
            method: method.clone(),
            path,
            cookies,
            content_length,
            origin: one(headers, "origin")?,
            fetch_site: one(headers, "sec-fetch-site")?,
            csrf: one(headers, "x-csrf-token")?,
            websocket,
        })
    }
    pub fn unsafe_method(&self) -> bool {
        !matches!(self.method, Method::GET | Method::HEAD | Method::OPTIONS)
    }
    pub fn check_origin(&self, expected: &str) -> ApiResult<()> {
        if self.origin.as_deref() != Some(expected)
            || self
                .fetch_site
                .as_deref()
                .is_some_and(|s| s != "same-origin" && s != "none")
        {
            return Err(ApiError::new(403, "origin_denied"));
        }
        Ok(())
    }
}
pub fn login_client_addr(
    headers: &HeaderMap,
    peer: Option<IpAddr>,
    trust_forwarded_for: bool,
) -> ApiResult<IpAddr> {
    let invalid = || ApiError::new(400, "invalid_client_address");
    let ip = if trust_forwarded_for {
        // The closest ingress must append the address it observed as the last entry.
        one(headers, "x-forwarded-for")?
            .and_then(|chain| chain.rsplit(',').next()?.trim().parse::<IpAddr>().ok())
            .ok_or_else(invalid)?
    } else {
        peer.ok_or_else(invalid)?
    };
    Ok(match ip.to_canonical() {
        IpAddr::V6(ip) => IpAddr::V6(Ipv6Addr::from_bits(ip.to_bits() & (u128::MAX << 64))),
        ip => ip,
    })
}

pub fn one(headers: &HeaderMap, name: &str) -> ApiResult<Option<String>> {
    let mut values = headers.get_all(name).iter();
    let result = values
        .next()
        .map(|v| v.to_str().map(str::to_owned))
        .transpose()
        .map_err(|_| ApiError::new(400, "invalid_header"))?;
    if values.next().is_some() {
        return Err(ApiError::new(400, "duplicate_header"));
    }
    Ok(result)
}
pub fn canonical_path(raw: &str) -> ApiResult<String> {
    let invalid = || ApiError::new(400, "invalid_path");
    if !raw.starts_with('/') || raw.starts_with("//") {
        return Err(invalid());
    }
    let bytes = raw.as_bytes();
    for (index, byte) in bytes.iter().enumerate() {
        if *byte == b'%'
            && (index + 2 >= bytes.len()
                || !bytes[index + 1].is_ascii_hexdigit()
                || !bytes[index + 2].is_ascii_hexdigit())
        {
            return Err(invalid());
        }
    }
    let lower = raw.to_ascii_lowercase();
    if lower.contains("%2f") || lower.contains("%5c") || lower.contains("%25") {
        return Err(invalid());
    }
    let path = percent_decode_str(raw)
        .decode_utf8()
        .map_err(|_| invalid())?
        .into_owned();
    if path
        .chars()
        .any(|c| c == '\\' || c == '\0' || c.is_control())
        || path.split('/').any(|s| s == "." || s == "..")
    {
        return Err(invalid());
    }
    Ok(path)
}
pub fn is_spa_path(path: &str, spa_prefixes: &[String]) -> bool {
    spa_prefixes
        .iter()
        .any(|prefix| path.starts_with(prefix) || path == prefix.trim_end_matches('/'))
}

pub fn return_path(value: &str, spa_prefixes: &[String]) -> ApiResult<String> {
    let path = canonical_path(value)?;
    if path.contains('?') || path.contains('#') || !is_spa_path(&path, spa_prefixes) {
        return Err(ApiError::new(400, "invalid_return_path"));
    }
    Ok(path)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn login_addresses_are_bound_to_the_configured_source() {
        let mut headers = HeaderMap::new();
        let socket = "192.0.2.10".parse().unwrap();
        let client = "192.0.2.20".parse::<IpAddr>().unwrap();
        headers.insert(
            "x-forwarded-for",
            "192.0.2.25, ::ffff:192.0.2.20".parse().unwrap(),
        );
        assert_eq!(
            login_client_addr(&headers, Some(socket), false).unwrap(),
            socket
        );
        assert_eq!(
            login_client_addr(&headers, Some(socket), true).unwrap(),
            client
        );

        headers.append("x-forwarded-for", "192.0.2.20".parse().unwrap());
        assert!(login_client_addr(&headers, Some(socket), true).is_err());
        headers.remove("x-forwarded-for");
        assert!(login_client_addr(&headers, Some(socket), true).is_err());

        headers.insert("x-forwarded-for", "2001:db8:42:1::1234".parse().unwrap());
        assert_eq!(
            login_client_addr(&headers, Some(socket), true).unwrap(),
            "2001:db8:42:1::".parse::<IpAddr>().unwrap()
        );
    }

    #[test]
    fn paths_are_checked_once() {
        for p in [
            "/../a",
            "/%2e%2e/a",
            "/a%2fb",
            "/a%252fb",
            "/a\\b",
            "//evil",
            "/a%00",
            "/a%",
            "/a%zz",
        ] {
            assert!(canonical_path(p).is_err(), "{p}");
        }
        assert_eq!(canonical_path("/api/a%20b").unwrap(), "/api/a b");
    }
    #[test]
    fn file_id_boundaries() {
        assert!(FileId::parse("abc_-ABC123").is_ok());
        for v in ["", "../x", "a/b", "a.b", "a%20b"] {
            assert!(FileId::parse(v).is_err());
        }
        assert!(FileId::parse(&"a".repeat(129)).is_err());
    }
    #[test]
    fn suffix_resolves_against_object_length() {
        let suffix = ByteRange::parse("bytes=-5")
            .unwrap()
            .suffix_length()
            .unwrap();
        assert_eq!(
            ByteRange::tail_of(64, suffix).unwrap().as_str(),
            "bytes=59-63"
        );
        assert_eq!(ByteRange::tail_of(3, suffix).unwrap().as_str(), "bytes=0-2");
        assert!(ByteRange::tail_of(0, suffix).is_none());
        assert_eq!(
            ByteRange::tail_of(u64::MAX, u64::MAX).unwrap().as_str(),
            format!("bytes=0-{}", u64::MAX - 1)
        );
    }
    #[test]
    fn ranges() {
        for v in ["bytes=0-0", "bytes=5-", "bytes=-12"] {
            assert!(ByteRange::parse(v).is_ok());
        }
        for v in [
            "bytes=-0",
            "bytes=8-2",
            "bytes=0-1,5-8",
            "bytes=-",
            "bytes=1--2",
        ] {
            assert!(ByteRange::parse(v).is_err());
        }
    }
}
