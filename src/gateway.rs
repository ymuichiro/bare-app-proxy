use crate::{
    admission::Pool,
    auth::{
        transaction_cookie, Auth, LoginCallback, VerifiedSession, LOGIN_COOKIE_PREFIX,
        SESSION_COOKIE,
    },
    config::{self, Config},
    crypto,
    error::{ApiError, ApiResult},
    headers,
    hooks::{Completion, Hooks},
    input::{is_spa_path, ByteRange, FileId, Incoming},
    static_files::{StaticFile, StaticFiles},
    storage::{self, Operation, Storage, Transfer},
    store::Store,
    transport::{remaining_time, Endpoint},
};
use async_trait::async_trait;
use bytes::Bytes;
use chrono::Utc;
use http::{header::ACCEPT, HeaderMap, Method};
use pingora::{
    http::{RequestHeader, ResponseHeader},
    prelude::*,
    protocols::http::{v1::common::is_expect_continue_req, ServerSession},
    proxy::{FailToProxy, ProxyWarnLogContext},
};
use serde::Deserialize;
use std::{
    collections::BTreeMap,
    net::IpAddr,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    io::AsyncReadExt,
    sync::{watch, OwnedSemaphorePermit, Semaphore},
};
use tokio_util::sync::CancellationToken;

struct Backend {
    endpoint: Endpoint,
    secret: String,
}
pub struct Gateway {
    pub config: Config,
    pub shutdown: CancellationToken,
    store: Store,
    auth: Auth,
    backends: BTreeMap<String, Backend>,
    pools: BTreeMap<String, Pool>,
    storage: Option<Storage>,
    storage_slots: Arc<Semaphore>,
    hooks: Option<Hooks>,
    files: StaticFiles,
    active: Arc<Semaphore>,
    readiness: watch::Receiver<ApiResult<()>>,
    origin: url::Url,
}
pub struct Context {
    id: String,
    route: String,
    started: Instant,
    input: Option<Incoming>,
    identity: Option<VerifiedSession>,
    route_index: Option<usize>,
    backend_page: bool,
    completed_login_cookie: Option<String>,
    transfer: Option<Transfer>,
    permit: Option<OwnedSemaphorePermit>,
    global_permit: Option<OwnedSemaphorePermit>,
    deadline: Option<Instant>,
    queued_ms: u64,
    hook_ms: u64,
    hook_status: u16,
    upstream_started: Option<Instant>,
    bytes_in: u64,
    bytes_out: u64,
    status: u16,
    error: Option<ApiError>,
}

const JSON_CONTENT_TYPE: &str = "application/json; charset=utf-8";
const CANCELLED_DOCUMENT_CSP: &str = concat!(
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; ",
    "style-src 'sha256-+5642bEfZGl43mCZKYU/7aY7ZiolxAcXK8tUHZXYF3M='",
);

fn cancellation_document() -> String {
    include_str!("login-cancelled.html").replace(
        "/* __NOTELLIGENT_UI__ */",
        include_str!("../public/vendor/notelligent-ui/notelligent-ui.css"),
    )
}

fn accepts_document(headers: &HeaderMap) -> bool {
    headers
        .get("sec-fetch-mode")
        .is_some_and(|value| value == "navigate")
        && headers
            .get("sec-fetch-dest")
            .is_some_and(|value| value == "document")
        && headers
            .get_all(ACCEPT)
            .iter()
            .filter_map(|value| value.to_str().ok())
            .flat_map(|value| value.split(','))
            .any(|value| value.trim().eq_ignore_ascii_case("text/html"))
}

