use crate::{
    config, crypto,
    error::{ApiError, ApiResult},
    input::{ByteRange, FileId},
    transport::Endpoint,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use chrono::{DateTime, Utc};
use http::{HeaderMap, HeaderValue};
use pingora::http::RequestHeader;
use std::{collections::BTreeMap, time::Duration};

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Operation {
    Upload,
    Download,
    Head,
}
impl Operation {
    pub fn hook_name(self) -> &'static str {
        if self == Self::Upload {
            "upload"
        } else {
            "download"
        }
    }
    pub fn method(self) -> &'static str {
        match self {
            Self::Upload => "PUT",
            Self::Download => "GET",
            Self::Head => "HEAD",
        }
    }
}
pub struct Transfer {
    pub file_id: FileId,
    pub operation: Operation,
    pub length: Option<u64>,
    pub range: Option<ByteRange>,
    pub if_match: Option<HeaderValue>,
    pub body_complete: bool,
    pub committed: bool,
    pub suppress_body: bool,
}
enum Credentials {
    Azure {
        account: String,
        key: Vec<u8>,
        container: String,
        api_version: String,
    },
    S3 {
        access: String,
        secret: String,
        token: Option<HeaderValue>,
        region: String,
        bucket: String,
        path_style: bool,
    },
}
pub struct Storage {
    pub endpoint: Endpoint,
    namespace: String,
    credentials: Credentials,
    azure_metadata: Option<reqwest::Client>,
}
impl Storage {
    pub fn new(cfg: &config::Storage, development: bool) -> anyhow::Result<Self> {
        let (url, credentials) = match cfg.provider {
            config::StorageKind::Azure => {
                let a = cfg.azure.as_ref().expect("validated Azure settings");
                let account = config::env(&a.account_env)?;
                let endpoint = match &a.endpoint_env {
                    Some(name) => config::env(name)?,
                    None => format!("https://{account}.blob.core.windows.net"),
                };
                let credentials = Credentials::Azure {
                    account,
                    key: STANDARD.decode(config::env(&a.key_env)?)?,
                    container: a.container.clone(),
                    api_version: a.api_version.clone(),
                };
                (config::endpoint(&endpoint, development)?, credentials)
            }
            config::StorageKind::S3 => {
                let a = cfg.s3.as_ref().expect("validated S3 settings");
                let bucket = config::env(&a.bucket_env)?;
                let endpoint = match &a.endpoint_env {
                    Some(name) => config::env(name)?,
                    None if a.path_style => format!("https://s3.{}.amazonaws.com", a.region),
                    None => format!("https://{bucket}.s3.{}.amazonaws.com", a.region),
                };
                let credentials = Credentials::S3 {
                    access: a.access_key()?,
                    secret: config::env(&a.secret_key_env)?,
                    token: a.session_token()?,
                    region: a.region.clone(),
                    bucket,
                    path_style: a.path_style,
                };
                (config::endpoint(&endpoint, development)?, credentials)
            }
        };
        let azure_metadata = if cfg.provider == config::StorageKind::Azure {
            Some(
                reqwest::Client::builder()
                    .no_proxy()
                    .redirect(reqwest::redirect::Policy::none())
                    .retry(reqwest::retry::never())
                    .connect_timeout(Duration::from_millis(cfg.connect_timeout_ms))
                    .read_timeout(Duration::from_secs(cfg.read_timeout_seconds))
                    .timeout(Duration::from_secs(cfg.total_timeout_seconds))
                    .build()?,
            )
        } else {
            None
        };
        Ok(Self {
            endpoint: Endpoint::new(
                url,
                cfg.connect_timeout_ms,
                cfg.read_timeout_seconds,
                cfg.total_timeout_seconds,
            ),
            namespace: cfg.namespace.clone(),
            credentials,
            azure_metadata,
        })
    }

