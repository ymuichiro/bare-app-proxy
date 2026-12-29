"""Local protocol fixture, not a production IdP. Demo users have NO password.

Only run on loopback. Uses actual RS256 ID tokens, one-use authorization codes,
S256 PKCE, browser-bound form state, and rotating refresh tokens to exercise the
proxy. Restart invalidates the fixture's keys and grants.
"""
from __future__ import annotations
import asyncio
import base64
import hashlib
import hmac
import html
import os
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode
from typing import Literal

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

ISSUER = os.getenv("OIDC_ISSUER", "http://localhost:9000")
CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "bare-app-proxy-demo")
CLIENT_SECRET = os.environ["OIDC_CLIENT_SECRET"]
CALLBACK_PATH = os.getenv("OIDC_FIXTURE_CALLBACK_PATH", "/auth/callback")
REDIRECT = os.getenv("PUBLIC_ORIGIN", "https://localhost:9443") + CALLBACK_PATH
SEND_RESPONSE_ISSUER = os.getenv("OIDC_FIXTURE_OMIT_RESPONSE_ISSUER") != "1"
ISSUE_REFRESH_TOKEN = os.getenv("OIDC_FIXTURE_OMIT_REFRESH_TOKEN") != "1"
DELAY_REFRESH = os.getenv("OIDC_FIXTURE_DELAY_REFRESH") == "1"
TOKEN_FAULTS = os.getenv("OIDC_FIXTURE_TOKEN_FAULTS") == "1"
SHARED_STYLES = (Path(__file__).resolve().parents[2] / "public/vendor/notelligent-ui/notelligent-ui.css").read_text(encoding="utf-8")
SIGN_IN_STYLES = SHARED_STYLES + "\n" + Path(__file__).with_name("signin.css").read_text(encoding="utf-8")
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
INITIAL_KID = "demo-rs256"
signing_key = (INITIAL_KID, PRIVATE)
app = FastAPI(docs_url=None, redoc_url=None)
pending: dict[str, dict] = {}
codes: dict[str, dict] = {}
refresh_tokens: dict[str, dict] = {}
refresh_requests = 0
refresh_in_flight = 0
code_requests = 0
token_redirect_requests = 0
jwks_requests = 0
next_token_mode: str | None = None
discovery_gate: asyncio.Event | None = None
discovery_in_flight = False


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def integer(value: int) -> str:
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def cleanup() -> None:
    now = time.time()
    for store in (pending, codes, refresh_tokens):
        for key in [key for key, value in store.items() if value["expires"] < now]:
            del store[key]
    if sum(map(len, (pending, codes, refresh_tokens))) > 10000:
        raise HTTPException(429)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "fixture": True, "refreshRequests": refresh_requests,
            "refreshInFlight": refresh_in_flight, "codeRequests": code_requests,
            "jwksRequests": jwks_requests, "tokenRedirectRequests": token_redirect_requests,
            "discoveryInFlight": discovery_in_flight}


@app.post("/_fixture/token-fault")
async def arm_token_fault(mode: Literal[
    "code_unavailable", "code_oversize", "code_redirect", "code_wrong_issuer", "code_wrong_audience",
    "code_wrong_nonce", "code_expired_token", "code_wrong_access_hash",
    "code_wrong_authorized_party", "code_matching_authorized_party", "rotated_refresh_timeout",
    "refresh_wrong_authorized_party", "refresh_matching_authorized_party",
    "code_future_not_before", "refresh_future_not_before",
    "code_active_not_before", "refresh_active_not_before",
]) -> dict:
    global next_token_mode
    if not TOKEN_FAULTS:
        raise HTTPException(404)
    if next_token_mode is not None:
        raise HTTPException(409)
    next_token_mode = mode
    return {"armed": mode}


@app.api_route("/_fixture/token-redirect-probe", methods=["GET", "POST"])
async def token_redirect_probe() -> None:
    global token_redirect_requests
    if not TOKEN_FAULTS:
        raise HTTPException(404)
    token_redirect_requests += 1
    raise HTTPException(400)