struct Response {
    status: u16,
    content_type: &'static str,
    body: Vec<u8>,
    headers: Vec<(&'static str, String)>,
}
impl Response {
    fn json(value: serde_json::Value) -> Self {
        Self {
            status: 200,
            content_type: JSON_CONTENT_TYPE,
            body: serde_json::to_vec(&value).expect("JSON value"),
            headers: vec![],
        }
    }
    fn redirect(to: String, cookies: Vec<String>) -> Self {
        let mut headers = vec![("location", to)];
        for c in cookies {
            headers.push(("set-cookie", c));
        }
        Self {
            status: 302,
            content_type: JSON_CONTENT_TYPE,
            body: vec![],
            headers,
        }
    }
    fn empty(status: u16) -> Self {
        Self {
            status,
            content_type: JSON_CONTENT_TYPE,
            body: vec![],
            headers: vec![],
        }
    }
}
enum Action {
    Respond(Response),
    File(StaticFile),
    Proxy,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LoginQuery {
    provider: Option<String>,
    return_to: Option<String>,
}
#[derive(Deserialize)]
struct CallbackQuery {
    state: String,
    code: Option<String>,
    error: Option<String>,
    iss: Option<String>,
}

pub(crate) fn check_storage_read_body(
    session: &ServerSession,
    content_length: Option<u64>,
) -> ApiResult<()> {
    if content_length.is_some_and(|n| n > 0)
        || session
            .req_header()
            .headers
            .contains_key("transfer-encoding")
        || matches!(session, ServerSession::H2(h2) if !h2.request_body_stream_ended())
    {
        return Err(ApiError::new(400, "body_not_allowed"));
    }
    Ok(())
}

impl Gateway {
    pub async fn new(
        config: Config,
        redis_client: redis::Client,
        shutdown: CancellationToken,
    ) -> anyhow::Result<Self> {
        let store = Store::new(&config.redis, redis_client).await?;
        let auth = Auth::new(&config.auth, &config.server, store.clone()).await?;
        let mut backends = BTreeMap::new();
        for b in &config.backends {
            let secret = config::env(&b.service_secret_env)?;
            backends.insert(
                b.id.clone(),
                Backend {
                    endpoint: Endpoint::new(
                        config::endpoint(&b.url, true)?,
                        b.connect_timeout_ms,
                        b.read_timeout_seconds,
                        b.total_timeout_seconds,
                    ),
                    secret,
                },
            );
        }
        let pools = config
            .pools
            .iter()
            .map(|p| (p.id.clone(), Pool::new(p)))
            .collect();
        let storage = config
            .storage
            .as_ref()
            .map(|s| Storage::new(s, config.server.development))
            .transpose()?;
        let hooks = config
            .storage
            .as_ref()
            .map(|s| Hooks::new(&s.hooks))
            .transpose()?;
        let storage_slots = Arc::new(Semaphore::new(
            config.storage.as_ref().map_or(1, |s| s.max_in_flight),
        ));
        let files = StaticFiles::new(&config.assets);
        let active = Arc::new(Semaphore::new(config.server.max_active_requests));
        let origin = url::Url::parse(&config.server.public_origin)?;
        let (probe, readiness) = watch::channel(store.ping().await);
        let probe_store = store.clone();
        let stop_probe = shutdown.clone();
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = stop_probe.cancelled() => break,
                    _ = tokio::time::sleep(Duration::from_secs(1)) => {}
                }
                tokio::select! {
                    _ = stop_probe.cancelled() => break,
                    status = probe_store.ping() => {
                        if probe.send(status).is_err() {
                            break;
                        }
                    }
                }
            }
        });
        Ok(Self {
            config,
            shutdown,
            store,
            auth,
            backends,
            pools,
            storage,
            storage_slots,
            hooks,
            files,
            active,
            readiness,
            origin,
        })
    }
    pub fn active_requests(&self) -> Arc<Semaphore> {
        self.active.clone()
    }
    pub fn completion_drain(&self) -> Option<crate::hooks::CompletionDrain> {
        self.hooks.as_ref().map(Hooks::completion_drain)
    }
    async fn start_login(
        &self,
        input: &Incoming,
        provider: Option<&str>,
        return_to: &str,
        address: ApiResult<IpAddr>,
    ) -> ApiResult<Action> {
        if input
            .cookies
            .keys()
            .filter(|name| name.starts_with(LOGIN_COOKIE_PREFIX))
            .count()
            >= 8
        {
            return Err(ApiError::new(429, "too_many_login_attempts"));
        }
        let provider: &str = provider.unwrap_or_else(|| self.auth.default_provider());
        let result = self.auth.begin(provider, return_to, address?).await?;
        Ok(Action::Respond(Response::redirect(
            result.location,
            vec![result.cookie],
        )))
    }

    async fn verify_session(&self, input: &Incoming) -> ApiResult<VerifiedSession> {
        let token = input
            .cookies
            .get(SESSION_COOKIE)
            .ok_or_else(|| ApiError::new(401, "authentication_required"))?;
        self.auth.verify(token).await
    }

    fn check_origin_and_csrf(&self, input: &Incoming, session: &VerifiedSession) -> ApiResult<()> {
        input.check_origin(&self.config.server.public_origin)?;
        self.auth.csrf.verify(
            input
                .csrf
                .as_deref()
                .ok_or_else(|| ApiError::new(403, "csrf_missing"))?,
            &session.claims.sid,
            Utc::now().timestamp(),
        )
    }

    async fn start_page_login(
        &self,
        session: &Session,
        input: &Incoming,
        address: Option<ApiResult<IpAddr>>,
    ) -> ApiResult<Action> {
        if input.method == Method::HEAD {
            return Err(ApiError::new(401, "authentication_required"));
        }
        // The request path was validated at ingress. Keep its wire encoding and query.
        let return_to: &str = session
            .req_header()
            .uri
            .path_and_query()
            .expect("validated absolute path")
            .as_str();
        self.start_login(input, None, return_to, address.expect("login client"))
            .await
    }

    fn backend_route(&self, path: &str) -> Option<(usize, &config::Route)> {
        self.config
            .routes
            .iter()
            .enumerate()
            .filter(|(_, route)| {
                path.starts_with(&route.path_prefix)
                    || path == route.path_prefix.trim_end_matches('/')
            })
            .max_by_key(|(_, route)| route.path_prefix.len())
    }

    async fn prepare(&self, session: &mut Session, ctx: &mut Context) -> ApiResult<Action> {
        let input = ctx.input.as_ref().expect("request boundary parsed").clone();
        let path = input.path.clone();
        let spa_prefixes: &[String] = &self.config.assets.spa_prefixes;
        let default_page: Option<&str> = self.config.assets.default_spa_page();
        let app_page: bool =
            is_spa_path(&path, spa_prefixes) || (path == "/" && default_page.is_some());
        let login_client: Option<ApiResult<IpAddr>> =
            (input.method == Method::GET && (path == "/auth/login" || app_page)).then(|| {
                crate::input::login_client_addr(
                    &session.req_header().headers,
                    session
                        .client_addr()
                        .and_then(|addr| addr.as_inet())
                        .map(|addr| addr.ip()),
                    self.config.server.trust_forwarded_for,
                )
            });
        // The trusted login address is extracted before stripping forwarded headers.
        headers::strip_reserved_request(session.req_header_mut());
        if path == "/health/live" || path == "/health/ready" {
            ctx.route = "health".to_owned();
            if input.method != Method::GET && input.method != Method::HEAD {
                return Err(ApiError::new(405, "method_not_allowed"));
            }
            if path.ends_with("ready") {
                if self.shutdown.is_cancelled() {
                    return Err(ApiError::new(503, "draining"));
                }
                self.readiness.borrow().clone()?;
            }
            return Ok(Action::Respond(Response::json(
                serde_json::json!({"status":"ok"}),
            )));
        }
        if self.shutdown.is_cancelled() {
            return Err(ApiError::retry(503, "shutting_down", 1));
        }
        ctx.global_permit = Some(
            self.active
                .clone()
                .try_acquire_owned()
                .map_err(|_| ApiError::retry(503, "gateway_busy", 1))?,
        );
        if self.shutdown.is_cancelled() {
            return Err(ApiError::retry(503, "shutting_down", 1));
        }
        if path.starts_with("/internal/") {
            return Err(ApiError::new(404, "not_found"));
        }
        if path.starts_with("/auth/") {
            let callback_provider = self.auth.callback_provider(session.req_header().uri.path());
            ctx.route = match path.as_str() {
                "/auth/login" => "auth-login",
                "/auth/me" => "auth-me",
                "/auth/refresh" => "auth-refresh",
                "/auth/logout" => "auth-logout",
                _ if callback_provider.is_some() => "auth-callback",
                _ => "auth-unknown",
            }
            .to_owned();
            if input.content_length.is_some_and(|n| n > 0)
                || session
                    .req_header()
                    .headers
                    .contains_key("transfer-encoding")
            {
                return Err(ApiError::new(400, "auth_body_not_allowed"));
            }
            match (input.method.as_str(), path.as_str(), callback_provider) {
                ("GET", "/auth/login", _) => {
                    let q: LoginQuery =
                        serde_urlencoded::from_str(session.req_header().uri.query().unwrap_or(""))
                            .map_err(|_| ApiError::new(400, "invalid_query"))?;
                    let return_to = crate::input::return_path(
                        q.return_to
                            .as_deref()
                            .or(default_page)
                            .unwrap_or(config::DEFAULT_SPA_PAGE),
                        spa_prefixes,
                    )?;
                    return self
                        .start_login(
                            &input,
                            q.provider.as_deref(),
                            &return_to,
                            login_client.expect("login client"),
                        )
                        .await;
                }
                ("GET", _, Some(callback_provider)) => {
                    let q: CallbackQuery =
                        serde_urlencoded::from_str(session.req_header().uri.query().unwrap_or(""))
                            .map_err(|_| ApiError::new(400, "invalid_callback"))?;
                    if q.state.is_empty()
                        || q.state.len() > 256
                        || !q
                            .state
                            .bytes()
                            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
                    {
                        return Err(ApiError::new(400, "invalid_callback"));
                    }
                    let code: Option<&str> = if q.error.is_some() {
                        None
                    } else {
                        Some(
                            q.code
                                .as_deref()
                                .filter(|v| !v.is_empty() && v.len() <= 4096)
                                .ok_or_else(|| ApiError::new(400, "invalid_callback"))?,
                        )
                    };
                    let binding = input
                        .cookies
                        .get(&transaction_cookie(&q.state))
                        .ok_or_else(|| ApiError::new(401, "login_browser_mismatch"))?;
                    let callback: LoginCallback = self
                        .auth
                        .callback(callback_provider, &q.state, code, binding, q.iss.as_deref())
                        .await?;
                    let result = match callback.completion {
                        Ok(result) => result,
                        Err(error) => {
                            ctx.completed_login_cookie = Some(callback.expired_cookie);
                            return Err(error);
                        }
                    };
                    return Ok(Action::Respond(Response::redirect(
                        result.location,
                        vec![result.session_cookie, callback.expired_cookie],
                    )));
                }
                ("GET", "/auth/me", _)
                | ("POST", "/auth/refresh", _)
                | ("POST", "/auth/logout", _) => {
                    let verified: VerifiedSession = self.verify_session(&input).await?;
                    if input.unsafe_method() {
                        self.check_origin_and_csrf(&input, &verified)?;
                    }
                    let response = match path.as_str() {
                        "/auth/me" => Response::json(self.auth.me(&verified)),
                        "/auth/refresh" => {
                            let cookie = self.auth.refresh(&verified, &ctx.id).await?;
                            let mut r = Response::empty(204);
                            r.headers.push(("set-cookie", cookie));
                            r
                        }
                        _ => {
                            let cookie = self.auth.logout(&verified, &ctx.id).await?;
                            let mut r = Response::empty(204);
                            r.headers.push(("set-cookie", cookie));
                            r
                        }
                    };
                    return Ok(Action::Respond(response));
                }
                (_, "/auth/login" | "/auth/me" | "/auth/refresh" | "/auth/logout", _)
                | (_, _, Some(_)) => return Err(ApiError::new(405, "method_not_allowed")),
                _ => return Err(ApiError::new(404, "not_found")),
            }
        }
        if let Some(relative) = path.strip_prefix(&self.config.assets.url_prefix) {
            ctx.route = "static".to_owned();
            if input.method != Method::GET && input.method != Method::HEAD {
                return Err(ApiError::new(405, "method_not_allowed"));
            }
            return Ok(Action::File(self.files.open(relative, false).await?));
        }
        let mut page_route: Option<(usize, &config::Route)> = None;
        if app_page {
            ctx.route = "spa".to_owned();
            if input.method != Method::GET && input.method != Method::HEAD {
                return Err(ApiError::new(405, "method_not_allowed"));
            }
            // A configured backend may share only the exact authenticated SPA prefix.
            if path != "/" {
                page_route = self.backend_route(&path);
            }
            ctx.backend_page = page_route.is_some();
            if !ctx.backend_page {
                match self.verify_session(&input).await {
                    Ok(_) => {}
                    Err(error) if error.status == 401 => {
                        return self.start_page_login(session, &input, login_client).await;
                    }
                    Err(error) => return Err(error),
                }
                if path != "/" {
                    return Ok(Action::File(
                        self.files
                            .open(&self.config.assets.index_file, true)
                            .await?,
                    ));
                }
            }
        }
        if path == "/" {
            let page: &str = default_page.unwrap_or(config::DEFAULT_SPA_PAGE);
            let destination: String = match session.req_header().uri.query() {
                Some(query) => format!("{page}?{query}"),
                None => page.to_owned(),
            };
            return Ok(Action::Respond(Response::redirect(destination, vec![])));
        }
        if let Some(id) = path.strip_prefix("/storage/files/") {
            ctx.route = "storage".to_owned();
            let cfg = self
                .config
                .storage
                .as_ref()
                .ok_or_else(|| ApiError::new(404, "not_found"))?;
            if session.req_header().uri.query().is_some() {
                return Err(ApiError::new(400, "storage_query_not_allowed"));
            }
            let file_id = FileId::parse(id)?;
            let operation = match input.method {
                Method::PUT => Operation::Upload,
                Method::GET => Operation::Download,
                Method::HEAD => Operation::Head,
                _ => return Err(ApiError::new(405, "method_not_allowed")),
            };
            if operation == Operation::Upload {
                let length = input
                    .content_length
                    .ok_or_else(|| ApiError::new(411, "content_length_required"))?;
                if length > cfg.max_upload_bytes {
                    return Err(ApiError::new(413, "upload_too_large"));
                }
                if session
                    .req_header()
                    .headers
                    .contains_key("content-encoding")
                {
                    return Err(ApiError::new(415, "content_encoding_not_supported"));
                }
                if crate::input::one(&session.req_header().headers, "content-type")?
                    .is_some_and(|v| v.to_ascii_lowercase().starts_with("multipart/"))
                {
                    return Err(ApiError::new(415, "multipart_not_supported"));
                }
            } else {
                check_storage_read_body(session, input.content_length)?;
            }
            let range = crate::input::one(&session.req_header().headers, "range")?
                .map(|r| ByteRange::parse(&r))
                .transpose()?;
            if range.is_some() && operation != Operation::Download {
                return Err(ApiError::new(400, "range_not_allowed"));
            }
            let verified: VerifiedSession = self.verify_session(&input).await?;
            if operation == Operation::Upload {
                self.check_origin_and_csrf(&input, &verified)?;
            }
            self.store
                .token_bucket(
                    &format!("storage:{}", verified.claims.sub),
                    cfg.requests_per_second,
                    cfg.burst,
                )
                .await?;
            let (status, ms) = self
                .hooks
                .as_ref()
                .expect("storage hooks")
                .authorize(
                    &verified.claims.sub,
                    &file_id,
                    operation.hook_name(),
                    &ctx.id,
                )
                .await?;
            ctx.hook_status = status;
            ctx.hook_ms = ms;
            ctx.permit = Some(
                self.storage_slots
                    .clone()
                    .try_acquire_owned()
                    .map_err(|_| ApiError::retry(503, "storage_busy", 1))?,
            );
            if operation != Operation::Head {
                let maximum = if operation == Operation::Upload {
                    cfg.uploads_per_day
                } else {
                    cfg.downloads_per_day
                };
                self.store
                    .daily(
                        &format!(
                            "{}:{}:{}",
                            cfg.namespace,
                            verified.claims.sub,
                            operation.hook_name()
                        ),
                        maximum,
                    )
                    .await?;
            }
            let mut transfer = Transfer {
                file_id,
                operation,
                length: input.content_length,
                range,
                if_match: None,
                body_complete: input.content_length == Some(0) || operation != Operation::Upload,
                committed: false,
                suppress_body: false,
            };
            let deadline = Instant::now() + Duration::from_secs(cfg.total_timeout_seconds);
            ctx.deadline = Some(deadline);
            let storage = self.storage.as_ref().expect("configured storage");
            let range_length =
                tokio::time::timeout_at(deadline.into(), storage.resolve_suffix(&mut transfer))
                    .await
                    .map_err(|_| ApiError::request_deadline())??;
            if let Some(length) = range_length {
                let mut response = Response::empty(416);
                response
                    .headers
                    .push(("content-range", format!("bytes */{length}")));
                return Ok(Action::Respond(response));
            }
            ctx.transfer = Some(transfer);
            session.ignore_downstream_range = true;
            return Ok(Action::Proxy);
        }
        let (index, route) = page_route
            .or_else(|| self.backend_route(&path))
            .ok_or_else(|| ApiError::new(404, "not_found"))?;
        ctx.route = route.id.clone();
        let deadline = ctx.started + self.backends[&route.backend].endpoint.total_timeout();
        ctx.deadline = Some(deadline);
        tokio::time::timeout_at(
            deadline.into(),
            self.prepare_backend(session, ctx, &input, index, route, login_client),
        )
        .await
        .map_err(|_| ApiError::request_deadline())?
    }
    async fn prepare_backend(
        &self,
        session: &mut Session,
        ctx: &mut Context,
        input: &Incoming,
        index: usize,
        route: &config::Route,
        login_client: Option<ApiResult<IpAddr>>,
    ) -> ApiResult<Action> {
        if matches!(input.method, Method::CONNECT | Method::TRACE) {
            return Err(ApiError::new(405, "method_not_allowed"));
        }
        if input
            .content_length
            .is_some_and(|n| n > route.max_body_bytes)
        {
            return Err(ApiError::new(413, "request_too_large"));
        }
        if route.auth_required {
            let verified: VerifiedSession = match self.verify_session(input).await {
                Ok(verified) => verified,
                Err(error) if ctx.backend_page && error.status == 401 => {
                    return self.start_page_login(session, input, login_client).await;
                }
                Err(error) => return Err(error),
            };
            if input.unsafe_method() {
                self.check_origin_and_csrf(input, &verified)?;
            }
            ctx.identity = Some(verified);
        }
        if input.websocket {
            if !route.websocket {
                return Err(ApiError::new(403, "upgrade_denied"));
            }
            input.check_origin(&self.config.server.public_origin)?;
        }
        let subject = ctx
            .identity
            .as_ref()
            .map_or("public", |s| s.claims.sub.as_str());
        self.store
            .token_bucket(
                &format!("{}:{subject}", route.id),
                route.rate.requests_per_second,
                route.rate.burst,
            )
            .await?;
        if route.rate.pool_requests_per_second > 0 {
            self.store
                .token_bucket(
                    &format!("pool:{}", route.pool),
                    route.rate.pool_requests_per_second,
                    route.rate.pool_burst,
                )
                .await?;
        }
        let (permit, ms) = self.pools[&route.pool]
            .acquire(
                session,
                route.queue,
                ctx.identity.as_ref().map(|s| s.claims.exp),
                &self.shutdown,
            )
            .await?;
        ctx.permit = Some(permit);
        ctx.queued_ms = ms;
        ctx.route_index = Some(index);
        Ok(Action::Proxy)
    }
    async fn send(
        &self,
        session: &mut Session,
        ctx: &mut Context,
        response: Response,
    ) -> pingora::Result<bool> {
        ctx.status = response.status;
        let mut header = ResponseHeader::build(response.status, None)?;
        header.insert_header("content-length", response.body.len().to_string())?;
        header.insert_header("content-type", response.content_type)?;
        header.insert_header("cache-control", "no-store")?;
        header.insert_header("x-content-type-options", "nosniff")?;
        header.insert_header("referrer-policy", "no-referrer")?;
        header.insert_header("x-request-id", ctx.id.as_str())?;
        for (name, value) in response.headers {
            header.append_header(name, value)?;
        }
        let no_body = response.body.is_empty() || session.req_header().method == Method::HEAD;
        session
            .write_response_header(Box::new(header), no_body)
            .await?;
        if !no_body {
            ctx.bytes_out = response.body.len() as u64;
            session
                .write_response_body(Some(Bytes::from(response.body)), true)
                .await?;
        }
        Ok(true)
    }
    async fn reject(
        &self,
        session: &mut Session,
        ctx: &mut Context,
        error: ApiError,
    ) -> pingora::Result<bool> {
        ctx.error = Some(error.clone());
        if error.status == 499 {
            ctx.status = 499;
            session.shutdown().await;
            return Ok(true);
        }
        session.set_close_on_response_before_downstream_finish(true);
        let mut headers = vec![];
        if let Some(seconds) = error.retry_after {
            headers.push(("retry-after", seconds.to_string()));
        }
        if let Some(cookie) = ctx.completed_login_cookie.take() {
            headers.push(("set-cookie", cookie));
        }
        let (content_type, body) =
            if error.code == "login_cancelled" && accepts_document(&session.req_header().headers) {
                headers.push(("content-security-policy", CANCELLED_DOCUMENT_CSP.to_owned()));
                (
                    "text/html; charset=utf-8",
                    cancellation_document().into_bytes(),
                )
            } else {
                (JSON_CONTENT_TYPE, error.json(&ctx.id))
            };
        self.send(
            session,
            ctx,
            Response {
                status: error.status,
                content_type,
                body,
                headers,
            },
        )
        .await
    }
    fn protocol_error(ctx: &mut Context, error: ApiError) -> Box<pingora::Error> {
        let code = error.status;
        ctx.error = Some(error);
        pingora::Error::new(pingora::ErrorType::HTTPStatus(code))
    }
    fn body_idle(&self) -> Duration {
        Duration::from_secs(self.config.server.body_idle_seconds)
    }
    fn apply_deadline(&self, session: &mut Session, ctx: &mut Context) -> pingora::Result<()> {
        if let Some(deadline) = ctx.deadline {
            let remaining = remaining_time(deadline).map_err(|e| Self::protocol_error(ctx, e))?;
            let permitted_wait = self.body_idle().min(remaining);
            session.set_read_timeout(Some(permitted_wait));
            session.set_write_timeout(Some(permitted_wait));
        }
        Ok(())
    }
    async fn send_file(
        &self,
        session: &mut Session,
        ctx: &mut Context,
        mut file: StaticFile,
    ) -> pingora::Result<bool> {
        let mut header = ResponseHeader::build(200, None)?;
        header.insert_header("content-length", file.length.to_string())?;
        header.insert_header("content-type", file.mime)?;
        header.insert_header("cache-control", file.cache)?;
        header.insert_header("x-content-type-options", "nosniff")?;
        header.insert_header("referrer-policy", "no-referrer")?;
        header.insert_header("content-security-policy","default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")?;
        header.insert_header("x-request-id", ctx.id.as_str())?;
        ctx.status = 200;
        let no_body = session.req_header().method == Method::HEAD || file.length == 0;
        session
            .write_response_header(Box::new(header), no_body)
            .await?;
        if !no_body {
            let mut buffer = vec![0u8; 64 * 1024];
            let mut remaining = file.length;
            while remaining > 0 {
                let read = file
                    .file
                    .read(&mut buffer)
                    .await
                    .map_err(|_| pingora::Error::new(pingora::ErrorType::InternalError))?;
                if read == 0 {
                    return Err(pingora::Error::new(pingora::ErrorType::InternalError));
                }
                remaining = remaining.saturating_sub(read as u64);
                ctx.bytes_out += read as u64;
                session
                    .write_response_body(
                        Some(Bytes::copy_from_slice(&buffer[..read])),
                        remaining == 0,
                    )
                    .await?;
            }
        }
        Ok(true)
    }
}

