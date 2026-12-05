use crate::{auth::SESSION_COOKIE, config::Route, input::Incoming};
use http::{HeaderMap, HeaderValue};
use pingora::http::{RequestHeader, ResponseHeader};

fn reserved(name: &str) -> bool {
    name.starts_with("x-authenticated-")
        || name.starts_with("x-storage-")
        || name.starts_with("x-bap-")
        || matches!(
            name,
            "x-csrf-token"
                | "x-request-id"
                | "forwarded"
                | "x-forwarded-for"
                | "x-forwarded-host"
                | "x-forwarded-proto"
                | "proxy-authorization"
        )
}
fn reserved_names(headers: &HeaderMap) -> Vec<String> {
    headers
        .keys()
        .filter(|n| reserved(n.as_str()))
        .map(ToString::to_string)
        .collect()
}
pub fn strip_reserved_request(headers: &mut RequestHeader) {
    let names = reserved_names(&headers.headers);
    for name in names {
        headers.remove_header(name.as_str());
    }
}
pub fn backend_request_headers(
    headers: &mut RequestHeader,
    incoming: &Incoming,
    route: &Route,
    principal: Option<&str>,
    request_id: &str,
    service_secret: &str,
    public_origin: &url::Url,
) -> pingora::Result<()> {
    headers.remove_header("cookie");
    if !route.forward_authorization {
        headers.remove_header("authorization");
    }
    let cookies: Vec<_> = route
        .forward_cookies
        .iter()
        .filter_map(|n| incoming.cookies.get(n).map(|v| format!("{n}={v}")))
        .collect();
    if !cookies.is_empty() {
        headers.insert_header("cookie", cookies.join("; "))?;
    }
    if let Some(id) = principal {
        headers.insert_header("x-authenticated-user", id)?;
    }
    headers.insert_header("x-request-id", request_id)?;
    headers.insert_header("x-bap-service-token", service_secret)?;
    headers.insert_header("x-forwarded-proto", "https")?;
    headers.insert_header("x-forwarded-host", public_origin.authority())?;
    Ok(())
}
pub fn filter_response_header(headers: &mut ResponseHeader) -> pingora::Result<()> {
    let cookies: Vec<HeaderValue> = headers
        .headers
        .get_all("set-cookie")
        .iter()
        .filter(|v| {
            v.to_str()
                .ok()
                .and_then(|s| cookie::Cookie::parse(s).ok())
                .is_some_and(|c| c.name() != SESSION_COOKIE && !c.name().starts_with("__Host-bap-"))
        })
        .cloned()
        .collect();
    let names: Vec<String> = reserved_names(&headers.headers);
    headers.remove_header("set-cookie");
    for cookie in cookies {
        headers.append_header("set-cookie", cookie)?;
    }
    for name in names {
        headers.remove_header(name.as_str());
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn untrusted_identity_is_removed_including_duplicates() {
        let mut request: RequestHeader = RequestHeader::build("GET", b"/", None).unwrap();
        request
            .append_header("x-authenticated-user", "attacker")
            .unwrap();
        request
            .append_header("x-authenticated-user", "admin")
            .unwrap();
        request
            .insert_header("x-bap-service-token", "spoof")
            .unwrap();
        request.insert_header("content-type", "text/plain").unwrap();

        strip_reserved_request(&mut request);

        assert!(!request.headers.contains_key("x-authenticated-user"));
        assert!(!request.headers.contains_key("x-bap-service-token"));
        assert_eq!(request.headers.get("content-type").unwrap(), "text/plain");
    }
    #[test]
    fn backend_cannot_set_gateway_cookie() {
        let mut response: ResponseHeader = ResponseHeader::build(200, None).unwrap();
        response
            .append_header("set-cookie", "__Host-session=bad; Path=/")
            .unwrap();
        response
            .append_header("set-cookie", "theme=dark; Path=/")
            .unwrap();

        filter_response_header(&mut response).unwrap();

        assert_eq!(response.headers.get_all("set-cookie").iter().count(), 1);
        assert_eq!(
            response.headers.get("set-cookie").unwrap(),
            "theme=dark; Path=/"
        );
    }
}
