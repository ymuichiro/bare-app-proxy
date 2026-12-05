#!/usr/bin/env python3
"""Exercise HTTP/2 on the TLS listener of a running local demo."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
from http.client import HTTPSConnection
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from websockets.exceptions import InvalidStatus

from smoke import (
    BASE, TLS_FIXTURE_ISSUER, allocate_file, backend_work, check, check_websocket, checks, fixture_websocket,
    login, mutate, wait_ready,
)
from smoke import a as smoke_options


REQUEST_TIMEOUT_SECONDS = 25
BULK_TRANSFER_TIMEOUT_SECONDS = 55
BULK_PROGRESS_OPTIONS = ("--connect-timeout", "5", "--speed-limit", "32768", "--speed-time", "5")
PACED_UPLOAD_OPTIONS = ("--limit-rate", "1536K")


@dataclass
class Reply:
    status: int
    new_connections: int
    curl_exit: int
    elapsed: float
    uploaded_bytes: int
    body: Path

    def json(self):
        return json.loads(self.body.read_bytes())


def fetch(directory, paths, *, session=None, csrf=None, headers=(), options=(), protocol="2",
          allowed_exit=(0,), parallel=True, max_time=REQUEST_TIMEOUT_SECONDS):
    args = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
            "--cacert", smoke_options.ca, "--max-time", str(max_time), f"--http{protocol}",
            "--write-out", "%{urlnum} %{http_version} %{http_code} %{num_connects} %{exitcode} %{time_total} "
            "%{size_upload} %{size_download} %{time_connect} %{time_appconnect} %{time_starttransfer}\n"]
    if parallel and len(paths) > 1:
        args.extend(["--parallel", "--parallel-max", str(len(paths))])
    request_headers = list(headers)
    if session is not None:
        request_headers.append(f'Cookie: __Host-session={session.cookies.get("__Host-session")}')
    if csrf is not None:
        request_headers.extend([f"Origin: {BASE}", f"X-CSRF-Token: {csrf}"])
    # Keep demo credentials off the process command line and out of diagnostics.
    private_config = "".join(f"header = {json.dumps(header)}\n" for header in request_headers)
    args.extend(["--config", "-", *options])
    outputs = [directory / f"response-{index}" for index in range(len(paths))]
    for path, output in zip(paths, outputs):
        args.extend(["--output", str(output), "--url", BASE + path])
    result = subprocess.run(args, input=private_config, text=True, capture_output=True, timeout=max_time + 5)
    check("curl exits as expected on the loopback fixture", result.returncode in allowed_exit,
          f"exit {result.returncode}; transfer rows (index, HTTP version, status, connections, curl exit, total s, "
          f"uploaded bytes, downloaded bytes, connect s, TLS s, first-byte s): {result.stdout.splitlines()}")
    metadata = sorted(line.split() for line in result.stdout.splitlines())
    check(f"all transfers negotiate HTTP/{protocol}", len(metadata) == len(paths)
          and all(len(row) == 11 and row[1] == protocol for row in metadata))
    return [Reply(int(status), int(connections), int(exit_code), float(elapsed), int(uploaded), outputs[int(index)])
            for index, _, status, connections, exit_code, elapsed, uploaded, *_ in metadata]


def check_api(directory, session, me):
    echo = "/api/echo?protocol=h2"
    denied, = fetch(directory, (echo,))
    check("HTTP/2 protects the backend without a session", denied.status == 401)
    body = b"http/2 request body"
    options = ("--data-binary", body.decode())
    forbidden, = fetch(directory, (echo,), session=session, options=options)
    check("HTTP/2 applies CSRF to a session-authenticated POST", forbidden.status == 403)
    accepted, = fetch(directory, (echo,), session=session, csrf=me["csrfToken"], options=options)
    forwarded = accepted.json()
    check("HTTP/2 POST preserves method, query, bytes and identity",
          accepted.status == 200 and forwarded["method"] == "POST"
          and forwarded["query"] == {"protocol": "h2"} and forwarded["bodyBytes"] == len(body)
          and forwarded["bodySha256"] == hashlib.sha256(body).hexdigest()
          and forwarded["principalId"] == me["principalId"]
          and forwarded["gatewayCookieForwarded"] is False)

    # The valid header block exceeds a single default-size HTTP/2 frame even with Huffman coding.
    large_header, = fetch(directory, ("/health/live",),
                          headers=("X-Fixture-Note: " + "fixture-" * 3500,))
    check("HTTP/2 accepts a complete header block spanning multiple frames",
          large_header.status == 200)

    first, second = fetch(directory, ("/api/limited/work?ms=1300", "/api/limited/work?ms=1800"),
                          session=session)
    check("two authenticated HTTP/2 requests overlap on one TLS connection",
          first.status == second.status == 200 and first.new_connections + second.new_connections == 1
          and first.json()["peak"] == second.json()["peak"] == 2)


def check_full_stream_pool(directory, session, websocket, principal):
    websocket.send("stream slot is active")
    check("the WebSocket echoes while HTTP/2 SSE is active", websocket.recv(timeout=2) == "stream slot is active")
    with session.get(BASE + "/api/stream/events", stream=True, timeout=2) as refused:
        check("a full stream pool rejects an extra SSE request with Retry-After",
              refused.status_code == 503 and refused.headers.get("Retry-After") == "1"
              and refused.json()["error"]["code"] == "concurrency_limit")
    try:
        with fixture_websocket(session):
            check("a full stream pool rejects an extra WebSocket upgrade", False)
    except InvalidStatus as exc:
        response = exc.response
        check("a full stream pool rejects an extra WebSocket upgrade",
              response.status_code == 503 and response.headers.get("Retry-After") == "1"
              and json.loads(response.body)["error"]["code"] == "concurrency_limit",
              f"status {response.status_code}")
    api, = fetch(directory, ("/api/echo?pool=default",), session=session)
    check("a regular HTTP/2 API request succeeds with an exhausted stream pool",
          api.status == 200 and api.json()["principalId"] == principal
          and api.json()["query"] == {"pool": "default"})


def check_sse(directory, session, me, *, via_ingress):
    sse_dir = directory / "sse"
    sse_dir.mkdir()
    output = sse_dir / "response-0"
    with (fixture_websocket(session) if via_ingress else nullcontext()) as websocket:
        with ThreadPoolExecutor(max_workers=1) as executor:
            deadline = time.monotonic() + 2
            stream = executor.submit(fetch, sse_dir, ("/api/stream/events",), session=session,
                                     options=("--no-buffer",))
            observed = b""
            while not stream.done() and time.monotonic() < deadline:
                if output.is_file():
                    observed = output.read_bytes()
                    if b"id: 0\n" in observed:
                        break
                time.sleep(0.025)
            check("HTTP/2's first SSE event arrives while the stream is open",
                  b"id: 0\n" in observed and b"event: done\n" not in observed and not stream.done())
            if websocket is not None:
                check_full_stream_pool(directory, session, websocket, me["principalId"])
                check("the SSE transfer stays open while the regular API responds", not stream.done())
            sse, = stream.result()
        events = sse.body.read_text()
        check("HTTP/2 carries SSE events in order to completion", sse.status == 200
              and [int(line[4:]) for line in events.splitlines() if line.startswith("id: ")] == list(range(20))
              and events.endswith("event: done\ndata: {}\n\n"))
        if websocket is not None:
            with fixture_websocket(session) as replacement:
                replacement.send("reused stream slot")
                check("SSE completion admits a new WebSocket",
                      replacement.recv(timeout=2) == "reused stream slot")
                websocket.send("original stream slot")
                check("the original WebSocket still echoes after the SSE completes",
                      websocket.recv(timeout=2) == "original stream slot")


def check_handshake_deadline():
    origin = urlsplit(BASE)
    tls = ssl.create_default_context(cafile=smoke_options.ca)
    tls.set_alpn_protocols(["h2"])
    with socket.create_connection((origin.hostname, origin.port), timeout=9) as tcp:
        with tls.wrap_socket(tcp, server_hostname=origin.hostname) as connection:
            check("TLS selects HTTP/2 before the client starts its HTTP/2 handshake",
                  connection.selected_alpn_protocol() == "h2")
            started = time.monotonic()
            try:
                # Drain the server's initial SETTINGS without starting an HTTP/2 request.
                while connection.recv(4096):
                    pass
                closed = True
            except TimeoutError:
                closed = False
            elapsed = time.monotonic() - started
            check("HTTP/2 closes a TLS connection that never completes its HTTP/2 handshake",
                  closed and 3.0 <= elapsed < 9.0, f"after {elapsed:.2f}s")


def check_ingress_queue(directory, session):
    holders_dir = directory / "queue-holders"
    holders_dir.mkdir()
    route = "/api/limited/work"
    before = backend_work(session)["started"]
    with ThreadPoolExecutor(max_workers=1) as executor:
        holders = executor.submit(fetch, holders_dir, (f"{route}?ms=4200", f"{route}?ms=4800"), session=session)
        deadline = time.monotonic() + 2
        state = backend_work(session)
        while state["active"] != 2 and time.monotonic() < deadline:
            time.sleep(0.025)
            state = backend_work(session)
        check("ingress queue test fills both backend slots", state["active"] == 2)

        origin = urlsplit(BASE)
        connection = HTTPSConnection(origin.hostname, origin.port, timeout=1.25,
                                     context=ssl.create_default_context(cafile=smoke_options.ca))
        try:
            connection.request("GET", f"{route}?ms=0",
                               headers={"Cookie": f'__Host-session={session.cookies.get("__Host-session")}'})
            waiting = False
            try:
                connection.getresponse().close()
            except TimeoutError:
                waiting = True
            check("the waiting client receives no response before its read timeout", waiting)
            full = session.get(BASE + route, params={"ms": 0}, timeout=1)
            check("the sole queue slot is occupied before the client disconnects",
                  full.status_code == 503 and full.json()["error"]["code"] == "queue_full"
                  and full.headers.get("Retry-After") == "1")
        finally:
            connection.close()

        # Allow connection closure to propagate while the original requests still hold both slots.
        time.sleep(0.25)
        state = backend_work(session)
        check("both backend slots are still held after the waiting client disconnects",
              state["active"] == 2 and state["started"] == before + 2)
        replacements = fetch(directory, (f"{route}?ms=10", f"{route}?ms=20"), session=session)
        check("one HTTP/2 request takes the freed queue slot and the other is shed",
              sorted(reply.status for reply in replacements) == [200, 503]
              and next(reply for reply in replacements if reply.status == 503).json()["error"]["code"] == "queue_full")
        check("the original backend requests both complete", all(reply.status == 200 for reply in holders.result()))

    state = backend_work(session)
    check("the disconnected and shed requests never ran at the backend",
          state["active"] == 0 and state["started"] == before + 3 and state["peak"] == 2)


def check_idle_connection(directory, session):
    # Demo idle deadline is 4s. Curl starts each serial transfer 6s apart.
    active, reused, reconnected = fetch(
        directory, ("/api/limited/work?ms=5000", "/health/live", "/health/live"),
        session=session, options=("--rate", "10/m"), parallel=False,
    )
    check("an HTTP/2 request outlasts the connection idle deadline",
          active.status == 200 and active.json()["waitMs"] == 5000)
    check("HTTP/2 reuses the connection after the long request completes",
          reused.status == 200 and reused.new_connections == 0)
    check("HTTP/2 opens a new connection after the idle connection closes",
          reconnected.status == 200 and reconnected.new_connections == 1)


def check_storage(directory, session, csrf, *, paced_upload=False):
    block = bytes(range(256)) * 256
    size = 50 * 1024 * 1024
    expected = hashlib.sha256()
    source = directory / "upload"
    with source.open("wb") as output:
        for _ in range(size // len(block)):
            output.write(block)
            expected.update(block)
    def round_trip(rate_options=()):
        file_id = allocate_file(session, csrf, size)
        path = "/storage/files/" + file_id
        upload, = fetch(directory, (path,), session=session, csrf=csrf,
                        headers=("Content-Type: application/octet-stream",), max_time=BULK_TRANSFER_TIMEOUT_SECONDS,
                        options=("--upload-file", str(source), *BULK_PROGRESS_OPTIONS, *rate_options))
        check("HTTP/2 uploads 50 MiB and receives the completion notification",
              upload.status == 201 and upload.uploaded_bytes == size and wait_ready(session, file_id))
        if rate_options:
            check("the paced HTTP/2 upload finishes after the regular request deadline",
                  REQUEST_TIMEOUT_SECONDS < upload.elapsed < BULK_TRANSFER_TIMEOUT_SECONDS,
                  f"completed after {upload.elapsed:.3f} s")
            print(f"Paced HTTP/2 upload: {upload.uploaded_bytes} bytes in {upload.elapsed:.3f} s")

        partial, = fetch(directory, (path,), session=session, headers=("Range: bytes=17-47",))
        check("HTTP/2 supports a partial download", partial.status == 206 and partial.body.read_bytes() == block[17:48])
        download, = fetch(directory, (path,), session=session, max_time=BULK_TRANSFER_TIMEOUT_SECONDS,
                          options=BULK_PROGRESS_OPTIONS)
        actual = hashlib.sha256()
        with download.body.open("rb") as data:
            for chunk in iter(lambda: data.read(len(block)), b""):
                actual.update(chunk)
        check("HTTP/2 downloads all 50 MiB byte-for-byte", download.status == 200
              and download.body.stat().st_size == size and actual.digest() == expected.digest())

    round_trip()
    if paced_upload:
        round_trip(PACED_UPLOAD_OPTIONS)


def check_deadline(directory, session, csrf):
    late, = fetch(directory, ("/api/deadline/work?ms=2600",), session=session, csrf=csrf,
                  options=("--data-binary", "ordinary POST body"))
    check("HTTP/2 sends a deadline 504 before response headers", late.status == 504
          and late.json()["error"]["code"] == "request_deadline")

    waiting, = fetch(directory, ("/api/response-wait/work?ms=4500",), session=session, csrf=csrf,
                     options=("--data-binary", "ordinary POST body"))
    check("HTTP/2 distinguishes an upstream response timeout after a complete upload",
          waiting.status == 504 and waiting.json()["error"]["code"] == "upstream_timeout"
          and 1.4 <= waiting.elapsed < 4.0)

    # libcurl exit 92 identifies a stream error rather than a TLS connection failure.
    interrupted, healthy = fetch(directory, ("/api/deadline/stream?slow=true", "/api/limited/work?ms=1800"),
                                 session=session, allowed_exit=(0, 92))
    check("HTTP/2 resets a response stream at its own total deadline", interrupted.status == 200
          and interrupted.curl_exit == 92 and interrupted.body.read_bytes() == b"start\nprogress\n"
          and 0.80 <= interrupted.elapsed < 1.60, f"stream ended after {interrupted.elapsed:.3f}s")
    check("another HTTP/2 stream on the same TLS connection still completes", healthy.curl_exit == 0
          and healthy.status == 200 and healthy.json()["waitMs"] == 1800
          and interrupted.new_connections + healthy.new_connections == 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--via-ingress", action="store_true", help="exercise the HTTP/2 TLS termination fixture")
    parser.add_argument("--oidc-ca", help="trust the HTTPS IdP fixture certificate for login")
    parser.add_argument("--paced-upload", action="store_true", help="also exercise a 50 MiB upload at 1.5 MiB/s")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="bap-http2-") as temp:
        directory = Path(temp)
        if not args.via_ingress:
            check_handshake_deadline()
        health, = fetch(directory, ("/health/live",), protocol="1.1")
        check("TLS still accepts HTTP/1.1 clients", health.status == 200)
        if args.oidc_ca:
            session, me = login("alice", issuer=TLS_FIXTURE_ISSUER, issuer_ca=args.oidc_ca, check_transaction=True)
        else:
            session, me = login("alice")
        with session:
            check_api(directory, session, me)
            check_sse(directory, session, me, via_ingress=args.via_ingress)
            if args.via_ingress:
                cookie = next(cookie for cookie in session.cookies if cookie.name == "__Host-session")
                check("the session through ingress has a Secure cookie", cookie.secure)
                refreshed = mutate(session, "/auth/refresh", me["csrfToken"])
                check("the session refreshes through ingress", refreshed.status_code == 204)
                current = session.get(BASE + "/auth/me", timeout=10)
                check("the refreshed session preserves its principal", current.status_code == 200
                      and current.json()["principalId"] == me["principalId"])
                me = current.json()
                check_websocket(session)
                check_ingress_queue(directory, session)
            else:
                check_idle_connection(directory, session)
            check_storage(directory, session, me["csrfToken"], paced_upload=args.paced_upload)
            if not args.via_ingress:
                check_deadline(directory, session, me["csrfToken"])


if __name__ == "__main__":
    try:
        main()
    except AssertionError as error:
        print(f"HTTP/2 check failed: {error}", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(f"HTTP/2 suite failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
    finally:
        passed = sum(row["passed"] for row in checks)
        print(f"HTTP/2 integration: {passed}/{len(checks)} completed checks passed")
