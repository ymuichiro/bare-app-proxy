use crate::{
    config,
    crypto::{self, Csrf, Vault},
    error::{ApiError, ApiResult},
    store::{RefreshClaim, Store, REFRESH_LEASE_MS},
};
use chrono::Utc;
use jsonwebtoken::{Algorithm, DecodingKey, EncodingKey, Header, Validation};
use openidconnect::{
    core::{
        CoreAuthDisplay, CoreAuthPrompt, CoreAuthenticationFlow, CoreErrorResponseType,
        CoreGenderClaim, CoreJsonWebKey, CoreJweContentEncryptionAlgorithm,
        CoreJwsSigningAlgorithm, CoreProviderMetadata, CoreRevocableToken,
        CoreRevocationErrorResponse, CoreTokenIntrospectionResponse, CoreTokenType,
    },
    AccessToken, AccessTokenHash, AdditionalClaims, AuthorizationCode, ClientId, ClientSecret,
    CsrfToken, EmptyExtraTokenFields, EndpointMaybeSet, EndpointNotSet, EndpointSet, IdToken,
    IdTokenClaims, IdTokenFields, IssuerUrl, Nonce, OAuth2TokenResponse, PkceCodeChallenge,
    PkceCodeVerifier, RedirectUrl, RefreshToken, RequestTokenError, Scope, StandardErrorResponse,
    StandardTokenResponse, TokenResponse,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    net::IpAddr,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::{Mutex, Semaphore};

pub const SESSION_COOKIE: &str = "__Host-session";
pub const LOGIN_COOKIE_PREFIX: &str = "__Host-bap-login-";
const CALLBACK_PATH: &str = "/auth/callback";
const JWT_TYPE: &str = "bap-session+jwt";

// The library's OIDC core aliases discard additional JWT claims.
#[derive(Clone, Debug, Deserialize, Serialize)]
struct IdTokenTiming {
    nbf: Option<f64>,
}
impl AdditionalClaims for IdTokenTiming {}

type ProviderIdToken = IdToken<
    IdTokenTiming,
    CoreGenderClaim,
    CoreJweContentEncryptionAlgorithm,
    CoreJwsSigningAlgorithm,
>;
type ProviderIdTokenClaims = IdTokenClaims<IdTokenTiming, CoreGenderClaim>;
type ProviderTokenFields = IdTokenFields<
    IdTokenTiming,
    EmptyExtraTokenFields,
    CoreGenderClaim,
    CoreJweContentEncryptionAlgorithm,
    CoreJwsSigningAlgorithm,
>;
type Client = openidconnect::Client<
    IdTokenTiming,
    CoreAuthDisplay,
    CoreGenderClaim,
    CoreJweContentEncryptionAlgorithm,
    CoreJsonWebKey,
    CoreAuthPrompt,
    StandardErrorResponse<CoreErrorResponseType>,
    StandardTokenResponse<ProviderTokenFields, CoreTokenType>,
    CoreTokenIntrospectionResponse,
    CoreRevocableToken,
    CoreRevocationErrorResponse,
    EndpointSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointMaybeSet,
    EndpointMaybeSet,
>;

#[derive(Clone, Serialize, Deserialize)]
pub struct SessionClaims {
    pub iss: String,
    pub aud: String,
    pub sub: String,
    pub sid: String,
    pub iat: i64,
    pub exp: i64,
    pub absolute_exp: i64,
}
impl SessionClaims {
    fn decode(
        token: &str,
        verifying: &BTreeMap<String, DecodingKey>,
        issuer: &str,
        audience: &str,
        now: i64,
    ) -> ApiResult<Self> {
        let invalid = || ApiError::new(401, "session_invalid");
        let header = jsonwebtoken::decode_header(token).map_err(|_| invalid())?;
        if header.alg != Algorithm::HS256 || header.typ.as_deref() != Some(JWT_TYPE) {
            return Err(invalid());
        }
        let key = header
            .kid
            .as_ref()
            .and_then(|kid| verifying.get(kid))
            .ok_or_else(invalid)?;
        let mut validation = Validation::new(Algorithm::HS256);
        validation.set_issuer(&[issuer]);
        validation.set_audience(&[audience]);
        validation.set_required_spec_claims(&["exp", "iss", "aud", "sub"]);
        // Compare both deadlines with the same instant used by the session store.
        // The library's default expiry comparison permits equality at exp.
        validation.validate_exp = false;
        let claims = jsonwebtoken::decode::<Self>(token, key, &validation)
            .map_err(|_| invalid())?
            .claims;
        if claims.exp <= now || claims.exp > claims.absolute_exp || claims.iat >= claims.exp {
            return Err(invalid());
        }
        Ok(claims)
    }
}
#[derive(Clone, Serialize, Deserialize)]
pub struct SessionRecord {
    pub principal: String,
    pub provider: String,
    pub issuer: String,
    pub subject: String,
    pub display_name: Option<String>,
    pub absolute_exp: i64,
    pub refresh_token: Option<String>, // AES-GCM ciphertext, not a token usable at the IdP.
    pub login_nonce: String,
    pub version: u64,
}
/// Produced exactly once at the HTTP authentication boundary.
pub struct VerifiedSession {
    pub claims: SessionClaims,
    pub record: SessionRecord,
    raw: String,
}
#[derive(Serialize, Deserialize)]
struct Transaction {
    provider: String,
    nonce: String,
    verifier: String,
    binding_hash: String,
    return_to: String,
}
struct Provider {
    cfg: config::Provider,
    issuer: String,
    client_id: String,
    secret: String,
    redirect: String,
    http: reqwest::Client,
    cached: Mutex<Option<(Instant, Client)>>,
    development: bool,
}
impl Provider {
    async fn client(&self) -> ApiResult<Client> {
        let mut cache = self.cached.lock().await;
        if let Some((at, client)) = &*cache {
            if at.elapsed() < Duration::from_secs(300) {
                return Ok(client.clone());
            }
        }
        let failed = || ApiError::new(503, "identity_provider_unavailable");
        let http = self.http.clone();
        let development = self.development;
        let metadata = CoreProviderMetadata::discover_async(
            IssuerUrl::new(self.issuer.clone()).map_err(|_| failed())?,
            &move |request| {
                let http = http.clone();
                async move { limited_http(&http, request, development).await }
            },
        )
        .await
        .map_err(|_| failed())?;
        // Discovery is trusted only for the configured issuer. No user-controlled endpoint.
        for u in [
            Some(metadata.authorization_endpoint().url()),
            metadata.token_endpoint().map(|v| v.url()),
            Some(metadata.jwks_uri().url()),
        ]
        .into_iter()
        .flatten()
        {
            if u.scheme() != "https" && !(self.development && u.scheme() == "http") {
                return Err(failed());
            }
        }
        let client = openidconnect::Client::from_provider_metadata(
            metadata,
            ClientId::new(self.client_id.clone()),
            Some(ClientSecret::new(self.secret.clone())),
        )
        .set_redirect_uri(RedirectUrl::new(self.redirect.clone()).map_err(|_| failed())?);
        tracing::info!(event = "oidc_keys_loaded", provider = %self.cfg.id, refreshed = cache.is_some());
        *cache = Some((Instant::now(), client.clone()));
        Ok(client)
    }
}

pub struct Auth {
    providers: BTreeMap<String, Provider>,
    store: Store,
    vault: Vault,
    pub csrf: Csrf,
    issuer: String,
    audience: String,
    jwt_ttl: i64,
    idle_ttl: i64,
    absolute_ttl: i64,
    signing_id: String,
    signing: EncodingKey,
    verifying: BTreeMap<String, DecodingKey>,
    slots: Arc<Semaphore>,
    callback_slots: Semaphore,
    login_burst: u32,
    login_key: Vec<u8>,
}
pub struct LoginStart {
    pub location: String,
    pub cookie: String,
}
pub struct LoginCallback {
    pub completion: ApiResult<LoginComplete>,
    pub expired_cookie: String,
}
pub struct LoginComplete {
    pub location: String,
    pub session_cookie: String,
}

impl Auth {
    pub async fn new(
        cfg: &config::Auth,
        server: &config::Server,
        store: Store,
    ) -> anyhow::Result<Self> {
        let s = &cfg.session;
        let signing_bytes = crypto::secret_from_env(&s.signing_key_env)?;
        let mut verifying = BTreeMap::new();
        verifying.insert(
            s.signing_key_id.clone(),
            DecodingKey::from_secret(&signing_bytes)?,
        );
        for (id, env) in &s.previous_signing_keys {
            verifying.insert(
                id.clone(),
                DecodingKey::from_secret(&crypto::secret_from_env(env)?)?,
            );
        }
        let mut providers = BTreeMap::new();
        for p in &cfg.providers {
            let callback_path = if cfg.providers.len() == 1 {
                CALLBACK_PATH.to_owned()
            } else {
                format!("{CALLBACK_PATH}/{}", p.id)
            };
            let provider = Provider {
                cfg: p.clone(),
                issuer: config::env(&p.issuer_env)?,
                client_id: config::env(&p.client_id_env)?,
                secret: config::env(&p.client_secret_env)?,
                redirect: format!("{}{callback_path}", server.public_origin),
                http: reqwest::Client::builder()
                    .redirect(reqwest::redirect::Policy::none())
                    .timeout(Duration::from_millis(p.timeout_ms))
                    .connect_timeout(Duration::from_millis(p.timeout_ms))
                    .pool_max_idle_per_host(4)
                    .build()?,
                cached: Mutex::new(None),
                development: server.development,
            };
            provider
                .client()
                .await
                .map_err(|e| anyhow::anyhow!("OIDC startup failed for {}: {}", p.id, e.code))?;
            providers.insert(p.id.clone(), provider);
        }
        let csrf_key = crypto::secret_from_env(&cfg.csrf_secret_env)?;
        Ok(Self {
            providers,
            store,
            vault: Vault::new(&crypto::secret_from_env(&s.refresh_encryption_key_env)?),
            csrf: Csrf::new(csrf_key, cfg.csrf_ttl_seconds),
            issuer: s.issuer.clone(),
            audience: s.audience.clone(),
            jwt_ttl: s.jwt_ttl_seconds,
            idle_ttl: s.idle_ttl_seconds,
            absolute_ttl: s.absolute_ttl_seconds,
            signing_id: s.signing_key_id.clone(),
            signing: EncodingKey::from_secret(&signing_bytes)?,
            verifying,
            slots: Arc::new(Semaphore::new(cfg.max_in_flight)),
            callback_slots: Semaphore::new(cfg.max_in_flight),
            login_burst: cfg.login_burst,
            login_key: crypto::hmac(&csrf_key, b"bare-app-proxy/login-admission/v1"),
        })
    }
    pub fn default_provider(&self) -> &str {
        self.providers
            .keys()
            .next()
            .expect("at least one configured OIDC provider")
    }
    pub fn callback_provider(&self, path: &str) -> Option<&str> {
        if self.providers.len() == 1 {
            return self
                .providers
                .keys()
                .next()
                .filter(|_| path == CALLBACK_PATH)
                .map(String::as_str);
        }
        let id = path.strip_prefix(CALLBACK_PATH)?.strip_prefix('/')?;
        self.providers.get_key_value(id).map(|(id, _)| id.as_str())
    }
    pub async fn begin(
        &self,
        provider_id: &str,
        return_to: &str,
        address: IpAddr,
    ) -> ApiResult<LoginStart> {
        let p = self
            .providers
            .get(provider_id)
            .ok_or_else(|| ApiError::new(400, "unknown_provider"))?;
        let client = hex::encode(crypto::hmac(
            &self.login_key,
            address.to_string().as_bytes(),
        ));
        self.store
            .login_admission(&client, self.login_burst)
            .await?;
        let _slot = self
            .slots
            .try_acquire()
            .map_err(|_| ApiError::retry(503, "auth_busy", 1))?;
        let client = p.client().await?;
        let (challenge, verifier) = PkceCodeChallenge::new_random_sha256();
        let mut request = client
            .authorize_url(
                CoreAuthenticationFlow::AuthorizationCode,
                CsrfToken::new_random,
                Nonce::new_random,
            )
            .set_pkce_challenge(challenge);
        for scope in &p.cfg.scopes {
            if scope != "openid" {
                request = request.add_scope(Scope::new(scope.clone()));
            }
        }
        let (url, state, nonce) = request.url();
        let binding = crypto::random_id();
        let txn = Transaction {
            provider: provider_id.to_owned(),
            nonce: nonce.secret().to_owned(),
            verifier: verifier.secret().to_owned(),
            binding_hash: crypto::digest(binding.as_bytes()),
            return_to: return_to.to_owned(),
        };
        let key = self.store.key("oidc", state.secret());
        let sealed = self.vault.seal(
            &key,
            &serde_json::to_string(&txn).expect("transaction serializes"),
        )?;
        self.store
            .put(&key, &sealed, p.cfg.transaction_ttl_seconds)
            .await?;
        Ok(LoginStart {
            location: url.to_string(),
            cookie: make_cookie(
                &transaction_cookie(state.secret()),
                &binding,
                p.cfg.transaction_ttl_seconds as i64,
            ),
        })
    }
    pub async fn callback(
        &self,
        callback_provider: &str,
        state: &str,
        code: Option<&str>,
        browser_binding: &str,
        callback_issuer: Option<&str>,
    ) -> ApiResult<LoginCallback> {
        let invalid = || ApiError::new(401, "login_transaction_invalid");
        let key = self.store.key("oidc", state);
        let stored = self.store.get(&key).await?.ok_or_else(invalid)?;
        let txn: Transaction =
            serde_json::from_str(&self.vault.open(&key, &stored)?).map_err(|_| invalid())?;
        if txn.provider != callback_provider
            || txn.binding_hash != crypto::digest(browser_binding.as_bytes())
        {
            return Err(invalid());
        }
        let p = self.providers.get(&txn.provider).ok_or_else(invalid)?;
        if callback_issuer.is_some_and(|iss| iss != p.issuer) {
            return Err(invalid());
        }
        // Cancellation does not contact the provider or need a token-exchange slot.
        let _slot = code
            .map(|_| {
                self.callback_slots
                    .try_acquire()
                    .map_err(|_| ApiError::retry(503, "auth_busy", 1))
            })
            .transpose()?;
        if !self.store.take_if_equal(&key, &stored).await? {
            return Err(invalid());
        }
        let completion: ApiResult<LoginComplete> = match code {
            Some(code) => self.complete_login(p, txn, code).await,
            None => Err(ApiError::new(401, "login_cancelled")),
        };
        Ok(LoginCallback {
            completion,
            expired_cookie: make_cookie(&transaction_cookie(state), "", 0),
        })
    }

    async fn complete_login(
        &self,
        p: &Provider,
        txn: Transaction,
        code: &str,
    ) -> ApiResult<LoginComplete> {
        let client = p.client().await?;
        let http = p.http.clone();
        let development = p.development;
        let response = client
            .exchange_code(AuthorizationCode::new(code.to_owned()))
            .map_err(|_| ApiError::new(401, "login_transaction_invalid"))?
            .set_pkce_verifier(PkceCodeVerifier::new(txn.verifier))
            .request_async(&move |request| {
                let http = http.clone();
                async move { limited_http(&http, request, development).await }
            })
            .await
            .map_err(|error| match error {
                RequestTokenError::Request(transport) => transport,
                _ => ApiError::new(401, "oidc_exchange_failed"),
            })?;
        let id_token = response
            .id_token()
            .ok_or_else(|| ApiError::new(401, "id_token_missing"))?;
        let verifier = client
            .id_token_verifier()
            .set_allowed_algs([CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256]);
        let nonce = Nonce::new(txn.nonce.clone());
        let claims = id_token
            .claims(&verifier, &nonce)
            .map_err(|_| ApiError::new(401, "id_token_invalid"))?;
        verify_id_token_binding(&client, id_token, claims, response.access_token())?;
        let principal = crypto::principal_id(claims.issuer().as_str(), claims.subject().as_str());
        let display_name = claims
            .name()
            .and_then(|names| names.get(None))
            .map(|name| name.as_str().chars().take(200).collect());
        let sid = crypto::random_id();
        let now = Utc::now().timestamp();
        let record = SessionRecord {
            principal,
            provider: txn.provider,
            issuer: claims.issuer().as_str().to_owned(),
            subject: claims.subject().as_str().to_owned(),
            display_name,
            absolute_exp: now + self.absolute_ttl,
            refresh_token: response
                .refresh_token()
                .map(|r| self.vault.seal(&sid, r.secret()))
                .transpose()?,
            login_nonce: txn.nonce,
            version: 1,
        };
        self.store
            .session_save(
                &sid,
                &serde_json::to_string(&record).expect("session serializes"),
                self.idle_ttl.min(self.absolute_ttl),
            )
            .await?;
        let jwt = self.issue(&sid, &record, now)?;
        Ok(LoginComplete {
            location: txn.return_to,
            session_cookie: make_cookie(SESSION_COOKIE, &jwt, self.jwt_ttl),
        })
    }
    fn issue(&self, sid: &str, record: &SessionRecord, now: i64) -> ApiResult<String> {
        let claims = SessionClaims {
            iss: self.issuer.clone(),
            aud: self.audience.clone(),
            sub: record.principal.clone(),
            sid: sid.to_owned(),
            iat: now,
            exp: (now + self.jwt_ttl).min(record.absolute_exp),
            absolute_exp: record.absolute_exp,
        };
        let mut header = Header::new(Algorithm::HS256);
        header.typ = Some(JWT_TYPE.to_owned());
        header.kid = Some(self.signing_id.clone());
        jsonwebtoken::encode(&header, &claims, &self.signing)
            .map_err(|_| ApiError::new(500, "session_issue_failed"))
    }
    pub async fn verify(&self, token: &str) -> ApiResult<VerifiedSession> {
        let invalid = || ApiError::new(401, "session_invalid");
        let now = Utc::now().timestamp();
        let claims =
            SessionClaims::decode(token, &self.verifying, &self.issuer, &self.audience, now)?;
        let raw = self
            .store
            .session_load_touch(&claims.sid, self.idle_ttl.min(claims.absolute_exp - now))
            .await?
            .ok_or_else(invalid)?;
        let record: SessionRecord =
            serde_json::from_str(&raw).map_err(|_| ApiError::new(503, "session_store_invalid"))?;
        // The store is a separate trust/state boundary, not a second JWT validation.
        if record.principal != claims.sub || record.absolute_exp <= now {
            return Err(invalid());
        }
        Ok(VerifiedSession {
            claims,
            record,
            raw,
        })
    }
    pub fn me(&self, session: &VerifiedSession) -> serde_json::Value {
        serde_json::json!({
            "authenticated": true, "principalId": session.claims.sub,
            "displayName": session.record.display_name,
            "csrfToken": self.csrf.issue(&session.claims.sid, Utc::now().timestamp(), session.claims.exp),
            "sessionExpiresAt": chrono::DateTime::from_timestamp(session.claims.exp, 0).map(|t| t.to_rfc3339()),
            "refreshAvailable": session.record.refresh_token.is_some(),
        })
    }
    pub async fn refresh(&self, session: &VerifiedSession, request_id: &str) -> ApiResult<String> {
        let _slot = self
            .slots
            .clone()
            .try_acquire_owned()
            .map_err(|_| ApiError::retry(503, "auth_busy", 1))?;

        let invalid = || ApiError::new(401, "reauthentication_required");
        let provider = self
            .providers
            .get(&session.record.provider)
            .ok_or_else(invalid)?;
        let encrypted = session.record.refresh_token.as_ref().ok_or_else(invalid)?;
        let token = RefreshToken::new(self.vault.open(&session.claims.sid, encrypted)?);
        // Metadata and JWKS discovery can take several requests and wait on a shared cache.
        let client = provider.client().await?;

        let owner = crypto::random_id();
        let claim_started = Instant::now();
        match self
            .store
            .claim_refresh(&session.claims.sid, &session.raw, &owner)
            .await?
        {
            RefreshClaim::Acquired => {}
            RefreshClaim::Busy => return Err(ApiError::retry(409, "refresh_in_progress", 1)),
            RefreshClaim::StaleSession => {
                return Err(ApiError::new(401, "reauthentication_required"));
            }
        }
        let time_for_exchange =
            Duration::from_millis(REFRESH_LEASE_MS).saturating_sub(claim_started.elapsed());
        let result = if time_for_exchange > Duration::from_millis(provider.cfg.timeout_ms) {
            self.refresh_locked(session, &owner, request_id, provider, &client, &token)
                .await
        } else {
            Err(ApiError::new(503, "store_timeout"))
        };
        let _ = self.store.unlock(&session.claims.sid, &owner).await;
        result
    }
    async fn refresh_locked(
        &self,
        session: &VerifiedSession,
        owner: &str,
        request_id: &str,
        provider: &Provider,
        client: &Client,
        token: &RefreshToken,
    ) -> ApiResult<String> {
        let invalid = || ApiError::new(401, "reauthentication_required");
        let http = provider.http.clone();
        let development = provider.development;
        let response = client
            .exchange_refresh_token(token)
            .map_err(|_| invalid())?
            .request_async(&move |request| {
                let http = http.clone();
                async move { limited_http(&http, request, development).await }
            })
            .await;
        let response = match response {
            Ok(response) => response,
            Err(_) => {
                // Outcome may be ambiguous after rotation. Never loop on an old token.
                self.revoke_failed_refresh(session, owner, request_id)
                    .await?;
                return Err(invalid());
            }
        };
        if let Some(id_token) = response.id_token() {
            let verifier = client
                .id_token_verifier()
                .set_allowed_algs([CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256]);
            let expected_nonce = session.record.login_nonce.clone();
            let nonce_check = move |nonce: Option<&Nonce>| -> Result<(), String> {
                if nonce.is_some_and(|n| n.secret() != &expected_nonce) {
                    Err("nonce mismatch".to_owned())
                } else {
                    Ok(())
                }
            };
            let checked = (|| {
                let claims = id_token
                    .claims(&verifier, nonce_check)
                    .map_err(|_| invalid())?;
                if claims.issuer().as_str() != session.record.issuer
                    || claims.subject().as_str() != session.record.subject
                {
                    return Err(invalid());
                }
                verify_id_token_binding(client, id_token, claims, response.access_token())
            })();
            if checked.is_err() {
                self.revoke_failed_refresh(session, owner, request_id)
                    .await?;
                return Err(invalid());
            }
        }
        let mut record = session.record.clone();
        if let Some(token) = response.refresh_token() {
            record.refresh_token = Some(self.vault.seal(&session.claims.sid, token.secret())?);
        }
        record.version += 1;
        let replacement = serde_json::to_string(&record).expect("session serializes");
        if !self
            .store
            .finish_refresh(&session.claims.sid, &session.raw, owner, Some(&replacement))
            .await?
        {
            return Err(invalid());
        }
        let now = Utc::now().timestamp();
        if now >= record.absolute_exp {
            return Err(invalid());
        }
        let jwt = self.issue(&session.claims.sid, &record, now)?;
        Ok(make_cookie(
            SESSION_COOKIE,
            &jwt,
            (record.absolute_exp - now).min(self.jwt_ttl),
        ))
    }
    async fn revoke_failed_refresh(
        &self,
        session: &VerifiedSession,
        owner: &str,
        request_id: &str,
    ) -> ApiResult<()> {
        if self
            .store
            .finish_refresh(&session.claims.sid, &session.raw, owner, None)
            .await?
        {
            tracing::info!(
                event = "session_revoked",
                request_id,
                reason = "refresh_failed"
            );
        }
        Ok(())
    }

    pub async fn logout(&self, session: &VerifiedSession, request_id: &str) -> ApiResult<String> {
        if self
            .store
            .delete(&self.store.key("session", &session.claims.sid))
            .await?
        {
            tracing::info!(event = "session_revoked", request_id, reason = "logout");
        }
        Ok(make_cookie(SESSION_COOKIE, "", 0))
    }
}
fn verify_id_token_binding(
    client: &Client,
    id_token: &ProviderIdToken,
    claims: &ProviderIdTokenClaims,
    access_token: &AccessToken,
) -> ApiResult<()> {
    let invalid = || ApiError::new(401, "id_token_invalid");
    let now: f64 = Utc::now().timestamp_millis() as f64 / 1_000.0;
    if claims.additional_claims().nbf.is_some_and(|nbf| nbf > now) {
        return Err(invalid());
    }
    // The library verifies aud but leaves the optional azp claim to the client.
    if claims
        .authorized_party()
        .is_some_and(|party| party != client.client_id())
    {
        return Err(invalid());
    }
    if let Some(expected) = claims.access_token_hash() {
        let verifier = client
            .id_token_verifier()
            .set_allowed_algs([CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256]);
        let actual = AccessTokenHash::from_token(
            access_token,
            id_token.signing_alg().map_err(|_| invalid())?,
            id_token.signing_key(&verifier).map_err(|_| invalid())?,
        )
        .map_err(|_| invalid())?;
        if &actual != expected {
            return Err(invalid());
        }
    }
    Ok(())
}
pub fn transaction_cookie(state: &str) -> String {
    format!(
        "{LOGIN_COOKIE_PREFIX}{}",
        &crypto::digest(state.as_bytes())[..24]
    )
}
fn make_cookie(name: &str, value: &str, max_age: i64) -> String {
    format!("{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={max_age}")
}

/// This is the OIDC transport boundary. Discovery/JWKS/token replies are small;
/// unlike a file transfer they may be buffered, with an explicit 256 KiB cap.
async fn limited_http(
    client: &reqwest::Client,
    request: openidconnect::HttpRequest,
    development: bool,
) -> Result<openidconnect::HttpResponse, ApiError> {
    let failed = || ApiError::new(503, "oidc_transport_failed");
    let (parts, body) = request.into_parts();
    if parts.uri.scheme_str() != Some("https")
        && !(development && parts.uri.scheme_str() == Some("http"))
    {
        return Err(failed());
    }
    let mut response = client
        .request(parts.method, parts.uri.to_string())
        .headers(parts.headers)
        .body(body)
        .send()
        .await
        .map_err(|_| failed())?;
    let status = response.status();
    if status.is_server_error() {
        return Err(failed());
    }
    let headers = response.headers().clone();
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| failed())? {
        if bytes.len() + chunk.len() > 256 * 1024 {
            return Err(failed());
        }
        bytes.extend_from_slice(&chunk);
    }
    let mut reply = http::Response::new(bytes);
    *reply.status_mut() = status;
    *reply.headers_mut() = headers;
    Ok(reply)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ISSUER: &str = "https://session.example.test";
    const AUDIENCE: &str = "proxy-session";
    const ISSUED_AT: i64 = 1_735_000_000;
    const CURRENT_KEY: [u8; 32] = [1; 32];
    const PRIOR_KEY: [u8; 32] = [2; 32];
    const OTHER_KEY: [u8; 32] = [3; 32];

    fn fixture_claims() -> SessionClaims {
        SessionClaims {
            iss: ISSUER.into(),
            aud: AUDIENCE.into(),
            sub: "fixture-user".into(),
            sid: "fixture-session".into(),
            iat: ISSUED_AT,
            exp: ISSUED_AT + 60,
            absolute_exp: ISSUED_AT + 120,
        }
    }

    fn fixture_header(kid: &str) -> Header {
        let mut header = Header::new(Algorithm::HS256);
        header.kid = Some(kid.into());
        header.typ = Some(JWT_TYPE.into());
        header
    }

    fn decode_fixture(
        header: Header,
        claims: &impl Serialize,
        signing_key: &[u8],
        now: i64,
    ) -> ApiResult<SessionClaims> {
        let encoding_key: EncodingKey = EncodingKey::from_secret(signing_key).unwrap();
        let token: String = jsonwebtoken::encode(&header, claims, &encoding_key).unwrap();
        let keys = BTreeMap::from([
            (
                "current".into(),
                DecodingKey::from_secret(&CURRENT_KEY).unwrap(),
            ),
            (
                "prior".into(),
                DecodingKey::from_secret(&PRIOR_KEY).unwrap(),
            ),
        ]);
        SessionClaims::decode(&token, &keys, ISSUER, AUDIENCE, now)
    }

    #[test]
    fn accepts_current_and_explicitly_configured_prior_signing_keys() {
        for (kid, key) in [("current", &CURRENT_KEY), ("prior", &PRIOR_KEY)] {
            let claims =
                decode_fixture(fixture_header(kid), &fixture_claims(), key, ISSUED_AT).unwrap();
            assert_eq!(claims.sid, "fixture-session");
            assert_eq!(claims.sub, "fixture-user");
        }
    }

    #[test]
    fn accepts_a_session_token_from_before_the_jwt_library_update() {
        // Produced with jsonwebtoken 9.3.1 and the synthetic PRIOR_KEY above.
        const TOKEN: &str = concat!(
            "eyJ0eXAiOiJiYXAtc2Vzc2lvbitqd3QiLCJhbGciOiJIUzI1NiIsImtpZCI6InByaW9yIn0.",
            "eyJhYnNvbHV0ZV9leHAiOjE3MzUwMDAxMjAsImF1ZCI6InByb3h5LXNlc3Npb24iLCJleHAiOjE3",
            "MzUwMDAwNjAsImlhdCI6MTczNTAwMDAwMCwiaXNzIjoiaHR0cHM6Ly9zZXNzaW9uLmV4YW1wbGUu",
            "dGVzdCIsInNpZCI6ImZpeHR1cmUtc2Vzc2lvbiIsInN1YiI6ImZpeHR1cmUtdXNlciJ9.",
            "xJ-a1jOJUzB0Nh1T1sgnMz2QfSOQnGr8wgzZTZyu7ws",
        );
        let keys: BTreeMap<String, DecodingKey> = BTreeMap::from([(
            "prior".to_owned(),
            DecodingKey::from_secret(&PRIOR_KEY).unwrap(),
        )]);
        let claims: SessionClaims =
            SessionClaims::decode(TOKEN, &keys, ISSUER, AUDIENCE, ISSUED_AT).unwrap();
        assert_eq!(claims.sid, "fixture-session");
        assert_eq!(claims.sub, "fixture-user");
    }

    #[test]
    fn rejects_incorrect_signature_key_algorithm_audience_issuer_and_token_type() {
        let mut wrong_algorithm = fixture_header("current");
        wrong_algorithm.alg = Algorithm::HS384;
        let mut wrong_type = fixture_header("current");
        wrong_type.typ = Some("id+jwt".into());
        let mut missing_key_id = fixture_header("current");
        missing_key_id.kid = None;
        let mut wrong_audience = fixture_claims();
        wrong_audience.aud = "other-audience".into();
        let mut wrong_issuer = fixture_claims();
        wrong_issuer.iss = "https://other.example.test".into();
        let cases = [
            (
                "wrong signature",
                fixture_header("current"),
                fixture_claims(),
                &OTHER_KEY,
            ),
            (
                "unknown key",
                fixture_header("other"),
                fixture_claims(),
                &CURRENT_KEY,
            ),
            (
                "missing key",
                missing_key_id,
                fixture_claims(),
                &CURRENT_KEY,
            ),
            ("algorithm", wrong_algorithm, fixture_claims(), &CURRENT_KEY),
            ("token type", wrong_type, fixture_claims(), &CURRENT_KEY),
            (
                "audience",
                fixture_header("current"),
                wrong_audience,
                &CURRENT_KEY,
            ),
            (
                "issuer",
                fixture_header("current"),
                wrong_issuer,
                &CURRENT_KEY,
            ),
        ];
        for (name, header, claims, key) in cases {
            let failure = decode_fixture(header, &claims, key, ISSUED_AT)
                .err()
                .unwrap_or_else(|| panic!("accepted {name}"));
            assert_eq!(
                (failure.status, failure.code),
                (401, "session_invalid"),
                "{name}"
            );
        }
    }

    #[test]
    fn rejects_missing_session_claims() {
        for claim in ["exp", "iss", "aud", "sub", "sid", "iat", "absolute_exp"] {
            let mut payload = serde_json::to_value(fixture_claims()).unwrap();
            payload.as_object_mut().unwrap().remove(claim);
            assert!(
                decode_fixture(fixture_header("current"), &payload, &CURRENT_KEY, ISSUED_AT)
                    .is_err(),
                "accepted missing {claim}"
            );
        }
    }

    #[test]
    fn enforces_exclusive_expiry_and_session_lifetime() {
        let mut claims = fixture_claims();
        let decode_at =
            |time| decode_fixture(fixture_header("current"), &claims, &CURRENT_KEY, time);
        assert!(decode_at(claims.exp - 1).is_ok());
        assert!(decode_at(claims.exp).is_err());
        assert!(decode_at(claims.exp + 1).is_err());

        claims.exp = claims.absolute_exp;
        assert!(decode_fixture(
            fixture_header("current"),
            &claims,
            &CURRENT_KEY,
            claims.absolute_exp - 1
        )
        .is_ok());
        assert!(decode_fixture(
            fixture_header("current"),
            &claims,
            &CURRENT_KEY,
            claims.absolute_exp
        )
        .is_err());
        claims.exp = claims.absolute_exp + 1;
        assert!(
            decode_fixture(fixture_header("current"), &claims, &CURRENT_KEY, ISSUED_AT).is_err()
        );
        claims.exp = claims.iat;
        assert!(decode_fixture(
            fixture_header("current"),
            &claims,
            &CURRENT_KEY,
            ISSUED_AT - 1
        )
        .is_err());
    }

    #[tokio::test]
    #[ignore = "requires an isolated Redis fixture in BAP_TEST_REDIS_URL"]
    async fn refresh_loads_provider_before_claiming_the_lease() {
        use tokio::{io::AsyncWriteExt, net::TcpListener, time::timeout};

        let redis = config::Redis {
            url_env: "BAP_TEST_REDIS_URL".into(),
            key_prefix: format!("bap:test:{}", crypto::random_id()),
            command_timeout_ms: 2_000,
        };
        let store = Store::new(
            &redis,
            redis::Client::open(config::env(&redis.url_env).unwrap()).unwrap(),
        )
        .await
        .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let provider = Provider {
            cfg: config::Provider {
                id: "fixture".into(),
                issuer_env: String::new(),
                client_id_env: String::new(),
                client_secret_env: String::new(),
                scopes: vec![],
                transaction_ttl_seconds: 60,
                timeout_ms: 2_000,
            },
            issuer: format!("http://{}", listener.local_addr().unwrap()),
            client_id: "fixture-client".into(),
            secret: "fixture-secret".into(),
            redirect: format!("{ISSUER}{CALLBACK_PATH}"),
            http: reqwest::Client::builder()
                .no_proxy()
                .timeout(Duration::from_secs(2))
                .build()
                .unwrap(),
            cached: Mutex::new(None),
            development: true,
        };
        let auth = Auth {
            providers: BTreeMap::from([(provider.cfg.id.clone(), provider)]),
            store: store.clone(),
            vault: Vault::new(&OTHER_KEY),
            csrf: Csrf::new(OTHER_KEY, 60),
            issuer: ISSUER.into(),
            audience: AUDIENCE.into(),
            jwt_ttl: 60,
            idle_ttl: 120,
            absolute_ttl: 120,
            signing_id: "current".into(),
            signing: EncodingKey::from_secret(&CURRENT_KEY).unwrap(),
            verifying: BTreeMap::new(),
            slots: Arc::new(Semaphore::new(1)),
            callback_slots: Semaphore::new(1),
            login_burst: 2,
            login_key: CURRENT_KEY.to_vec(),
        };
        let claims = fixture_claims();
        let record = SessionRecord {
            provider: "fixture".into(),
            issuer: ISSUER.into(),
            subject: "fixture-user".into(),
            principal: claims.sub.clone(),
            display_name: None,
            absolute_exp: claims.absolute_exp,
            refresh_token: Some(auth.vault.seal(&claims.sid, "fixture-refresh").unwrap()),
            login_nonce: "fixture-nonce".into(),
            version: 1,
        };
        let raw = serde_json::to_string(&record).unwrap();
        store.session_save(&claims.sid, &raw, 60).await.unwrap();
        let lease_key = store.key("refresh-lock", &claims.sid);
        let session = VerifiedSession {
            claims,
            record,
            raw,
        };
        let refresh = auth.refresh(&session, "fixture-request");
        tokio::pin!(refresh);
        let (mut connection, _) = tokio::select! {
            _ = &mut refresh => panic!("refresh completed before provider discovery"),
            accepted = timeout(Duration::from_secs(3), listener.accept()) => accepted.unwrap().unwrap(),
        };
        assert!(
            store.get(&lease_key).await.unwrap().is_none(),
            "discovery must not hold the refresh lease"
        );
        connection
            .write_all(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            .await
            .unwrap();
        let failure = refresh.await.unwrap_err();
        assert_eq!(
            (failure.status, failure.code),
            (503, "identity_provider_unavailable")
        );
        assert_eq!(
            store
                .session_load_touch(&session.claims.sid, 60)
                .await
                .unwrap()
                .as_deref(),
            Some(session.raw.as_str())
        );
    }
}