@app.post("/_fixture/signing-key")
async def change_signing_key(mode: Literal["rotate", "reset"]) -> dict:
    global signing_key
    if not TOKEN_FAULTS:
        raise HTTPException(404)
    if mode == "rotate":
        signing_key = (secrets.token_urlsafe(12), rsa.generate_private_key(public_exponent=65537, key_size=2048))
    else:
        signing_key = (INITIAL_KID, PRIVATE)
    return {"kid": signing_key[0]}


@app.post("/_fixture/discovery-fault")
async def arm_discovery_fault(mode: Literal["arm", "release"]) -> dict:
    global discovery_gate
    if not TOKEN_FAULTS:
        raise HTTPException(404)
    if mode == "arm" and discovery_gate is None:
        discovery_gate = asyncio.Event()
    elif mode == "release" and discovery_gate is not None:
        discovery_gate.set()
    else:
        raise HTTPException(409)
    return {"discoveryFault": mode}


@app.get("/.well-known/openid-configuration")
async def discovery() -> dict:
    global discovery_gate, discovery_in_flight
    if discovery_gate is not None and not discovery_in_flight:
        discovery_in_flight = True
        try:
            await asyncio.wait_for(discovery_gate.wait(), timeout=8)
        except TimeoutError:
            pass
        finally:
            discovery_gate = None
            discovery_in_flight = False
        raise HTTPException(503)

    return {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/jwks",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "scopes_supported": ["openid", "profile", "offline_access"],
    }


@app.get("/jwks")
async def jwks() -> dict:
    global jwks_requests
    jwks_requests += 1
    kid, private_key = signing_key
    public = private_key.public_key().public_numbers()
    return {"keys": [{"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256",
                      "n": integer(public.n), "e": integer(public.e)}]}