    /// Azure needs an explicit start offset. Return the object length for an
    /// unsatisfiable suffix or bind the translated range to the inspected blob.
    pub async fn resolve_suffix(&self, transfer: &mut Transfer) -> ApiResult<Option<u64>> {
        let (Some(client), Some(suffix)) = (
            &self.azure_metadata,
            transfer.range.as_ref().and_then(ByteRange::suffix_length),
        ) else {
            return Ok(None);
        };
        let head = self.request_for(transfer, Operation::Head, Utc::now())?;
        let mut url = self.endpoint.url.clone();
        url.set_path(head.uri.path());
        let response = client
            .head(url)
            .headers(head.headers.clone())
            .send()
            .await
            .map_err(|error| {
                if error.is_timeout() {
                    ApiError::new(504, "storage_metadata_timeout")
                } else {
                    ApiError::new(502, "storage_metadata_failed")
                }
            })?;
        let status = response.status().as_u16();
        if status != 200 {
            let status = match status {
                404 => 404,
                408 | 504 => 504,
                _ => 502,
            };
            return Err(ApiError::new(status, "storage_metadata_failed"));
        }
        let invalid = || ApiError::new(502, "storage_metadata_invalid");
        let length = crate::input::one(response.headers(), "content-length")
            .map_err(|_| invalid())?
            .and_then(|value| value.parse::<u64>().ok())
            .ok_or_else(invalid)?;
        let Some(range) = ByteRange::tail_of(length, suffix) else {
            return Ok(Some(length));
        };
        // One strong entity tag only. An external update between HEAD and GET
        // must return 412 rather than applying an offset to a different blob.
        let tag = crate::input::one(response.headers(), "etag")
            .map_err(|_| invalid())?
            .filter(|value| {
                value
                    .strip_prefix('"')
                    .and_then(|v| v.strip_suffix('"'))
                    .is_some_and(|inner| {
                        inner
                            .bytes()
                            .all(|b| b == b'!' || (b'#'..=b'~').contains(&b))
                    })
            })
            .ok_or_else(invalid)?;
        transfer.if_match = Some(HeaderValue::from_str(&tag).map_err(|_| invalid())?);
        transfer.range = Some(range);
        Ok(None)
    }
    /// Build a fresh request, never copy Cookie, Authorization, x-ms-*, x-amz-*
    /// or query parameters from the browser into a signed provider request.
    pub fn request(&self, transfer: &Transfer, now: DateTime<Utc>) -> ApiResult<RequestHeader> {
        self.request_for(transfer, transfer.operation, now)
    }
    fn request_for(
        &self,
        transfer: &Transfer,
        operation: Operation,
        now: DateTime<Utc>,
    ) -> ApiResult<RequestHeader> {
        let object = crypto::object_key(&self.namespace, transfer.file_id.as_str());
        let base = self.endpoint.url.path().trim_end_matches('/');
        let path = match &self.credentials {
            Credentials::Azure { container, .. } => format!("{base}/{container}/{object}"),
            Credentials::S3 {
                bucket,
                path_style: true,
                ..
            } => format!("{base}/{bucket}/{object}"),
            Credentials::S3 { .. } => format!("{base}/{object}"),
        };
        let mut request = RequestHeader::build(operation.method(), path.as_bytes(), None)
            .map_err(|_| ApiError::new(500, "storage_request_failed"))?;
        set_request_header(
            &mut request,
            "host",
            HeaderValue::from_str(self.endpoint.authority()).expect("configured authority"),
        )?;
        if operation == Operation::Download {
            if let Some(range) = &transfer.range {
                set_request_header(
                    &mut request,
                    "range",
                    HeaderValue::from_str(range.as_str()).expect("validated range"),
                )?;
            }
            if let Some(tag) = &transfer.if_match {
                set_request_header(&mut request, "if-match", tag.clone())?;
            }
        }
        if operation == Operation::Upload {
            set_request_header(
                &mut request,
                "content-length",
                HeaderValue::from_str(
                    &transfer
                        .length
                        .expect("validated upload length")
                        .to_string(),
                )
                .expect("numeric length"),
            )?;
            set_request_header(
                &mut request,
                "content-type",
                HeaderValue::from_static("application/octet-stream"),
            )?;
            set_request_header(&mut request, "if-none-match", HeaderValue::from_static("*"))?;
        }
        match &self.credentials {
            Credentials::Azure {
                account,
                key,
                api_version,
                ..
            } => {
                set_request_header(
                    &mut request,
                    "x-ms-date",
                    HeaderValue::from_str(&now.format("%a, %d %b %Y %H:%M:%S GMT").to_string())
                        .expect("HTTP date"),
                )?;
                set_request_header(
                    &mut request,
                    "x-ms-version",
                    HeaderValue::from_str(api_version).expect("validated API version"),
                )?;
                if operation == Operation::Upload {
                    set_request_header(
                        &mut request,
                        "x-ms-blob-type",
                        HeaderValue::from_static("BlockBlob"),
                    )?;
                }
                let value =
                    azure_signature(account, key, operation.method(), &path, &request.headers);
                set_request_header(
                    &mut request,
                    "authorization",
                    HeaderValue::from_str(&value).expect("signature header"),
                )?;
            }
            Credentials::S3 {
                access,
                secret,
                token,
                region,
                ..
            } => {
                set_request_header(
                    &mut request,
                    "x-amz-date",
                    HeaderValue::from_str(&now.format("%Y%m%dT%H%M%SZ").to_string())
                        .expect("AWS date"),
                )?;
                set_request_header(
                    &mut request,
                    "x-amz-content-sha256",
                    HeaderValue::from_static("UNSIGNED-PAYLOAD"),
                )?;
                if let Some(token) = token {
                    set_request_header(&mut request, "x-amz-security-token", token.clone())?;
                }
                let value = s3_signature(
                    access,
                    secret,
                    region,
                    operation.method(),
                    &path,
                    &request.headers,
                    "UNSIGNED-PAYLOAD",
                );
                set_request_header(
                    &mut request,
                    "authorization",
                    HeaderValue::from_str(&value).expect("signature header"),
                )?;
            }
        }
        Ok(request)
    }
    pub fn is_commit(&self, status: u16) -> bool {
        status
            == match &self.credentials {
                Credentials::Azure { .. } => 201,
                Credentials::S3 { .. } => 200,
            }
    }
}
fn set_request_header(
    request: &mut RequestHeader,
    name: &'static str,
    value: HeaderValue,
) -> ApiResult<()> {
    request
        .insert_header(name, value)
        .map_err(|_| ApiError::new(500, "storage_header_invalid"))
}
fn value<'a>(h: &'a HeaderMap, name: &str) -> &'a str {
    h.get(name).and_then(|v| v.to_str().ok()).unwrap_or("")
}
fn normalized(v: &str) -> String {
    v.split_ascii_whitespace().collect::<Vec<_>>().join(" ")
}
/// Azure Shared Key canonicalization for the three supported REST operations.
/// Cryptographic primitives are supplied by hmac/sha2; no ad-hoc crypto.
fn azure_signature(account: &str, key: &[u8], method: &str, path: &str, h: &HeaderMap) -> String {
    let mut fields = vec![method.to_owned()];
    for name in [
        "content-encoding",
        "content-language",
        "content-length",
        "content-md5",
        "content-type",
        "date",
        "if-modified-since",
        "if-match",
        "if-none-match",
        "if-unmodified-since",
        "range",
    ] {
        let v = value(h, name);
        // Azure changed the zero-length field starting with version 2015-02-21.
        let empty_length =
            name == "content-length" && v == "0" && value(h, "x-ms-version") > "2014-02-14";
        fields.push(if empty_length { "" } else { v }.to_owned());
    }
    let headers: BTreeMap<_, _> = h
        .iter()
        .filter(|(k, _)| k.as_str().starts_with("x-ms-"))
        .map(|(k, v)| {
            (
                k.as_str(),
                normalized(v.to_str().expect("generated provider header")),
            )
        })
        .collect();
    let canonical_headers: String = headers.iter().map(|(k, v)| format!("{k}:{v}\n")).collect();
    // Path-style Azurite intentionally contains the account in path as well.
    let canonical = format!(
        "{}\n{canonical_headers}/{account}/{}",
        fields.join("\n"),
        path.trim_start_matches('/')
    );
    format!(
        "SharedKey {account}:{}",
        STANDARD.encode(crypto::hmac(key, canonical.as_bytes()))
    )
}
/// SigV4 header signing, restricted to canonical ASCII object paths, no query.
/// HTTPS + UNSIGNED-PAYLOAD streams without an up-front whole-file hash.
fn s3_signature(
    access: &str,
    secret: &str,
    region: &str,
    method: &str,
    path: &str,
    h: &HeaderMap,
    payload_hash: &str,
) -> String {
    let signed: BTreeMap<_, _> = h
        .iter()
        .filter(|(k, _)| k.as_str() != "authorization")
        .map(|(k, v)| {
            (
                k.as_str(),
                normalized(v.to_str().expect("generated provider header")),
            )
        })
        .collect();
    let header_lines: String = signed.iter().map(|(k, v)| format!("{k}:{v}\n")).collect();
    let names = signed.keys().copied().collect::<Vec<_>>().join(";");
    let canonical = format!("{method}\n{path}\n\n{header_lines}\n{names}\n{payload_hash}");
    let timestamp = value(h, "x-amz-date");
    let day = &timestamp[..8];
    let scope = format!("{day}/{region}/s3/aws4_request");
    let to_sign = format!(
        "AWS4-HMAC-SHA256\n{timestamp}\n{scope}\n{}",
        crypto::digest(canonical.as_bytes())
    );
    let date_key = crypto::hmac(format!("AWS4{secret}").as_bytes(), day.as_bytes());
    let region_key = crypto::hmac(&date_key, region.as_bytes());
    let service_key = crypto::hmac(&region_key, b"s3");
    let signing_key = crypto::hmac(&service_key, b"aws4_request");
    let signature = hex::encode(crypto::hmac(&signing_key, to_sign.as_bytes()));
    format!("AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={names}, Signature={signature}")
}
pub fn normalize_status(status: u16) -> u16 {
    match status {
        200 | 201 | 206 | 304 | 404 | 409 | 412 | 416 => status,
        408 | 504 => 504,
        _ => 502,
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    const OBJECT: &str = "221ba4945a8e608f228241b595491e070146790b78b7cd9681f993fe8e12a226";

    fn upload(length: u64) -> Transfer {
        Transfer {
            file_id: FileId::parse("file_abc").unwrap(),
            operation: Operation::Upload,
            length: Some(length),
            range: None,
            if_match: None,
            body_complete: false,
            committed: false,
            suppress_body: false,
        }
    }

    #[test]
    fn azure_signed_upload_matches_shared_key_vectors() {
        let now = "2026-11-05T00:00:00Z".parse::<DateTime<Utc>>().unwrap();
        // Expected HMACs calculated independently from the documented StringToSign.
        for (version, length, signature) in [
            (
                "2014-02-14",
                0,
                "qCygzisN3byQH2BRWKM7kgudyWrr1rJ7eFPYW98BCro=",
            ),
            (
                "2015-02-21",
                0,
                "/5/NIoa3PgDxLFnOJr0Q4kvXJrdsD6Knsu+Z7I5GmdY=",
            ),
            (
                "2023-11-03",
                6,
                "+FrhTnD8Y0MwgKg88x6nOd/Jcki0nPXgNUWTGKXcPXk=",
            ),
        ] {
            let storage = Storage {
                endpoint: Endpoint::new(
                    "https://fixtureacct.blob.core.windows.net".parse().unwrap(),
                    100,
                    5,
                    10,
                ),
                namespace: "demo-files-v1".into(),
                credentials: Credentials::Azure {
                    account: "fixtureacct".into(),
                    key: b"fixture-shared-key".to_vec(),
                    container: "files".into(),
                    api_version: version.into(),
                },
                azure_metadata: None,
            };
            let request = storage.request(&upload(length), now).unwrap();
            assert_eq!(request.uri.path(), format!("/files/{OBJECT}"));
            assert_eq!(request.headers["content-length"], length.to_string());
            assert_eq!(request.headers["if-none-match"], "*");
            assert_eq!(
                request.headers["authorization"],
                format!("SharedKey fixtureacct:{signature}"),
                "{version}"
            );
        }
    }

    #[test]
    fn s3_signed_upload_matches_temporary_credential_vectors() {
        let now = "2026-11-05T00:00:00Z".parse::<DateTime<Utc>>().unwrap();
        let token = "fixture-token+/=";
        let signed_headers = "content-length;content-type;host;if-none-match;x-amz-content-sha256;x-amz-date;x-amz-security-token";
        // Expected signatures calculated independently from the documented canonical request.
        for (path_style, host, path, signature) in [
            (
                true,
                "s3.eu-west-2.amazonaws.com",
                format!("/fixture-bucket/{OBJECT}"),
                "31c5d8d5649e75f9e8c2a045dd6ad87db9991263e86b8802f25be32cecb773f0",
            ),
            (
                false,
                "fixture-bucket.s3.eu-west-2.amazonaws.com",
                format!("/{OBJECT}"),
                "e9931ce52e97637048942c5de9285d63638d0f6c5a2cd2f53385454781005365",
            ),
        ] {
            let storage = Storage {
                endpoint: Endpoint::new(format!("https://{host}").parse().unwrap(), 100, 5, 10),
                namespace: "demo-files-v1".into(),
                credentials: Credentials::S3 {
                    access: "fixture-access".into(),
                    secret: "fixture-secret".into(),
                    token: Some(token.parse().unwrap()),
                    region: "eu-west-2".into(),
                    bucket: "fixture-bucket".into(),
                    path_style,
                },
                azure_metadata: None,
            };
            let request = storage.request(&upload(6), now).unwrap();
            assert_eq!(request.uri.path(), path);
            assert_eq!(request.headers["host"], host);
            assert_eq!(request.headers["x-amz-security-token"], token);
            assert_eq!(request.headers["x-amz-content-sha256"], "UNSIGNED-PAYLOAD");
            assert_eq!(request.headers["authorization"],
                format!("AWS4-HMAC-SHA256 Credential=fixture-access/20261105/eu-west-2/s3/aws4_request, SignedHeaders={signed_headers}, Signature={signature}"));
        }
    }

    #[test]
    fn s3_aws_published_example() {
        // AWS S3 SigV4 GET /test.txt example, empty signed payload.
        let mut h = HeaderMap::new();
        h.insert(
            "host",
            HeaderValue::from_static("examplebucket.s3.amazonaws.com"),
        );
        h.insert("range", HeaderValue::from_static("bytes=0-9"));
        h.insert("x-amz-date", HeaderValue::from_static("20130524T000000Z"));
        let empty = crypto::digest(b"");
        h.insert(
            "x-amz-content-sha256",
            HeaderValue::from_str(&empty).unwrap(),
        );
        let auth = s3_signature(
            "AKIAIOSFODNN7EXAMPLE",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "us-east-1",
            "GET",
            "/test.txt",
            &h,
            &empty,
        );
        assert!(auth.ends_with("f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"));
    }
    #[test]
    fn azure_zero_length_is_empty_in_signature() {
        let mut h = HeaderMap::new();
        h.insert(
            "x-ms-date",
            HeaderValue::from_static("Thu, 05 Nov 2026 00:00:00 GMT"),
        );
        h.insert("x-ms-version", HeaderValue::from_static("2023-11-03"));
        let no_length = azure_signature("account", &[0; 32], "HEAD", "/container/key", &h);
        h.insert("content-length", HeaderValue::from_static("0"));
        assert_eq!(
            no_length,
            azure_signature("account", &[0; 32], "HEAD", "/container/key", &h)
        );
    }
}
