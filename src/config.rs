use anyhow::{bail, ensure, Context};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, HashSet},
    path::{Path, PathBuf},
};
use url::Url;

const MAX_TIMEOUT: u64 = u32::MAX as u64;
const MAX_LOG_BUFFER_LINES: usize = 100_000;
const RESERVED_PREFIXES: [&str; 4] = ["/auth/", "/storage/", "/health/", "/internal/"];
const API_PREFIX: &str = "/api/";
pub const DEFAULT_SPA_PAGE: &str = "/app/";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub config_version: u32,
    pub server: Server,
    pub redis: Redis,
    pub auth: Auth,
    pub backends: Vec<Backend>,
    pub pools: Vec<Pool>,
    pub routes: Vec<Route>,
    pub storage: Option<Storage>,
    pub assets: Assets,
    pub logging: Logging,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Server {
    pub listen: String,
    pub public_origin: String,
    pub public_origin_env: Option<String>,
    pub tls_cert: Option<PathBuf>,
    pub tls_key: Option<PathBuf>,
    #[serde(default)]
    pub http2: bool,
    #[serde(default)]
    pub trusted_edge: bool,
    #[serde(default)]
    pub trust_forwarded_for: bool,
    #[serde(default)]
    pub development: bool,
    pub threads: usize,
    pub shutdown_grace_seconds: u64,
    #[serde(default = "default_listener_timeout_seconds")]
    pub http1_header_timeout_seconds: u64,
    #[serde(default = "default_listener_timeout_seconds")]
    pub http2_handshake_timeout_seconds: u64,
    #[serde(default = "default_listener_timeout_seconds")]
    pub http2_header_timeout_seconds: u64,
    #[serde(default = "default_listener_timeout_seconds")]
    pub http2_idle_seconds: u64,
    pub body_idle_seconds: u64,
    pub max_header_bytes: usize,
    pub max_active_requests: usize,
}
fn default_listener_timeout_seconds() -> u64 {
    60
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Redis {
    pub url_env: String,
    pub key_prefix: String,
    pub command_timeout_ms: u64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Auth {
    pub providers: Vec<Provider>,
    pub session: Session,
    pub csrf_secret_env: String,
    pub csrf_ttl_seconds: i64,
    pub max_in_flight: usize,
    pub login_burst: u32,
}
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Provider {
    pub id: String,
    pub issuer_env: String,
    pub client_id_env: String,
    pub client_secret_env: String,
    pub scopes: Vec<String>,
    pub transaction_ttl_seconds: u64,
    pub timeout_ms: u64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Session {
    pub issuer: String,
    pub audience: String,
    pub jwt_ttl_seconds: i64,
    pub absolute_ttl_seconds: i64,
    pub idle_ttl_seconds: i64,
    pub signing_key_id: String,
    pub signing_key_env: String,
    #[serde(default)]
    pub previous_signing_keys: BTreeMap<String, String>,
    pub refresh_encryption_key_env: String,
}
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    pub id: String,
    pub url: String,
    pub url_env: Option<String>,
    pub service_secret_env: String,
    pub connect_timeout_ms: u64,
    pub read_timeout_seconds: u64,
    pub total_timeout_seconds: u64,
}
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Pool {
    pub id: String,
    pub max_in_flight: usize,
    pub max_queued: usize,
    pub max_wait_ms: u64,
}
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Route {
    pub id: String,
    pub path_prefix: String,
    pub backend: String,
    pub pool: String,
    #[serde(default = "yes")]
    pub auth_required: bool,
    #[serde(default)]
    pub queue: bool,
    #[serde(default)]
    pub websocket: bool,
    #[serde(default)]
    pub forward_authorization: bool,
    #[serde(default)]
    pub forward_cookies: Vec<String>,
    pub max_body_bytes: u64,
    pub rate: Rate,
}
fn yes() -> bool {
    true
}
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Rate {
    pub requests_per_second: u32,
    pub burst: u32,
    #[serde(default)]
    pub pool_requests_per_second: u32,
    #[serde(default)]
    pub pool_burst: u32,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Storage {
    pub provider: StorageKind,
    pub namespace: String,
    pub max_upload_bytes: u64,
    pub max_in_flight: usize,
    pub uploads_per_day: u64,
    pub downloads_per_day: u64,
    pub requests_per_second: u32,
    pub burst: u32,
    pub connect_timeout_ms: u64,
    pub read_timeout_seconds: u64,
    pub total_timeout_seconds: u64,
    pub hooks: Hooks,
    pub azure: Option<Azure>,
    pub s3: Option<S3>,
}
#[derive(Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum StorageKind {
    Azure,
    S3,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Hooks {
    pub authorize_url: String,
    pub authorize_url_env: Option<String>,
    pub complete_url: String,
    pub complete_url_env: Option<String>,
    pub service_secret_env: String,
    pub timeout_ms: u64,
    pub max_in_flight: usize,
    pub completion_queue: usize,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Azure {
    pub account_env: String,
    pub key_env: String,
    pub container: String,
    /// Override only for an explicitly selected emulator or private endpoint.
    pub endpoint_env: Option<String>,
    pub api_version: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct S3 {
    pub bucket_env: String,
    pub region: String,
    pub access_key_env: String,
    pub secret_key_env: String,
    pub session_token_env: Option<String>,
    pub endpoint_env: Option<String>,
    #[serde(default)]
    pub path_style: bool,
}
impl S3 {
    pub fn access_key(&self) -> anyhow::Result<String> {
        let access = env(&self.access_key_env)?;
        ensure!(
            access
                .bytes()
                .all(|byte| { byte.is_ascii_graphic() && !matches!(byte, b'/' | b',' | b'=') }),
            "invalid S3 access key"
        );
        Ok(access)
    }

    pub fn session_token(&self) -> anyhow::Result<Option<http::HeaderValue>> {
        let Some(name) = &self.session_token_env else {
            return Ok(None);
        };
        let value = match std::env::var(name) {
            Ok(value) if !value.is_empty() => value,
            Ok(_) | Err(std::env::VarError::NotPresent) => return Ok(None),
            Err(_) => bail!("invalid S3 session token"),
        };
        ensure!(
            value.bytes().all(|byte| byte.is_ascii_graphic()),
            "invalid S3 session token"
        );
        let mut token = http::HeaderValue::from_str(&value).context("invalid S3 session token")?;
        token.set_sensitive(true);
        Ok(Some(token))
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Assets {
    pub directory: PathBuf,
    pub index_file: String,
    pub url_prefix: String,
    pub spa_prefixes: Vec<String>,
    pub max_in_flight: usize,
}
impl Assets {
    pub fn default_spa_page(&self) -> Option<&str> {
        self.spa_prefixes
            .iter()
            .find(|prefix| prefix.as_str() == DEFAULT_SPA_PAGE)
            .or_else(|| self.spa_prefixes.first())
            .map(String::as_str)
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Logging {
    pub level: String,
    pub buffer_lines: usize,
}

pub fn env(name: &str) -> anyhow::Result<String> {
    let value =
        std::env::var(name).map_err(|_| anyhow::anyhow!("missing environment variable {name}"))?;
    ensure!(!value.trim().is_empty(), "{name} is empty");
    Ok(value)
}
pub fn override_env(current: &str, name: &Option<String>) -> anyhow::Result<String> {
    match name {
        Some(name) if std::env::var_os(name).is_some() => env(name),
        _ => Ok(current.to_owned()),
    }
}
pub fn endpoint(value: &str, allow_http: bool) -> anyhow::Result<Url> {
    let u = Url::parse(value).context("invalid endpoint URL")?;
    ensure!(
        u.scheme() == "https" || (allow_http && u.scheme() == "http"),
        "endpoint requires HTTPS or explicit private HTTP configuration"
    );
    ensure!(
        u.host_str().is_some() && u.username().is_empty() && u.password().is_none(),
        "endpoint host or credentials invalid"
    );
    ensure!(
        u.query().is_none() && u.fragment().is_none(),
        "endpoint cannot contain query or fragment"
    );
    Ok(u)
}
fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
}
fn valid_semaphore_size(value: usize) -> bool {
    (1..=tokio::sync::Semaphore::MAX_PERMITS).contains(&value)
}
fn valid_timeout(value: u64) -> bool {
    (1..=MAX_TIMEOUT).contains(&value)
}
fn prefixes_overlap(first: &str, second: &str) -> bool {
    first.starts_with(second) || second.starts_with(first)
}

impl Session {
    fn verification_keys(&self) -> anyhow::Result<BTreeMap<&str, [u8; 32]>> {
        std::iter::once((&self.signing_key_id, &self.signing_key_env))
            .chain(self.previous_signing_keys.iter())
            .map(|(id, env)| Ok((id.as_str(), crate::crypto::secret_from_env(env)?)))
            .collect()
    }

    fn check_compatible_peer(&self, peer: &Self) -> anyhow::Result<()> {
        ensure!(
            self.issuer == peer.issuer && self.audience == peer.audience,
            "session issuer or audience does not match"
        );
        ensure!(
            self.verification_keys()? == peer.verification_keys()?,
            "session verification keys do not match"
        );
        Ok(())
    }
}

impl Config {
    pub fn check_session_peer(&self, peer: &Self) -> anyhow::Result<()> {
        self.auth
            .session
            .check_compatible_peer(&peer.auth.session)?;
        ensure!(
            self.redis.key_prefix == peer.redis.key_prefix,
            "Redis key prefix does not match"
        );
        ensure!(
            crate::crypto::secret_from_env(&self.auth.csrf_secret_env)?
                == crate::crypto::secret_from_env(&peer.auth.csrf_secret_env)?,
            "CSRF keys do not match"
        );
        ensure!(
            crate::crypto::secret_from_env(&self.auth.session.refresh_encryption_key_env)?
                == crate::crypto::secret_from_env(&peer.auth.session.refresh_encryption_key_env)?,
            "refresh encryption keys do not match"
        );
        Ok(())
    }

    pub fn load(path: &Path) -> anyhow::Result<(Self, redis::Client)> {
        let source = std::fs::read_to_string(path).context("cannot read configuration file")?;
        let mut cfg: Self = toml::from_str(&source).map_err(|error| match error.span() {
            Some(span) => anyhow::anyhow!("invalid TOML configuration at byte {}", span.start),
            None => anyhow::anyhow!("invalid TOML configuration"),
        })?;
        cfg.server.public_origin =
            override_env(&cfg.server.public_origin, &cfg.server.public_origin_env)?;
        for backend in &mut cfg.backends {
            backend.url = override_env(&backend.url, &backend.url_env)?;
        }
        if let Some(s) = &mut cfg.storage {
            s.hooks.authorize_url =
                override_env(&s.hooks.authorize_url, &s.hooks.authorize_url_env)?;
            s.hooks.complete_url = override_env(&s.hooks.complete_url, &s.hooks.complete_url_env)?;
        }
        let redis_client = cfg.validate()?;
        // Paths are relative to the working directory; entrypoint always selects the repo root.
        cfg.assets.directory = std::fs::canonicalize(&cfg.assets.directory)
            .context("static directory not found; build the frontend first")?;
        ensure!(
            std::fs::symlink_metadata(cfg.assets.directory.join(&cfg.assets.index_file))
                .is_ok_and(|metadata| metadata.is_file()),
            "static index must be a regular file"
        );
        Ok((cfg, redis_client))
    }
    fn validate(&mut self) -> anyhow::Result<redis::Client> {
        ensure!(self.config_version == 1, "unsupported config_version");
        let listen = self
            .server
            .listen
            .parse::<std::net::SocketAddr>()
            .context("listen must be an IP:port")?;
        ensure!(listen.port() != 0, "listen requires a fixed nonzero port");
        let origin = endpoint(&self.server.public_origin, false)?;
        ensure!(origin.path() == "/", "public_origin must have no path");
        ensure!(
            self.server.public_origin == origin.origin().ascii_serialization(),
            "public_origin must be canonical, without trailing slash"
        );
        ensure!(
            self.server.threads > 0 && self.server.threads <= 128,
            "threads must be 1..128"
        );
        ensure!(
            valid_semaphore_size(self.server.max_active_requests)
                && self.server.max_active_requests <= u32::MAX as usize
                && (1024..=65536).contains(&self.server.max_header_bytes),
            "invalid global limits"
        );
        ensure!(
            valid_timeout(self.server.http1_header_timeout_seconds)
                && valid_timeout(self.server.http2_handshake_timeout_seconds)
                && valid_timeout(self.server.http2_header_timeout_seconds)
                && valid_timeout(self.server.http2_idle_seconds)
                && valid_timeout(self.server.body_idle_seconds)
                && valid_timeout(self.server.shutdown_grace_seconds),
            "invalid server timeouts"
        );
        match (&self.server.tls_cert, &self.server.tls_key) {
            (Some(cert), Some(key)) => {
                ensure!(cert.is_file() && key.is_file(), "TLS cert/key not found");
            }
            (None, None) => {
                ensure!(!self.server.http2, "HTTP/2 requires direct TLS cert/key");
                ensure!(self.server.trusted_edge, "direct listener requires TLS cert/key; use trusted_edge only behind protected TLS ingress");
            }
            _ => bail!("TLS cert and key must be set together"),
        }
        ensure!(
            !self.server.trust_forwarded_for || self.server.trusted_edge,
            "trust_forwarded_for requires trusted_edge"
        );
        ensure!(
            !self.redis.key_prefix.is_empty() && valid_timeout(self.redis.command_timeout_ms),
            "invalid Redis settings"
        );
        let redis_url = Url::parse(&env(&self.redis.url_env)?).context("invalid Redis URL")?;
        ensure!(
            matches!(redis_url.scheme(), "redis" | "rediss"),
            "unsupported Redis scheme"
        );
        ensure!(
            redis_url.fragment().is_none(),
            "Redis URL fragments are unsupported"
        );
        // Client::open checks the connection parameters without connecting.
        let redis_client = redis::Client::open(redis_url)
            .map_err(|_| anyhow::anyhow!("invalid Redis connection settings"))?;
        ensure!(
            !self.auth.providers.is_empty()
                && valid_semaphore_size(self.auth.max_in_flight)
                && self.auth.login_burst > 0,
            "invalid auth configuration"
        );
        let session = &self.auth.session;
        ensure!(
            session.jwt_ttl_seconds > 30
                && session.jwt_ttl_seconds <= session.absolute_ttl_seconds
                && session.absolute_ttl_seconds <= MAX_TIMEOUT as i64,
            "invalid JWT lifetime"
        );
        ensure!(
            (session.jwt_ttl_seconds..=MAX_TIMEOUT as i64).contains(&session.idle_ttl_seconds),
            "invalid idle TTL"
        );
        ensure!(
            (1..=MAX_TIMEOUT as i64).contains(&self.auth.csrf_ttl_seconds),
            "invalid CSRF TTL"
        );
        endpoint(&session.issuer, false)?;
        ensure!(
            identifier(&session.signing_key_id) && !session.audience.is_empty(),
            "invalid session key id/audience"
        );
        let signing = crate::crypto::secret_from_env(&session.signing_key_env)?;
        let encryption = crate::crypto::secret_from_env(&session.refresh_encryption_key_env)?;
        let csrf = crate::crypto::secret_from_env(&self.auth.csrf_secret_env)?;
        ensure!(
            signing != encryption && signing != csrf && csrf != encryption,
            "auth secrets must use separate keys"
        );
        for (id, name) in &session.previous_signing_keys {
            ensure!(
                identifier(id) && id != &session.signing_key_id,
                "invalid previous key id"
            );
            let previous = crate::crypto::secret_from_env(name)?;
            ensure!(
                previous != encryption && previous != csrf,
                "auth secrets must use separate keys"
            );
        }
        let mut provider_ids = HashSet::new();
        for p in &self.auth.providers {
            ensure!(
                identifier(&p.id) && provider_ids.insert(p.id.clone()),
                "duplicate or invalid provider id"
            );
            endpoint(&env(&p.issuer_env)?, self.server.development)?;
            env(&p.client_id_env)?;
            env(&p.client_secret_env)?;
            ensure!(
                (60..=900).contains(&p.transaction_ttl_seconds)
                    && p.timeout_ms > 0
                    && p.timeout_ms < 10000,
                "invalid OIDC TTL/timeout"
            );
        }
        let mut backends = HashSet::new();
        for b in &self.backends {
            ensure!(
                identifier(&b.id) && backends.insert(b.id.clone()),
                "duplicate backend"
            );
            ensure!(
                endpoint(&b.url, true)?.path() == "/",
                "backend URL paths are not supported; no implicit rewrite"
            );
            let service_secret = env(&b.service_secret_env)?;
            ensure!(
                service_secret.len() >= 32 && http::HeaderValue::from_str(&service_secret).is_ok(),
                "invalid backend credential"
            );
            ensure!(
                valid_timeout(b.connect_timeout_ms)
                    && valid_timeout(b.read_timeout_seconds)
                    && valid_timeout(b.total_timeout_seconds),
                "invalid backend timeouts"
            );
        }
        let mut pools = HashSet::new();
        for p in &self.pools {
            ensure!(
                identifier(&p.id) && pools.insert(p.id.clone()),
                "duplicate pool"
            );
            ensure!(
                valid_semaphore_size(p.max_in_flight) && p.max_queued <= 10000,
                "invalid pool size"
            );
            ensure!(
                (p.max_queued == 0 && p.max_wait_ms == 0)
                    || (p.max_queued > 0 && (1..=30000).contains(&p.max_wait_ms)),
                "queue needs a bounded wait of at most 30 seconds"
            );
        }
        let mut route_ids = HashSet::new();
        let mut prefixes = HashSet::new();
        for r in &self.routes {
            ensure!(
                identifier(&r.id)
                    && route_ids.insert(r.id.clone())
                    && prefixes.insert(r.path_prefix.clone()),
                "duplicate route"
            );
            ensure!(
                r.path_prefix.starts_with('/')
                    && r.path_prefix.ends_with('/')
                    && !r.path_prefix.contains('%')
                    && !r.path_prefix.contains(".."),
                "route prefix must be canonical and end in /"
            );
            ensure!(
                !RESERVED_PREFIXES
                    .iter()
                    .chain([self.assets.url_prefix.as_str()].iter())
                    .any(|p| prefixes_overlap(&r.path_prefix, p)),
                "route overlaps a reserved prefix"
            );
            ensure!(
                backends.contains(&r.backend) && pools.contains(&r.pool),
                "unknown route backend or pool"
            );
            ensure!(
                r.max_body_bytes > 0 && r.rate.requests_per_second > 0 && r.rate.burst > 0,
                "invalid route limits"
            );
            ensure!(!(r.websocket && r.queue), "WebSocket cannot be queued");
            for c in &r.forward_cookies {
                ensure!(
                    identifier(c) && !c.starts_with("__Host-"),
                    "invalid cookie allowlist"
                );
            }
        }
        if let Some(s) = &self.storage {
            ensure!(identifier(&s.namespace), "invalid storage namespace");
            ensure!(
                s.max_upload_bytes > 0
                    && valid_semaphore_size(s.max_in_flight)
                    && s.uploads_per_day > 0
                    && s.downloads_per_day > 0
                    && s.requests_per_second > 0
                    && s.burst > 0,
                "invalid storage limits"
            );
            ensure!(
                valid_timeout(s.total_timeout_seconds)
                    && valid_timeout(s.read_timeout_seconds)
                    && valid_timeout(s.connect_timeout_ms),
                "invalid storage timeouts"
            );
            for hook in [&s.hooks.authorize_url, &s.hooks.complete_url] {
                let u = endpoint(hook, true)?;
                ensure!(
                    u.path().starts_with("/internal/"),
                    "hook must use /internal/ to prevent route exposure"
                );
            }
            let hook_secret = env(&s.hooks.service_secret_env)?;
            ensure!(
                hook_secret.len() >= 32 && http::HeaderValue::from_str(&hook_secret).is_ok(),
                "invalid hook credential"
            );
            ensure!(
                valid_timeout(s.hooks.timeout_ms)
                    && valid_semaphore_size(s.hooks.max_in_flight)
                    && (1..=10000).contains(&s.hooks.completion_queue),
                "invalid hook bounds"
            );
            match s.provider {
                StorageKind::Azure => {
                    let a = s.azure.as_ref().context("azure settings required")?;
                    let account = env(&a.account_env)?;
                    ensure!(
                        account.bytes().all(|c| c.is_ascii_alphanumeric()),
                        "invalid Azure account"
                    );
                    ensure!(
                        identifier(&a.container) && a.container == a.container.to_lowercase(),
                        "invalid container"
                    );
                    use base64::Engine;
                    ensure!(
                        base64::engine::general_purpose::STANDARD
                            .decode(env(&a.key_env)?)
                            .is_ok(),
                        "Azure key must be base64"
                    );
                    if let Some(name) = &a.endpoint_env {
                        endpoint(&env(name)?, self.server.development)?;
                    }
                    ensure!(
                        a.api_version.len() == 10
                            && chrono::NaiveDate::parse_from_str(&a.api_version, "%Y-%m-%d")
                                .is_ok_and(
                                    |date| date.format("%Y-%m-%d").to_string() == a.api_version
                                ),
                        "invalid Azure API version"
                    );
                }
                StorageKind::S3 => {
                    let a = s.s3.as_ref().context("s3 settings required")?;
                    let bucket = env(&a.bucket_env)?;
                    ensure!(
                        (3..=63).contains(&bucket.len())
                            && bucket.bytes().all(|c| c.is_ascii_lowercase()
                                || c.is_ascii_digit()
                                || b".-".contains(&c)),
                        "invalid S3 bucket"
                    );
                    ensure!(identifier(&a.region), "invalid region");
                    a.access_key()?;
                    env(&a.secret_key_env)?;
                    a.session_token()?;
                    if let Some(name) = &a.endpoint_env {
                        endpoint(&env(name)?, self.server.development)?;
                    } else {
                        ensure!(
                            a.path_style || !bucket.contains('.'),
                            "dotted S3 bucket requires path_style with the default HTTPS endpoint"
                        );
                    }
                }
            }
        }
        ensure!(
            self.assets
                .spa_prefixes
                .iter()
                .all(|p| self
                    .routes
                    .iter()
                    .all(|r| !prefixes_overlap(p, &r.path_prefix)
                        || (*p == r.path_prefix && r.auth_required && !r.websocket))),
            "a SPA prefix may overlap only an identical authenticated non-WebSocket backend route"
        );
        ensure!(
            self.assets.url_prefix.starts_with('/')
                && self.assets.url_prefix.ends_with('/')
                && !RESERVED_PREFIXES
                    .iter()
                    .copied()
                    .chain([API_PREFIX])
                    .any(|p| prefixes_overlap(&self.assets.url_prefix, p)),
            "invalid asset prefix"
        );
        ensure!(
            self.assets.index_file == "index.html"
                && valid_semaphore_size(self.assets.max_in_flight),
            "invalid static settings"
        );
        ensure!(
            self.assets.spa_prefixes.iter().all(|p| p.starts_with('/')
                && p.ends_with('/')
                && !p.contains('%')
                && !p.contains("..")
                && !RESERVED_PREFIXES
                    .iter()
                    .copied()
                    .chain([API_PREFIX, self.assets.url_prefix.as_str()])
                    .any(|other| prefixes_overlap(p, other))),
            "invalid SPA prefix"
        );
        ensure!(
            matches!(
                self.logging.level.as_str(),
                "error" | "warn" | "info" | "debug"
            ) && (1..=MAX_LOG_BUFFER_LINES).contains(&self.logging.buffer_lines),
            "invalid logging settings"
        );
        self.apply_pool_rates()?;
        Ok(redis_client)
    }

    fn apply_pool_rates(&mut self) -> anyhow::Result<()> {
        let mut pool_rates: BTreeMap<String, (u32, u32)> = BTreeMap::new();
        for route in &self.routes {
            let rate: (u32, u32) = (route.rate.pool_requests_per_second, route.rate.pool_burst);
            ensure!(
                (rate.0 == 0) == (rate.1 == 0),
                "pool rate and burst must both be zero or positive"
            );
            if rate.0 > 0 {
                ensure!(
                    *pool_rates.entry(route.pool.clone()).or_insert(rate) == rate,
                    "conflicting rate settings for the same pool"
                );
            }
        }
        for route in &mut self.routes {
            if let Some(&(requests_per_second, burst)) = pool_rates.get(&route.pool) {
                route.rate.pool_requests_per_second = requests_per_second;
                route.rate.pool_burst = burst;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pool_rate_applies_to_every_route_in_the_pool() {
        let mut config: Config = toml::from_str(include_str!("../config/demo.azure.toml")).unwrap();
        let route: &mut Route = &mut config.routes[0];
        route.rate.pool_requests_per_second = 5;
        route.rate.pool_burst = 8;
        let pool: String = route.pool.clone();

        config.apply_pool_rates().unwrap();

        for route in &config.routes {
            let expected: (u32, u32) = if route.pool == pool { (5, 8) } else { (0, 0) };
            assert_eq!(
                (route.rate.pool_requests_per_second, route.rate.pool_burst),
                expected
            );
        }
    }

    #[test]
    fn spa_landing_prefers_app_and_follows_configuration_when_app_is_absent() {
        let mut config: Config = toml::from_str(include_str!("../config/demo.azure.toml")).unwrap();
        config.assets.spa_prefixes = vec!["/admin/".to_owned(), "/app/".to_owned()];
        assert_eq!(config.assets.default_spa_page(), Some("/app/"));
        config.assets.spa_prefixes.pop();
        assert_eq!(config.assets.default_spa_page(), Some("/admin/"));
        config.assets.spa_prefixes.clear();
        assert_eq!(config.assets.default_spa_page(), None);
    }
}
