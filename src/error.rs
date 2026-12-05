use pingora::{Error, ErrorSource, ErrorType};
use serde::Serialize;
use std::time::Instant;

/// Safe public error: no provider response, URL, token, or input is carried here.
#[derive(Debug, Clone)]
pub struct ApiError {
    pub status: u16,
    pub code: &'static str,
    pub retry_after: Option<u64>,
}
pub type ApiResult<T> = Result<T, ApiError>;
impl ApiError {
    pub fn request_deadline() -> Self {
        Self::new(504, "request_deadline")
    }
    pub fn from_proxy_failure(error: &Error, deadline: Option<Instant>) -> Self {
        match error.etype() {
            ErrorType::ReadTimedout | ErrorType::WriteTimedout | ErrorType::ConnectTimedout => {
                if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                    Self::request_deadline()
                } else if error.etype() == &ErrorType::ReadTimedout
                    && error.esource == ErrorSource::Downstream
                {
                    Self::new(408, "request_body_timeout")
                } else {
                    Self::new(504, "upstream_timeout")
                }
            }
            ErrorType::ConnectionClosed if error.esource == ErrorSource::Downstream => {
                Self::new(499, "connection_closed")
            }
            _ => Self::new(502, "upstream_failed"),
        }
    }
    pub fn new(status: u16, code: &'static str) -> Self {
        Self {
            status,
            code,
            retry_after: None,
        }
    }
    pub fn retry(status: u16, code: &'static str, seconds: u64) -> Self {
        Self {
            status,
            code,
            retry_after: Some(seconds.max(1)),
        }
    }
    pub fn json(&self, request_id: &str) -> Vec<u8> {
        #[derive(Serialize)]
        struct Detail<'a> {
            code: &'a str,
            #[serde(rename = "requestId")]
            request_id: &'a str,
        }
        #[derive(Serialize)]
        struct Envelope<'a> {
            error: Detail<'a>,
        }
        serde_json::to_vec(&Envelope {
            error: Detail {
                code: self.code,
                request_id,
            },
        })
        .expect("serializing strings is infallible")
    }
}
impl std::fmt::Display for ApiError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.status, self.code)
    }
}
impl std::error::Error for ApiError {}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn request_body_idle_and_upstream_timeout_have_distinct_responses() {
        let downstream = Error::new_down(ErrorType::ReadTimedout);
        let upstream = Error::new_up(ErrorType::ReadTimedout);
        let pending = Instant::now() + Duration::from_secs(60);
        let expired = Instant::now() - Duration::from_secs(1);

        let body = ApiError::from_proxy_failure(&downstream, Some(pending));
        assert_eq!((body.status, body.code), (408, "request_body_timeout"));
        let upstream = ApiError::from_proxy_failure(&upstream, Some(pending));
        assert_eq!((upstream.status, upstream.code), (504, "upstream_timeout"));
        let route = ApiError::from_proxy_failure(&downstream, Some(expired));
        assert_eq!((route.status, route.code), (504, "request_deadline"));
    }

    #[test]
    fn upstream_close_is_reported_and_downstream_close_remains_499() {
        let upstream =
            ApiError::from_proxy_failure(&Error::new_up(ErrorType::ConnectionClosed), None);
        let downstream =
            ApiError::from_proxy_failure(&Error::new_down(ErrorType::ConnectionClosed), None);
        assert_eq!((upstream.status, upstream.code), (502, "upstream_failed"));
        assert_eq!(
            (downstream.status, downstream.code),
            (499, "connection_closed")
        );
    }
}
