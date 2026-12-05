#!/usr/bin/env python3
"""Black-box integration tests for the REAL running Rust proxy.

This script does not replace the proxy with Python. Start scripts/demo.sh first.
It creates only disposable files in the local emulator. No cloud credentials.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPSConnection, parse_headers
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from tempfile import TemporaryFile
import time
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import requests
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--base", default="https://localhost:9443")
parser.add_argument("--ca", default=str(ROOT / ".local/tls/cert.pem"))
parser.add_argument("--report", type=Path, help="Optionally write the check results to JSON")
parser.add_argument("--shutdown", choices=("azure", "s3"),
                    help="End by testing SIGTERM against this disposable Compose profile")
parser.add_argument("--project-name", help="Compose project for --shutdown")
a = parser.parse_args(None if __name__ == "__main__" else [])
if urlsplit(a.base).hostname not in {"localhost", "127.0.0.1"}:
    parser.error("this destructive fixture test is restricted to localhost")
if a.shutdown and urlsplit(a.base).port != 9443:
    parser.error("--shutdown requires the Compose fixture on port 9443")
BASE = a.base.rstrip("/")
FIXTURE_ISSUER = "http://localhost:9000"
TLS_FIXTURE_ISSUER = "https://127.0.0.1:9000"
REDIS_TLS_OPTIONS = ("--tls", "--cacert", "/redis-tls/cert.pem")
REDIS_TLS_URL = "rediss://:${REDIS_PASSWORD}@127.0.0.1:6379/0"
checks: list[dict] = []


MAX_PEAK_GROWTH_KIB = 32 * 1024


def peak_rss_kib(container):
    status = subprocess.check_output(
        ["docker", "exec", container, "cat", "/proc/1/status"], text=True, timeout=10,
    )
    match = re.search(r"^VmHWM:\s+(\d+) kB$", status, flags=re.MULTILINE)
    if match is None:
        raise ValueError("the container did not provide a peak RSS")
    return int(match[1])


def check(name, condition, detail=""):
    checks.append({"name": name, "passed": bool(condition), "detail": detail})
    sys.stdout.write(f"{'PASS' if condition else 'FAIL'} {name}\n")
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def client():
    s = requests.Session()
    s.verify = a.ca
    s.trust_env = False
    return s


def fixture_environment(provider):
    # Shell variables take precedence over --env-file in Compose.
    fixture_names = {
        line.split("=", 1)[0] for line in (ROOT / ".local/demo.env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    }
    env = {key: value for key, value in os.environ.items()
           if key not in fixture_names and not key.startswith("COMPOSE_")}
    env["STORAGE_PROVIDER"] = provider
    return env


def fixture_certificate(directory, name, *, subject_alt_name="IP:127.0.0.1"):
    config = directory / f"{name}.cnf"
    config.write_text(f"""[req]