@app.get("/authorize")
def authorize(request: Request) -> HTMLResponse:
    cleanup()
    q = dict(request.query_params)
    if (q.get("client_id") != CLIENT_ID or q.get("redirect_uri") != REDIRECT
        or q.get("response_type") != "code" or q.get("code_challenge_method") != "S256"
        or "openid" not in q.get("scope", "").split() or not q.get("state") or not q.get("nonce")):
        raise HTTPException(400, "invalid authorization request")
    tx, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    pending[tx] = {**q, "browser": browser, "expires": time.time() + 300}
    result = HTMLResponse(f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Demo OIDC</title>
  <style>{SIGN_IN_STYLES}</style>
</head>
<body>
  <main>
    <h1>BareAppProxy · ローカル検証用IdP</h1>
    <p>このIdPは試験専用です。パスワードを持たないデモユーザーを選択します。本番には配置しないでください。</p>
    <form method="post" action="/login">
      <input type="hidden" name="tx" value="{html.escape(tx)}">
      <div class="accounts">
        <button class="nui-button nui-button--quiet" type="submit" name="user" value="alice">Alice でログイン</button>
        <button class="nui-button nui-button--quiet" type="submit" name="user" value="bob">Bob でログイン</button>
      </div>
      <button class="nui-button nui-button--quiet cancel" type="submit" name="user" value="cancel">キャンセル</button>
    </form>
  </main>
</body>
</html>""")
    result.set_cookie("demo_idp_binding", browser, max_age=300, httponly=True, samesite="lax")
    result.headers["Cache-Control"] = "no-store"
    return result


async def form(request: Request) -> dict[str, str]:
    body = await request.body()
    if len(body) > 16384:
        raise HTTPException(413)
    fields = parse_qs(body.decode(), keep_blank_values=True)
    if any(len(v) != 1 for v in fields.values()):
        raise HTTPException(400)
    return {k: v[0] for k, v in fields.items()}


@app.post("/login")
async def login(request: Request) -> RedirectResponse:
    cleanup()
    q = await form(request)
    tx = pending.get(q.get("tx", ""))
    binding = request.cookies.get("demo_idp_binding", "")
    user = q.get("user")
    if not tx or not hmac.compare_digest(tx["browser"], binding) or user not in ("alice", "bob", "cancel"):
        raise HTTPException(400, "invalid login")
    del pending[q["tx"]]
    query = {"state": tx["state"]}
    if user == "cancel":
        query.update(error="access_denied", error_description="fixture-cancellation-detail")
    else:
        code = secrets.token_urlsafe(32)
        codes[code] = {"user": user, "nonce": tx["nonce"], "challenge": tx["code_challenge"], "expires": time.time() + 60}
        query["code"] = code
    if SEND_RESPONSE_ISSUER:
        query["iss"] = ISSUER
    return RedirectResponse(REDIRECT + "?" + urlencode(query), status_code=302)


def token_response(user: str, nonce: str, *, fixture_mode: str | None = None) -> JSONResponse:
    now = int(time.time())
    access = secrets.token_urlsafe(32)
    kid, private_key = signing_key
    claims = {"iss": ISSUER, "sub": user, "aud": CLIENT_ID, "iat": now, "exp": now + 300,
              "nonce": nonce, "name": user.title(), "at_hash": b64(hashlib.sha256(access.encode()).digest()[:16])}
    match fixture_mode:
        case "code_wrong_issuer":
            claims["iss"] = "https://other-idp.example.test"
        case "code_wrong_audience":
            claims["aud"] = "other-fixture-client"
        case "code_wrong_nonce":
            claims["nonce"] = "other-fixture-transaction"
        case "code_future_not_before" | "refresh_future_not_before":
            claims["nbf"] = now + 60
        case "code_active_not_before" | "refresh_active_not_before":
            claims["nbf"] = now - 60
        case "code_expired_token":
            claims.update(iat=now - 900, exp=now - 600)
        case "code_wrong_access_hash":
            claims["at_hash"] = b64(hashlib.sha256(b"other-fixture-access-token").digest()[:16])
        case "code_wrong_authorized_party" | "refresh_wrong_authorized_party":
            claims["azp"] = "other-fixture-authorized-party"
        case "code_matching_authorized_party" | "refresh_matching_authorized_party":
            claims["azp"] = CLIENT_ID
    id_token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})
    response = {"access_token": access, "token_type": "Bearer", "expires_in": 300,
                "id_token": id_token, "scope": "openid profile"}
    if ISSUE_REFRESH_TOKEN:
        refresh = secrets.token_urlsafe(32)
        refresh_tokens[refresh] = {"user": user, "nonce": nonce, "expires": now + 7 * 86400}
        response.update(refresh_token=refresh, scope="openid profile offline_access")
    return JSONResponse(response, headers={"Cache-Control": "no-store"})


@app.post("/token")
async def token(request: Request) -> Response:
    global code_requests, next_token_mode, refresh_requests, refresh_in_flight
    cleanup()
    expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    q = await form(request)
    if q.get("grant_type") == "authorization_code":
        code_requests += 1
        grant = codes.pop(q.get("code", ""), None)
        if not grant or q.get("redirect_uri") != REDIRECT or not hmac.compare_digest(b64(hashlib.sha256(q.get("code_verifier", "").encode()).digest()), grant["challenge"]):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        fault = next_token_mode
        if fault is not None and fault.startswith("code_"):
            next_token_mode = None
            if fault == "code_unavailable":
                return JSONResponse({"error": "fixture upstream diagnostic"}, status_code=503)
            if fault == "code_oversize":
                return JSONResponse({"error": "x" * (256 * 1024)})
            if fault == "code_redirect":
                return RedirectResponse(ISSUER + "/_fixture/token-redirect-probe", status_code=307)
            return token_response(grant["user"], grant["nonce"], fixture_mode=fault)
    elif q.get("grant_type") == "refresh_token":
        refresh_requests += 1
        grant = refresh_tokens.pop(q.get("refresh_token", ""), None)
        if not grant:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if next_token_mode == "rotated_refresh_timeout":
            next_token_mode = None
            response = token_response(grant["user"], grant["nonce"])
            refresh_in_flight += 1
            try:
                await asyncio.sleep(7)
            finally:
                refresh_in_flight -= 1
            return response
        if next_token_mode in ("refresh_wrong_authorized_party", "refresh_matching_authorized_party",
                               "refresh_future_not_before", "refresh_active_not_before"):
            mode, next_token_mode = next_token_mode, None
            return token_response(grant["user"], grant["nonce"], fixture_mode=mode)
        if DELAY_REFRESH:
            refresh_in_flight += 1
            try:
                await asyncio.sleep(2)
            finally:
                refresh_in_flight -= 1
    else:
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    return token_response(grant["user"], grant["nonce"])