#[async_trait]
impl ProxyHttp for Gateway {
    type CTX = Context;

    fn downstream_h1_header_timeout(&self) -> Option<Duration> {
        Some(Duration::from_secs(
            self.config.server.http1_header_timeout_seconds,
        ))
    }

    fn upstream_deadline(&self, ctx: &Context) -> Option<Instant> {
        ctx.deadline
    }

    fn defer_upstream_read_timeout(&self, ctx: &Context) -> bool {
        ctx.deadline.is_some()
    }

    fn new_ctx(&self) -> Context {
        Context {
            id: format!("r_{}", crypto::random_id()),
            route: "unmatched".to_owned(),
            started: Instant::now(),
            input: None,
            identity: None,
            route_index: None,
            backend_page: false,
            completed_login_cookie: None,
            transfer: None,
            permit: None,
            global_permit: None,
            deadline: None,
            queued_ms: 0,
            hook_ms: 0,
            hook_status: 0,
            upstream_started: None,
            bytes_in: 0,
            bytes_out: 0,
            status: 0,
            error: None,
        }
    }
    async fn request_filter(
        &self,
        session: &mut Session,
        ctx: &mut Context,
    ) -> pingora::Result<bool> {
        session.set_read_timeout(Some(self.body_idle()));
        session.set_write_timeout(Some(self.body_idle()));
        let header = session.req_header();
        if header
            .uri
            .path_and_query()
            .is_some_and(|value| value.as_str().len() > 8192)
        {
            return self
                .reject(session, ctx, ApiError::new(414, "uri_too_large"))
                .await;
        }
        match Incoming::parse(
            &header.method,
            header.uri.path(),
            &header.headers,
            self.config.server.max_header_bytes,
        ) {
            Ok(input) => ctx.input = Some(input),
            Err(error) => return self.reject(session, ctx, error).await,
        }
        match self.prepare(session, ctx).await {
            Ok(Action::Respond(response)) => self.send(session, ctx, response).await,
            Ok(Action::File(file)) => self.send_file(session, ctx, file).await,
            Ok(Action::Proxy) => Ok(false),
            Err(error) => self.reject(session, ctx, error).await,
        }
    }
    async fn upstream_peer(
        &self,
        _session: &mut Session,
        ctx: &mut Context,
    ) -> pingora::Result<Box<HttpPeer>> {
        ctx.upstream_started = Some(Instant::now());
        let endpoint = if ctx.transfer.is_some() {
            &self.storage.as_ref().expect("storage configured").endpoint
        } else {
            let route = &self.config.routes[ctx.route_index.expect("route selected")];
            &self.backends[&route.backend].endpoint
        };
        endpoint
            .peer(ctx.deadline.expect("forwarded request deadline"))
            .await
            .map_err(|e| Self::protocol_error(ctx, e))
    }
    async fn upstream_request_filter(
        &self,
        session: &mut Session,
        request: &mut RequestHeader,
        ctx: &mut Context,
    ) -> pingora::Result<()> {
        self.apply_deadline(session, ctx)?;
        if let Some(transfer) = &ctx.transfer {
            let continue_upload = transfer.operation == Operation::Upload
                && transfer.length.is_some_and(|length| length > 0)
                && is_expect_continue_req(session.req_header());
            *request = self
                .storage
                .as_ref()
                .expect("storage")
                .request(transfer, Utc::now())
                .map_err(|e| Self::protocol_error(ctx, e))?;
            // Provider requests are built afresh. The gateway owns the interim
            // response once authentication, admission and signing have succeeded.
            if continue_upload {
                session.write_continue_response().await?;
            }
        } else {
            let route = &self.config.routes[ctx.route_index.expect("route selected")];
            let backend = &self.backends[&route.backend];
            headers::backend_request_headers(
                request,
                ctx.input.as_ref().expect("input"),
                route,
                ctx.identity.as_ref().map(|s| s.claims.sub.as_str()),
                &ctx.id,
                &backend.secret,
                &self.origin,
            )?;
            request.insert_header("host", backend.endpoint.authority())?;
        }
        Ok(())
    }
    async fn request_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        end: bool,
        ctx: &mut Context,
    ) -> pingora::Result<()> {
        self.apply_deadline(session, ctx)?;
        let n = body.as_ref().map_or(0, |b| b.len()) as u64;
        ctx.bytes_in = ctx
            .bytes_in
            .checked_add(n)
            .ok_or_else(|| pingora::Error::new(pingora::ErrorType::HTTPStatus(413)))?;
        if let Some(transfer) = &mut ctx.transfer {
            if transfer.operation == Operation::Upload {
                let length: u64 = transfer.length.expect("upload length");
                if ctx.bytes_in > length {
                    return Err(Self::protocol_error(
                        ctx,
                        ApiError::new(413, "upload_too_large"),
                    ));
                }
                if end && ctx.bytes_in != length {
                    return Err(Self::protocol_error(
                        ctx,
                        ApiError::new(400, "content_length_mismatch"),
                    ));
                }
                transfer.body_complete = end;
            } else if n != 0 {
                return Err(Self::protocol_error(
                    ctx,
                    ApiError::new(400, "body_not_allowed"),
                ));
            }
        } else if let Some(i) = ctx.route_index {
            if ctx.bytes_in > self.config.routes[i].max_body_bytes {
                return Err(Self::protocol_error(
                    ctx,
                    ApiError::new(413, "request_too_large"),
                ));
            }
        }
        Ok(())
    }
    async fn upstream_response_filter(
        &self,
        session: &mut Session,
        response: &mut ResponseHeader,
        ctx: &mut Context,
    ) -> pingora::Result<()> {
        self.apply_deadline(session, ctx)?;
        // 100 Continue / 103 Early Hints are not a final storage result.
        if response.status.is_informational() && response.status.as_u16() != 101 {
            return Ok(());
        }
        if let Some(transfer) = &mut ctx.transfer {
            let status = response.status.as_u16();
            let provider = self.storage.as_ref().expect("storage");
            if transfer.operation == Operation::Upload {
                transfer.committed = provider.is_commit(status) && transfer.body_complete;
                let output = if transfer.committed {
                    201
                } else if (200..300).contains(&status) {
                    502
                } else {
                    storage::normalize_status(status)
                };
                *response = ResponseHeader::build(output, None)?;
                response.insert_header("content-length", "0")?;
                if transfer.committed {
                    response.insert_header(
                        "location",
                        format!("/storage/files/{}", transfer.file_id.as_str()),
                    )?;
                }
                transfer.suppress_body = true;
            } else {
                // Some emulators report a successful but empty partial response
                // for an unsatisfiable range. A satisfied byte range is nonempty.
                let empty_partial = status == 206
                    && transfer.range.is_some()
                    && response
                        .headers
                        .get("content-length")
                        .is_some_and(|value| value.as_bytes() == b"0");
                let output = if empty_partial {
                    416
                } else if transfer.if_match.is_some() && status == 200 {
                    502
                } else {
                    storage::normalize_status(status)
                };
                if !matches!(output, 200 | 206 | 304) {
                    let range = if empty_partial {
                        response
                            .headers
                            .get("content-range")
                            .and_then(|value| value.to_str().ok())
                            .and_then(|value| value.rsplit_once('/'))
                            .and_then(|(_, total)| total.parse::<u64>().ok())
                            .and_then(|total| {
                                http::HeaderValue::from_str(&format!("bytes */{total}")).ok()
                            })
                    } else if output == 416 {
                        response.headers.get("content-range").cloned()
                    } else {
                        None
                    };
                    *response = ResponseHeader::build(output, None)?;
                    response.insert_header("content-length", "0")?;
                    if let Some(value) = range {
                        response.insert_header("content-range", value)?;
                    }
                    transfer.suppress_body = true;
                } else {
                    let allowed = [
                        "content-length",
                        "content-range",
                        "accept-ranges",
                        "etag",
                        "last-modified",
                    ];
                    let remove: Vec<_> = response
                        .headers
                        .keys()
                        .filter(|k| !allowed.contains(&k.as_str()))
                        .map(ToString::to_string)
                        .collect();
                    for key in remove {
                        response.remove_header(key.as_str());
                    }
                    response.insert_header("content-type", "application/octet-stream")?;
                    response.insert_header(
                        "content-disposition",
                        format!("attachment; filename=\"{}.bin\"", transfer.file_id.as_str()),
                    )?;
                }
            }
            response.insert_header("cache-control", "private, no-store")?;
            response.insert_header("x-content-type-options", "nosniff")?;
        } else {
            headers::filter_response_header(response)?;
            if ctx.backend_page
                && response
                    .headers
                    .get("content-type")
                    .and_then(|value| value.to_str().ok())
                    .and_then(|value| value.split(';').next())
                    .is_some_and(|mime| mime.trim().eq_ignore_ascii_case("text/html"))
            {
                response.insert_header("cache-control", "no-store")?;
            }
        }
        response.insert_header("x-request-id", ctx.id.as_str())?;
        ctx.status = response.status.as_u16();
        Ok(())
    }
    fn response_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        _end: bool,
        ctx: &mut Context,
    ) -> pingora::Result<Option<Duration>> {
        self.apply_deadline(session, ctx)?;
        if ctx.transfer.as_ref().is_some_and(|t| t.suppress_body) {
            *body = None;
        }
        ctx.bytes_out += body.as_ref().map_or(0, |b| b.len()) as u64;
        Ok(None)
    }
    fn error_while_proxy(
        &self,
        _peer: &HttpPeer,
        _session: &mut Session,
        mut error: Box<pingora::Error>,
        _ctx: &mut Context,
        _reused: bool,
    ) -> Box<pingora::Error> {
        error.set_retry(false);
        error
    }
    fn fail_to_connect(
        &self,
        _session: &mut Session,
        _peer: &HttpPeer,
        _ctx: &mut Context,
        mut error: Box<pingora::Error>,
    ) -> Box<pingora::Error> {
        error.set_retry(false);
        error
    }
    async fn fail_to_proxy(
        &self,
        session: &mut Session,
        error: &pingora::Error,
        ctx: &mut Context,
    ) -> FailToProxy {
        let safe = ctx
            .error
            .clone()
            .unwrap_or_else(|| ApiError::from_proxy_failure(error, ctx.deadline));
        let status = safe.status;
        let final_response_started = session.response_written().is_some_and(|header| {
            !header.status.is_informational()
                || header.status == http::StatusCode::SWITCHING_PROTOCOLS
        });
        if !final_response_started {
            session.set_keepalive(None);
            session.set_write_timeout(Some(self.body_idle()));
            let _ = self.reject(session, ctx, safe).await;
        } else {
            ctx.error = Some(safe);
            session.shutdown().await;
        }
        FailToProxy {
            error_code: status,
            can_reuse_downstream: false,
        }
    }
    fn request_summary(&self, _session: &Session, ctx: &Context) -> String {
        format!("request_id={} route={}", ctx.id, ctx.route)
    }
    fn suppress_error_log(
        &self,
        _session: &Session,
        _ctx: &Context,
        _error: &pingora::Error,
    ) -> bool {
        true
    }
    fn suppress_proxy_warn_log(
        &self,
        _session: &Session,
        _ctx: &Context,
        _error: &pingora::Error,
        _context: ProxyWarnLogContext,
    ) -> bool {
        true
    }
    async fn logging(
        &self,
        session: &mut Session,
        error: Option<&pingora::Error>,
        ctx: &mut Context,
    ) {
        // Upload commitment does not depend on the browser receiving our response.
        if let Some(t) = &ctx.transfer {
            if t.committed {
                self.hooks
                    .as_ref()
                    .expect("storage hooks")
                    .completed(Completion::new(&t.file_id, ctx.bytes_in, &ctx.id));
            }
        }
        ctx.permit.take();
        let status = session
            .response_written()
            .map(|r| r.status.as_u16())
            .unwrap_or(ctx.status);
        let error_code = ctx
            .error
            .as_ref()
            .map(|e| e.code)
            .unwrap_or(if error.is_some() { "stream_failed" } else { "" });
        if !error_code.is_empty() {
            let event = match ctx.route.as_str() {
                "auth-login" | "auth-callback" => Some("oidc_failed"),
                "auth-refresh" => Some("refresh_failed"),
                _ => None,
            };
            if let Some(event) = event {
                tracing::info!(event, request_id = %ctx.id, route_id = %ctx.route, status, error_code);
            }
        }
        let method = ctx.input.as_ref().map_or("UNKNOWN", |i| i.method.as_str());
        tracing::info!(event="access",request_id=%ctx.id,route_id=%ctx.route,method,status,
            duration_ms=ctx.started.elapsed().as_millis() as u64,queue_wait_ms=ctx.queued_ms,
            upstream_ms=ctx.upstream_started.map(|t|t.elapsed().as_millis() as u64).unwrap_or(0),
            bytes_received=ctx.bytes_in,bytes_sent=ctx.bytes_out,hook_status=ctx.hook_status,hook_duration_ms=ctx.hook_ms,
            error_code,result=if error_code.is_empty(){"completed"}else{"failed"});
        ctx.global_permit.take();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    use http::HeaderValue;
    use sha2::{Digest, Sha256};

    #[test]
    fn cancellation_document_requires_interactive_navigation_that_accepts_html() {
        let mut headers = HeaderMap::new();
        headers.insert(
            ACCEPT,
            HeaderValue::from_static("text/html,application/xhtml+xml,*/*;q=0.8"),
        );
        assert!(!accepts_document(&headers));

        headers.insert("sec-fetch-mode", HeaderValue::from_static("navigate"));
        headers.insert("sec-fetch-dest", HeaderValue::from_static("iframe"));
        assert!(!accepts_document(&headers));
        headers.insert("sec-fetch-dest", HeaderValue::from_static("document"));
        assert!(accepts_document(&headers));

        headers.insert(ACCEPT, HeaderValue::from_static("application/json,*/*"));
        assert!(!accepts_document(&headers));
        headers.insert(ACCEPT, HeaderValue::from_static("text/html;q=0,*/*"));
        assert!(!accepts_document(&headers));
    }

    #[test]
    fn cancellation_document_csp_hash_matches_served_stylesheet() {
        let page = cancellation_document();
        assert!(page.contains("class=\"nui-button nui-button--secondary\" href=\"/auth/login\""));
        assert!(!page.contains("__NOTELLIGENT_UI__"));
        let (_, tail) = page.split_once("<style>").expect("inline stylesheet");
        let (stylesheet, _) = tail.split_once("</style>").expect("stylesheet end");
        assert!(stylesheet.contains(include_str!(
            "../public/vendor/notelligent-ui/notelligent-ui.css"
        )));
        assert!(!page.contains("<link"));
        let hash = STANDARD.encode(Sha256::digest(stylesheet.as_bytes()));
        assert!(CANCELLED_DOCUMENT_CSP.ends_with(&format!("; style-src 'sha256-{hash}'")));
    }
}