prompt = no
distinguished_name = dn
x509_extensions = extensions
[dn]
CN = BareAppProxy test {name}
[extensions]
subjectAltName = {subject_alt_name}
basicConstraints = critical,CA:TRUE
keyUsage = critical,digitalSignature,keyEncipherment,keyCertSign
extendedKeyUsage = serverAuth
""")
    cert, key = [directory / f"{name}-{suffix}.pem" for suffix in ("cert", "key")]
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(cert), "-config", str(config)],
                   check=True, capture_output=True, timeout=20)
    # The host directory is private and the container reads its individual read-only key mount as non-root.
    key.chmod(0o644)
    return cert, key


def redis_tls_service(directory):
    cert, key = fixture_certificate(directory, "redis")
    server = ('exec redis-server --port 0 --tls-port 6379 --tls-cert-file /redis-tls/cert.pem '
              '--tls-key-file /redis-tls/key.pem --tls-ca-cert-file /redis-tls/cert.pem --tls-auth-clients no '
              '--appendonly yes --appendfsync everysec --requirepass "$$REDIS_PASSWORD"')
    ping = f'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli {" ".join(REDIS_TLS_OPTIONS)} ping | grep -qx PONG'
    return cert, {
        "command": ["sh", "-c", server],
        "volumes": [f"{cert}:/redis-tls/cert.pem:ro", f"{key}:/redis-tls/key.pem:ro"],
        "healthcheck": {"test": ["CMD-SHELL", ping]},
    }


def begin_login(s, who, *, check_transaction=False, issuer=FIXTURE_ISSUER, issuer_ca=None,
                provider="demo", callback_path="/auth/callback", app_path=None):
    identity_origin = urlsplit(issuer)
    start = s.get(BASE + (app_path or "/auth/login"),
                  params={"provider": provider} if app_path is None else None,
                  timeout=15, allow_redirects=False)
    target = urlsplit(start.headers.get("Location", ""))
    check(f"{who}: configured OIDC authorization endpoint",
          start.status_code in (302, 303) and target.scheme == identity_origin.scheme
          and target.netloc == identity_origin.netloc, f"status {start.status_code}")
    if check_transaction:
        query = parse_qs(target.query)
        check("authorization request uses S256, state and nonce",
              query.get("code_challenge_method") == ["S256"]
              and all(query.get(field) for field in ("code_challenge", "state", "nonce")))
    r = s.get(target.geturl(), timeout=15, verify=issuer_ca)
    final = urlsplit(r.url)
    check(f"{who}: fixture login form", r.status_code == 200 and final.scheme == identity_origin.scheme
          and final.netloc == identity_origin.netloc)
    tx = re.search(r'name="tx" value="([^"]+)"', r.text)
    if tx is None:
        raise AssertionError("missing fixture transaction")
    form = s.post(issuer + "/login", data={"tx": tx.group(1), "user": who},
                  allow_redirects=False, timeout=15, verify=issuer_ca)
    callback = urlsplit(form.headers.get("Location", ""))
    check(f"{who}: fixture returned the configured callback",
          form.status_code in (302, 303) and callback.path == callback_path
          and urlunsplit((callback.scheme, callback.netloc, "", "", "")) == BASE)
    return callback.geturl()


def login(who, *, check_transaction=False, session=None, issuer=FIXTURE_ISSUER, issuer_ca=None,
          provider="demo", app_path=None):
    s = client() if session is None else session
    callback = begin_login(s, who, check_transaction=check_transaction, issuer=issuer, issuer_ca=issuer_ca,
                           provider=provider, app_path=app_path)
    if check_transaction:
        with client() as other_browser:
            denied = other_browser.get(callback, allow_redirects=False, timeout=10)
            check("login callback requires its original browser transaction",
                  denied.status_code == 401 and denied.json()["error"]["code"] == "login_browser_mismatch")
    r = s.get(callback, timeout=15)
    check(f"{who}: OIDC callback", r.status_code == 200 and r.url == BASE + (app_path or "/app/"))
    if app_path is not None:
        check("login returns to the original path and query", r.url == BASE + app_path)
    if check_transaction:
        repeated = s.get(callback, allow_redirects=False, timeout=10)
        check("completed login transaction cannot be submitted again", repeated.status_code == 401)
    r = s.get(BASE + "/auth/me", timeout=10)
    check(f"{who}: session", r.status_code == 200)
    me = r.json()
    check(f"{who}: no token exposure", "csrfToken" in me and not {"jwt", "sid", "refreshToken", "accessToken"}.intersection(me))
    return s, me


def mutate(s, path, csrf, *, target=None, **kw):
    headers = {"Origin": BASE, "X-CSRF-Token": csrf}
    headers.update(kw.pop("headers", {}))
    return s.post((target or BASE) + path, headers=headers, timeout=15, **kw)


def allocate_file(s, csrf, size):
    r = mutate(s, "/api/files/init", csrf, json={"filename": "smoke.txt", "sizeBytes": size})
    check("application allocates file ID", r.status_code == 201)
    return r.json()["fileId"]


def init(s, csrf, data=b"bare-app-proxy\n"):
    return allocate_file(s, csrf, len(data))


def put(s, file_id, csrf, data, *, target=None):
    return s.put((target or BASE) + "/storage/files/" + file_id, data=data,
                 headers={"Origin": BASE, "X-CSRF-Token": csrf, "Content-Type": "application/octet-stream"}, timeout=15)


def control(s, csrf, authorization="normal", completion_fail=False):
    r = mutate(s, "/api/demo/control", csrf, json={"authorization": authorization, "completion_fail": completion_fail})
    check("fixture control", r.status_code == 200)


def wait_ready(s, file_id, *, attempts=30):
    for _ in range(attempts):
        r = s.get(BASE + "/api/files/" + file_id, timeout=10)
        if r.status_code == 200 and r.json()["status"] == "ready":
            return True
        time.sleep(.15)
    return False


def check_static(s):
    home = s.get(BASE + "/?tab=files", allow_redirects=False, timeout=10)
    check("authenticated home redirects to the application with its query",
          home.status_code == 302 and home.headers.get("Location") == "/app/?tab=files")
    page = s.get(BASE + "/app/settings", timeout=10)
    check("SPA deep link serves HTML", page.status_code == 200
          and page.headers.get("Content-Type", "").startswith("text/html")
          and "no-cache" in page.headers.get("Cache-Control", ""))
    check("static HTML has content policies", page.headers.get("X-Content-Type-Options") == "nosniff"
          and "frame-ancestors 'none'" in page.headers.get("Content-Security-Policy", ""))
    asset = re.search(r'<script[^>]+src="(/static/assets/[^"]+)"', page.text)
    check("built page references a JavaScript asset", asset is not None)
    target = urljoin(BASE, asset.group(1))
    with client() as anonymous:
        javascript = anonymous.get(target, timeout=10)
        head = anonymous.head(target, timeout=10)
    check("hashed asset is served with immutable caching",
          javascript.status_code == 200 and bool(javascript.content)
          and "immutable" in javascript.headers.get("Cache-Control", ""))
    check("static HEAD reports size without a body", head.status_code == 200
          and int(head.headers["Content-Length"]) == len(javascript.content) and not head.content)
    stylesheet = re.search(r'<link[^>]+href="(/static/assets/[^"]+\.css)"', page.text)
    check("built page references a stylesheet", stylesheet is not None)
    css = s.get(urljoin(BASE, stylesheet.group(1)), timeout=10)
    check("hashed stylesheet is served as immutable CSS",
          css.status_code == 200 and bool(css.content)
          and css.headers.get("Content-Type", "").startswith("text/css")
          and "immutable" in css.headers.get("Cache-Control", ""))
    for path in ("/static/.vite/manifest.json", "/static/assets/missing-example.js", "/unknown-route"):
        absent = s.get(BASE + path, timeout=10)
        check(f"{path} remains a 404", absent.status_code == 404
              and not absent.headers.get("Content-Type", "").startswith("text/html"))


def fixture_websocket(s, *, page_origin=BASE):
    origin = urlsplit(BASE)
    url = urlunsplit(("wss", origin.netloc, "/api/ws/echo", "", ""))
    tls = ssl.create_default_context(cafile=a.ca)
    headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in s.cookies.items())}
    return connect(url, ssl=tls, origin=page_origin, additional_headers=headers,
                   open_timeout=5, close_timeout=3, proxy=None)


def check_websocket(s):
    with fixture_websocket(s) as ws:
        ws.send("local websocket echo")
        check("WebSocket round trip", ws.recv(timeout=5) == "local websocket echo")
    try:
        with fixture_websocket(s, page_origin="https://example.invalid"):
            check("WebSocket requires its configured origin", False)
    except InvalidStatus as exc:
        check("WebSocket requires its configured origin", exc.response.status_code == 403)


def check_streaming_file(session, csrf):
    block = bytes(range(256)) * 256
    for size in (1024 * 1024, 50 * 1024 * 1024):
        label = f"{size // (1024 * 1024)} MiB"
        file_id = allocate_file(session, csrf, size)
        expected = hashlib.sha256()
        with TemporaryFile() as source:
            for _ in range(size // len(block)):
                source.write(block)
                expected.update(block)
            source.seek(0)
            response = put(session, file_id, csrf, source)
        check(f"{label} file upload succeeds", response.status_code == 201, str(response.status_code))
        check(f"{label} file completion arrives", wait_ready(session, file_id))
        digest = hashlib.sha256()
        count = 0
        with session.get(BASE + "/storage/files/" + file_id, stream=True, timeout=20) as download:
            check(f"{label} download reports length", download.status_code == 200
                  and int(download.headers["Content-Length"]) == size)
            for chunk in download.iter_content(chunk_size=len(block)):
                count += len(chunk)
                digest.update(chunk)
        check(f"{label} streamed download preserves bytes", count == size and digest.digest() == expected.digest())


def backend_work(session):
    response = session.get(BASE + "/api/demo/control", timeout=3)
    response.raise_for_status()
    return response.json()


def wait_for_backend_work(session):
    until = time.monotonic() + 6
    state = backend_work(session)
    while state["active"] and time.monotonic() < until:
        time.sleep(.10)
        state = backend_work(session)
    return state


def check_backend_deadlines(session, csrf):
    path = "/api/deadline/work"
    response = mutate(session, path, csrf, params={"ms": 0})
    check("short-budget POST completes within its deadline",
          response.status_code == 200 and response.json()["waitMs"] == 0)

    before = backend_work(session)["started"]
    started = time.monotonic()
    response = mutate(session, path, csrf, params={"ms": 4500})
    duration = time.monotonic() - started
    check("late upstream response returns deadline 504",
          response.status_code == 504 and response.json()["error"]["code"] == "request_deadline")
    check("first-byte wait respects the shorter route budget", duration < 2.75,
          f"504 after {duration:.2f}s with a 1s route deadline")
    check("the 504 announces that its HTTP connection will close",
          response.headers.get("Connection", "").lower() == "close")

    state = wait_for_backend_work(session)
    check("state-changing request reaches the backend once after timeout",
          state["active"] == 0 and state["started"] == before + 1)

    before = state["started"]
    check_continue_after_timeout(session, csrf)
    state = wait_for_backend_work(session)
    check("request body sent after 100 Continue reaches the backend once",
          state["active"] == 0 and state["started"] == before + 1)

    def hold_pool_slot():
        with client() as held:
            held.cookies.update(session.cookies)
            return held.get(BASE + "/api/limited/work", params={"ms": 4500}, timeout=10)

    before = backend_work(session)["started"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        holders = [executor.submit(hold_pool_slot) for _ in range(2)]
        until = time.monotonic() + 3
        while time.monotonic() < until:
            if backend_work(session)["active"] == 2:
                break
            time.sleep(.05)
        else:
            check("deadline test fills its shared pool", False)
        response = mutate(session, path, csrf, params={"ms": 0})
        check("route budget expires while waiting for a pool slot",
              response.status_code == 504 and response.json()["error"]["code"] == "request_deadline")
        check("in-flight requests retain their own budgets",
              all(holder.result().status_code == 200 for holder in holders))

    check("an expired queued request was never forwarded",
          backend_work(session)["started"] == before + 2)
    response = mutate(session, path, csrf, params={"ms": 0})
    check("the same route admits work after a queue timeout", response.status_code == 200)

    stream_path = BASE + "/api/deadline/stream"
    short = session.get(stream_path, timeout=5)
    check("a short stream completes within the total route deadline",
          short.status_code == 200 and short.content == b"start\nprogress\ncomplete\n")

    started = time.monotonic()
    with session.get(stream_path, params={"slow": "true"}, stream=True, timeout=5) as slow:
        received = bytearray()
        interrupted = False
        try:
            for chunk in slow.iter_content(chunk_size=64):
                received.extend(chunk)
        except requests.exceptions.ChunkedEncodingError:
            interrupted = True
        elapsed = time.monotonic() - started
        check("an open HTTP/1.1 stream ends at the same total route deadline",
              slow.status_code == 200 and interrupted and received == b"start\nprogress\n"
              and 0.80 <= elapsed < 1.60, f"stream ended after {elapsed:.3f}s")
    response = mutate(session, path, csrf, params={"ms": 0})
    check("the route remains available after cutting off a stream", response.status_code == 200)


@contextmanager
def start_expect_request(session, csrf, method, path, length, *, content_type=None):
    origin = urlsplit(BASE)
    tls = ssl.create_default_context(cafile=a.ca)
    connection = HTTPSConnection(origin.hostname, origin.port, context=tls, timeout=6)
    try:
        connection.putrequest(method, path)
        connection.putheader("Cookie", "; ".join(f"{name}={value}" for name, value in session.cookies.items()))
        connection.putheader("Origin", BASE)
        connection.putheader("X-CSRF-Token", csrf)
        connection.putheader("Expect", "100-continue")
        connection.putheader("Content-Length", str(length))
        if content_type:
            connection.putheader("Content-Type", content_type)
        connection.endheaders()
        yield connection
    finally:
        connection.close()


@contextmanager
def expect_continue(session, csrf, method, path, length, *, content_type=None):
    with start_expect_request(session, csrf, method, path, length,
                              content_type=content_type) as connection:
        with connection.sock.makefile("rb", buffering=0) as reader:
            status = reader.readline().split()
            check(f"Expect {method} receives interim 100 Continue", status[1:2] == [b"100"])
            parse_headers(reader)
        yield connection


def check_upstream_response_timeout(session, csrf):
    path = "/api/response-wait/work"
    payload = b"ordinary API request body"
    with expect_continue(session, csrf, "POST", path + "?ms=0", len(payload)) as connection:
        # The demo origin allows two seconds for the response. Its 100 Continue
        # has arrived, and the client can still take longer to start the upload.
        time.sleep(2.5)
        connection.send(payload)
        response = connection.getresponse()
        check("an API upload can start after the upstream response timeout interval",
              response.status == 200 and json.load(response)["waitMs"] == 0)

    with start_expect_request(session, csrf, "POST", "/api/response-wait/missing", len(payload)) as connection:
        response = connection.getresponse()
        check("a final response from the backend is forwarded before the request body",
              response.status == 404 and json.load(response)["detail"] == "Not Found")

    started = time.monotonic()
    with start_expect_request(session, csrf, "POST", "/api/response-wait/delayed-rejection",
                              len(payload)) as connection:
        response = connection.getresponse()
        elapsed = time.monotonic() - started
        check("waiting for the origin to send 100 Continue has a timeout",
              response.status == 504 and json.load(response)["error"]["code"] == "upstream_timeout"
              and 1.4 <= elapsed < 4.0, f"after {elapsed:.2f}s")

    before = backend_work(session)["started"]
    started = time.monotonic()
    response = mutate(session, path, csrf, params={"ms": 4500}, data=payload)
    elapsed = time.monotonic() - started
    check("an upstream that waits after a complete upload returns upstream_timeout",
          response.status_code == 504 and response.json()["error"]["code"] == "upstream_timeout"
          and 1.4 <= elapsed < 4.0, f"after {elapsed:.2f}s")
    state = wait_for_backend_work(session)
    check("an upload that timed out waiting for the origin is forwarded once",
          state["started"] == before + 1)


def check_continue_after_timeout(session, csrf):
    payload = b"ordinary request body"
    with expect_continue(session, csrf, "POST", "/api/deadline/work?ms=4500", len(payload)) as connection:
        connection.send(payload)
        response = connection.getresponse()
        check("a deadline after 100 Continue still returns a final 504",
              response.status == 504 and response.getheader("Connection", "").lower() == "close"
              and json.load(response)["error"]["code"] == "request_deadline")


def check_cancelled_upload(session, csrf):
    payload = b"fixture upload after a client disconnect\n" * 8192
    file_id = allocate_file(session, csrf, len(payload))
    path = "/storage/files/" + file_id
    with expect_continue(session, csrf, "PUT", path, len(payload),
                         content_type="application/octet-stream") as connection:
        connection.send(payload[:64 * 1024])
        in_progress = session.get(BASE + "/api/files/" + file_id, timeout=10)
        check("the application keeps a partial upload pending", in_progress.status_code == 200
              and in_progress.json()["status"] == "pending")

    record = session.get(BASE + "/api/files/" + file_id, timeout=10)
    check("a cancelled upload remains pending", record.status_code == 200
          and record.json()["status"] == "pending")
    check("an incomplete upload cannot be downloaded", session.get(BASE + path, timeout=10).status_code == 403)
    with expect_continue(session, csrf, "PUT", path, len(payload),
                         content_type="application/octet-stream") as retry:
        # The header is complete and the gateway has accepted the upload.
        # Wait past both the four-second header budget and the fixture's
        # three-second storage response interval before starting the body.
        time.sleep(4.5)
        retry.send(payload)
        response = retry.getresponse()
        response.read()
        check("a complete PUT commits when body delivery starts after the response interval",
              response.status == 201 and wait_ready(session, file_id), f"PUT status {response.status}")
    stored = session.get(BASE + path, timeout=10)
    check("the successful PUT stores the complete contents", stored.status_code == 200 and stored.content == payload)


def check_shutdown(session):
    project = a.project_name or f"bap-{a.shutdown}"
    compose = ["docker", "compose", "--project-name", project, "--env-file",
               ".local/demo.env", "--profile", a.shutdown]
    container = subprocess.check_output(
        [*compose, "ps", "-q", "proxy"], cwd=ROOT, text=True, timeout=10,
    ).strip()
    check("shutdown fixture proxy is running", bool(re.fullmatch(r"[0-9a-f]{64}", container)))

    def hold_request():
        with client() as held:
            held.cookies.update(session.cookies)
            return held.get(BASE + "/api/limited/work", params={"ms": 3500}, timeout=10)

    with ThreadPoolExecutor(max_workers=2) as executor:
        active = executor.submit(hold_request)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            control = session.get(BASE + "/api/demo/control", timeout=2)
            if control.status_code == 200 and control.json()["active"] == 1:
                break
            time.sleep(.025)
        else:
            check("shutdown test has a request at the backend", False)
        check("shutdown test has a request at the backend", not active.done())
        stop = executor.submit(subprocess.run, [*compose, "stop", "proxy"],
                               cwd=ROOT, capture_output=True, timeout=35)
        with client() as observer:
            deadline = time.monotonic() + 3
            ready = None
            while time.monotonic() < deadline and not stop.done():
                ready = observer.get(BASE + "/health/ready", timeout=2)
                if ready.status_code == 503:
                    break
                time.sleep(.025)
            check("readiness becomes 503 during drain",
                  ready is not None and ready.status_code == 503)
            observer.cookies.update(session.cookies)
            response = observer.get(BASE + "/api/echo", timeout=2)
            check("draining gateway rejects new work", response.status_code == 503)
        response = active.result()
        check("in-flight request completes across SIGTERM",
              response.status_code == 200 and response.json()["waitMs"] == 3500)
        check("docker stop succeeds", stop.result().returncode == 0)
    exit_code = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.State.ExitCode}}", container],
        text=True, timeout=10,
    ).strip()
    check("gateway exits normally after drain", exit_code == "0", exit_code)


def check_http1_header_deadline():
    origin = urlsplit(BASE)
    tls = ssl.create_default_context(cafile=a.ca)
    # The demo config uses a four-second deadline for both fresh and reused connections.
    with (
        closing(HTTPSConnection(origin.hostname, origin.port, context=tls, timeout=9)) as fresh,
        closing(HTTPSConnection(origin.hostname, origin.port, context=tls, timeout=9)) as reused,
    ):
        fresh.connect()
        started = time.monotonic()

        reused.request("GET", "/health/live")
        first_socket = reused.sock
        response = reused.getresponse()
        response.read()
        check("a complete HTTP/1.1 request is accepted", response.status == 200)
        reused.request("GET", "/health/live")
        response = reused.getresponse()
        response.read()
        check("HTTP/1.1 reuses the connection for the next complete request",
              response.status == 200 and first_socket is reused.sock)

        for name, connection in (("fresh", fresh), ("reused", reused)):
            try:
                closed = connection.sock.recv(1) == b""
            except TimeoutError:
                closed = False
            elapsed = time.monotonic() - started
            check(f"HTTP/1.1 closes a {name} connection waiting for a request header",
                  closed and 3.0 <= elapsed < 9.0, f"after {elapsed:.2f}s")


def main():
    s = client()
    check("liveness", s.get(BASE + "/health/live", timeout=10).status_code == 200)
    check("readiness", s.get(BASE + "/health/ready", timeout=10).status_code == 200)
    check_http1_header_deadline()
    anonymous = s.get(BASE + "/api/echo", allow_redirects=False, timeout=10)
    check("anonymous API returns 401 without a login redirect",
          anonymous.status_code == 401 and "Location" not in anonymous.headers)
    head = s.head(BASE + "/app/", allow_redirects=False, timeout=10)
    check("anonymous page HEAD does not start a login",
          head.status_code == 401 and "Set-Cookie" not in head.headers and "Location" not in head.headers)
    home = s.get(BASE + "/", allow_redirects=False, timeout=10,
                 headers={"Cookie": "__Host-session=invalid"})
    check("home with an invalid session redirects to the IdP",
          home.status_code == 302 and urlsplit(home.headers.get("Location", "")).netloc
          == urlsplit(FIXTURE_ISSUER).netloc)
    check("internal hook not exposed", s.post(BASE + "/internal/storage/completed", timeout=10).status_code == 404)
    bad_provider = s.get(BASE + "/auth/login", params={"provider": "unconfigured"},
                         allow_redirects=False, timeout=10)
    check("unknown OIDC provider is rejected", bad_provider.status_code == 400
          and bad_provider.json()["error"]["code"] == "unknown_provider")
    s, me = login("alice", check_transaction=True, app_path="/app/settings?tab=a%2Fb&tab=c")
    check_static(s)
    shell_path: str = "/fixture-shell/settings?tab=a%2Fb&tab=c"
    with client() as browser:
        head: requests.Response = browser.head(BASE + shell_path, timeout=10, allow_redirects=False)
        check("anonymous backend page HEAD does not start a login",
              head.status_code == 401 and "Set-Cookie" not in head.headers and "Location" not in head.headers)
        identity: dict
        _, identity = login("alice", session=browser, app_path=shell_path)
        shell: requests.Response = browser.get(BASE + shell_path, timeout=10)
        check("backend document receives verified identity and the original query",
              shell.status_code == 200 and shell.headers.get("Content-Type", "").startswith("text/html")
              and f'data-principal="{identity["principalId"]}"' in shell.text
              and 'data-query="tab=a%2Fb&amp;tab=c"' in shell.text)
        check("personalized backend HTML cannot be cached",
              shell.headers.get("Cache-Control") == "no-store")
    csrf = me["csrfToken"]
    control(s, csrf)
    r = s.get(BASE + "/api/echo?q=value", headers={"X-Authenticated-User": "forged", "X-Storage-File-Id": "forged", "Authorization": "Bearer fake"}, timeout=10)
    check("normal proxy", r.status_code == 200)
    echo = r.json()
    check("identity regenerated", echo["principalId"] == me["principalId"] and echo["query"] == {"q": "value"})
    check("session and reserved headers removed", not echo["gatewayCookieForwarded"] and not echo["authorizationForwarded"] and not echo["storageHeaderForwarded"])
    check("CSRF missing denied", s.post(BASE + "/api/echo", headers={"Origin": BASE}, timeout=10).status_code == 403)
    check("foreign origin denied", s.post(BASE + "/api/echo", headers={"Origin": "https://attacker.invalid", "X-CSRF-Token": csrf}, timeout=10).status_code == 403)
    sent = b"ordinary proxy request body"
    posted = mutate(s, "/api/echo", csrf, data=sent)
    check("CSRF valid", posted.status_code == 200)
    check("proxy transmits method, body and request ID",
          posted.json()["method"] == "POST" and posted.json()["bodyBytes"] == len(sent)
          and posted.json()["bodySha256"] == hashlib.sha256(sent).hexdigest()
          and posted.json()["requestId"] == posted.headers.get("X-Request-Id"))
    payload = b"BareAppProxy streaming test\n" * 100
    file_id = init(s, csrf, payload)
    check("pending download denied", s.get(BASE + "/storage/files/" + file_id, timeout=10).status_code == 403)
    check("upload committed", put(s, file_id, csrf, payload).status_code == 201)
    check("completion received by application", wait_ready(s, file_id))
    r = s.get(BASE + "/storage/files/" + file_id, timeout=10)
    check("download bytes", r.status_code == 200 and r.content == payload)
    check("download is attachment", r.headers.get("Content-Disposition", "").startswith("attachment;") and r.headers.get("X-Content-Type-Options") == "nosniff")
    for header, start, end in (("bytes=1-5", 1, 5), ("bytes=1-", 1, len(payload)-1),
                               ("bytes=-5", len(payload)-5, len(payload)-1),
                               (f"bytes=-{len(payload)+1}", 0, len(payload)-1)):
        r = s.get(BASE + "/storage/files/" + file_id, headers={"Range": header}, timeout=10)
        check(f"partial download {header}",
              r.status_code == 206 and r.content == payload[start:end+1]
              and r.headers.get("Content-Range") == f"bytes {start}-{end}/{len(payload)}",
              str(r.status_code))
    r = s.get(BASE + "/storage/files/" + file_id,
              headers={"Range": f"bytes={len(payload)}-"}, timeout=10)
    check("out of bounds range returns 416", r.status_code == 416 and not r.content,
          str(r.status_code))
    r = s.head(BASE + "/storage/files/" + file_id, timeout=10)
    check("HEAD", r.status_code == 200 and int(r.headers["Content-Length"]) == len(payload) and not r.content)
    other, other_me = login("bob")
    check("different principal", other_me["principalId"] != me["principalId"])
    check("other user's file denied", other.get(BASE + "/storage/files/" + file_id, timeout=10).status_code == 404)
    check("other session CSRF denied", mutate(s, "/api/echo", other_me["csrfToken"], data=b"x").status_code == 403)
    for mode, status, code in (
        ("deny", 403, "storage_denied"),
        ("unauthorized", 503, "authorization_contract_error"),
        ("unexpected_success", 503, "authorization_contract_error"),
        ("redirect", 503, "authorization_contract_error"),
        ("unavailable", 503, "authorization_contract_error"),
        ("timeout", 503, "authorization_unavailable"),
    ):
        control(s, csrf, authorization=mode)
        blocked = s.get(BASE + "/storage/files/" + file_id, timeout=8)
        check(f"authorization Hook {mode} fails closed",
              blocked.status_code == status and blocked.json()["error"]["code"] == code)
    control(s, csrf, completion_fail=True)
    lost = init(s, csrf, payload)

    def competing_upload(data):
        with client() as writer:
            writer.cookies.update(s.cookies)
            return put(writer, lost, csrf, data).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(competing_upload, (payload, b"x" * len(payload))))
    check("competing PUT requests commit exactly one object",
          results in ([201, 409], [201, 412]), str(results))
    time.sleep(.25)
    check("lost notification leaves application pending", s.get(BASE + "/api/files/" + lost, timeout=10).json()["status"] == "pending")
    # Azurite reports this existing-object conflict as 409; providers may return 412.
    collision = put(s, lost, csrf, payload)
    check("conditional PUT prohibits overwrite after lost notification", collision.status_code in (409, 412), str(collision.status_code))
    control(s, csrf)
    zero = init(s, csrf, b"")
    check("zero byte upload", put(s, zero, csrf, b"").status_code == 201)
    check("zero byte completed", wait_ready(s, zero))
    r = s.get(BASE + "/storage/files/" + zero, timeout=10)
    check("zero byte download", r.status_code == 200 and r.content == b"")
    r = s.get(BASE + "/storage/files/" + zero, headers={"Range": "bytes=-5"}, timeout=10)
    check("suffix range on zero byte blob returns 416",
          r.status_code == 416 and not r.content, str(r.status_code))
    ordinary = init(s, csrf)
    path = "/storage/files/" + ordinary
    chunked = s.put(BASE + path, data=iter([b"example"]),
                    headers={"Origin": BASE, "X-CSRF-Token": csrf}, timeout=10)
    check("upload with unknown length is rejected", chunked.status_code == 411
          and chunked.json()["error"]["code"] == "content_length_required")
    origin = urlsplit(BASE)
    oversized = HTTPSConnection(origin.hostname, origin.port,
                                context=ssl.create_default_context(cafile=a.ca), timeout=5)
    try:
        oversized.request("PUT", path,
                          headers={"Content-Length": str(50 * 1024 * 1024 + 1), "Expect": "100-continue"})
        with oversized.sock.makefile("rb", buffering=0) as reader:
            status = reader.readline().split()
            check("upload above the limit returns 413 without permitting the body", status[1:2] == [b"413"])
    finally:
        oversized.close()
    check_cancelled_upload(s, csrf)
    check_streaming_file(s, csrf)
    saved_cookies = requests.utils.dict_from_cookiejar(s.cookies)

    def parallel(path):
        with client() as c:
            c.cookies.update(saved_cookies)
            return c.get(BASE + path, timeout=15)

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(parallel, ["/api/limited/work?ms=700"] * 12))
    statuses = [result.status_code for result in results]
    check("bounded queue accepts and sheds", 200 in statuses and 503 in statuses and set(statuses) <= {200, 503}, str(statuses))
    check("queue saturation gives an explicit reason and Retry-After", all(
        result.json()["error"]["code"] in ("queue_full", "queue_timeout")
        and result.headers.get("Retry-After") == "1"
        for result in results if result.status_code == 503
    ))
    state = s.get(BASE + "/api/demo/control", timeout=10).json()
    check("concurrency maximum", state["peak"] <= 2, str(state["peak"]))
    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(parallel, ["/api/rate/ping"] * 12))
    statuses = [result.status_code for result in results]
    check("rate limit", 429 in statuses and 200 in statuses, str(statuses))
    check("rate rejections include a bounded retry time", all(
        result.json()["error"]["code"] == "rate_limited" and int(result.headers["Retry-After"]) >= 1
        for result in results if result.status_code == 429
    ))
    r = s.get(BASE + "/api/stream/events", stream=True, timeout=10)
    check("SSE headers", r.status_code == 200 and "text/event-stream" in r.headers.get("Content-Type", ""))
    started = time.monotonic()
    first = next(r.iter_lines(chunk_size=1))
    check("SSE isn't fully buffered", bool(first) and time.monotonic() - started < 2)
    r.close()
    check_websocket(s)
    check_upstream_response_timeout(s, csrf)
    check_backend_deadlines(s, csrf)
    check("refresh", mutate(s, "/auth/refresh", csrf).status_code == 204)
    me = s.get(BASE + "/auth/me", timeout=10).json()
    check("refresh preserves principal", me["principalId"] == echo["principalId"])
    copied = requests.utils.dict_from_cookiejar(s.cookies)
    check("logout", mutate(s, "/auth/logout", me["csrfToken"]).status_code == 204)
    stolen = client()
    stolen.cookies.update(copied)
    check("copied JWT revoked", stolen.get(BASE + "/api/echo", timeout=10).status_code == 401)
    if a.shutdown:
        check_shutdown(other)


if __name__ == "__main__":
    ok = False
    try:
        main()
        ok = True
    except AssertionError as exc:
        print(f"Integration check failed: {exc}", file=sys.stderr)
    except Exception as exc:
        # Network exceptions may embed URLs containing one-time login parameters.
        print(f"Integration request failed: {type(exc).__name__}", file=sys.stderr)
    finally:
        passed = sum(check["passed"] for check in checks)
        print(f"Proxy integration: {passed}/{len(checks)} completed checks passed")
        if a.report:
            a.report.parent.mkdir(parents=True, exist_ok=True)
            a.report.write_text(json.dumps(
                {"suite": "running-rust-proxy-smoke", "passed": ok, "checks": checks},
                ensure_ascii=False, indent=2,
            ) + "\n")
    sys.exit(0 if ok else 1)
