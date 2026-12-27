#!/usr/bin/env python3
"""Run the pinned TLS termination fixture in a disposable Compose project."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPSConnection
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time
import tomllib
from urllib.parse import parse_qs, urlsplit

import requests
from websockets.exceptions import ConnectionClosed

from smoke import (
    BASE, MAX_PEAK_GROWTH_KIB, REDIS_TLS_OPTIONS, REDIS_TLS_URL, ROOT, TLS_FIXTURE_ISSUER, allocate_file,
    begin_login, check, client, fixture_certificate, fixture_environment, fixture_websocket, login, mutate, peak_rss_kib, put,
    redis_tls_service,
)
from smoke import a as smoke_options
from smoke import wait_ready as wait_for_file


SHUTDOWN_GRACE_SECONDS = 6
COMPLETION_TIMEOUT_MS = 6000
SHUTDOWN_HOOK_TIMEOUT_MS = 20000
LARGE_FILE_SIZE = 50 * 1024 * 1024
JWKS_CACHE_SECONDS = 300
STATIC_SMALL_SIZE = 1024 * 1024
STATIC_BLOCK = bytes(range(256)) * 256
STATIC_NESTED_TEXT = b"nested static fixture\n"
RESOLVER_HOST = "resolver-fixture.invalid"
RESOLVER_LOOPBACKS = "127.0.0.1 localhost\n::1 localhost\n"
SECOND_ISSUER_PORT = 9004


def wait_ready():
    deadline = time.monotonic() + 25
    with client() as session:
        while time.monotonic() < deadline:
            try:
                if session.get(BASE + "/health/ready", timeout=2).status_code == 200:
                    return
            except requests.ConnectionError:
                pass
            time.sleep(0.25)
    raise RuntimeError("the local proxy did not become ready through ingress")


def fixture_stats(compose, env, route, method="GET"):
    result = subprocess.check_output(
        [*compose, "exec", "-T", "ingress", "node", "-e",
         "fetch('https://localhost:9003/_fixture/' + process.argv[1],"
         " {method: process.argv[2], signal: AbortSignal.timeout(2000)})"
         ".then(async response => { if (!response.ok) process.exit(1); console.log(await response.text()); })",
         route, method],
        cwd=ROOT, env=env, text=True, timeout=8,
    )
    return json.loads(result)


def check_backend_outage(compose, env, session, me):
    proxy = subprocess.check_output([*compose, "ps", "-q", "proxy"], cwd=ROOT, env=env,
                                    text=True, timeout=10).strip()
    inspect = ["docker", "inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}}", proxy]
    initial = subprocess.check_output(inspect, text=True, timeout=10)
    stream_url = BASE + "/api/stream/events"
    with session.get(stream_url, stream=True, timeout=5) as response:
        lines = response.iter_lines()
        check("the client receives the first SSE event before the backend stops",
              response.status_code == 200 and [next(lines, None) for _ in range(4)]
              == [b"id: 0", b"event: tick", b'data: {"tick": 0}', b""])
        # Only the backend of the disposable project is stopped. The edge,
        # proxy, storage, IdP and Redis keep running in the shared namespace.
        subprocess.run([*compose, "kill", "--signal", "SIGKILL", "backend"], cwd=ROOT, env=env,
                       check=True, timeout=5)
        ended = []
        interrupted = False
        try:
            ended.extend(lines)
        except requests.exceptions.ChunkedEncodingError:
            interrupted = True
        check("the started SSE response ends with an incomplete transfer",
              interrupted and b"event: done" not in ended and b"id: 0" not in ended)

    payload = b"backend restart fixture"
    failed = mutate(session, "/api/echo", me["csrfToken"], data=payload)
    check("an authenticated POST during the outage receives the proxy's 502",
          failed.status_code == 502 and failed.headers.get("Content-Type", "").startswith("application/json")
          and failed.json()["error"]["code"] == "upstream_failed")
    ready = session.get(BASE + "/health/ready", timeout=5)
    check("the proxy stays ready while only its application backend is down", ready.status_code == 200)

    subprocess.run([*compose, "up", "--no-build", "--no-deps", "--wait", "--wait-timeout", "15", "backend"],
                   cwd=ROOT, env=env, check=True, timeout=22)
    recovered = mutate(session, "/api/echo", me["csrfToken"], data=payload)
    check("the same session and CSRF token can send a POST after backend recovery",
          recovered.status_code == 200 and recovered.json()["principalId"] == me["principalId"]
          and recovered.json()["bodySha256"] == hashlib.sha256(payload).hexdigest())
    fresh = session.get(stream_url, timeout=10)
    check("a fresh SSE response starts at the first event and reaches normal completion",
          fresh.status_code == 200 and fresh.content.startswith(b"id: 0\n")
          and fresh.content.endswith(b"event: done\ndata: {}\n\n"))
    check("backend recovery leaves the same proxy process running",
          subprocess.check_output(inspect, text=True, timeout=10) == initial)


def check_storage_response_loss(compose, env, provider, session, csrf):
    payload = b"ordinary fixture upload with an unobserved response\n"
    file_id = allocate_file(session, csrf, len(payload))
    commit_status = 201 if provider == "azure" else 200
    check("the local storage relay is armed for an upload",
          fixture_stats(compose, env, "storage-response", "POST")
          == {"attempts": 0, "commitStatus": None, "completionAttempts": 0})
    response = put(session, file_id, csrf, payload)
    check("a lost commit response is reported as upstream_failed",
          response.status_code == 502 and response.headers.get("Content-Type", "").startswith("application/json")
          and response.json()["error"]["code"] == "upstream_failed",
          f"status {response.status_code}; {len(response.content)} response bytes")
    check("storage acknowledged one PUT and the proxy sent no completion for the lost response",
          fixture_stats(compose, env, "storage-response")
          == {"attempts": 1, "commitStatus": commit_status, "completionAttempts": 0})

    response = put(session, file_id, csrf, b"x" * len(payload))
    check("an explicit repeat PUT cannot overwrite the committed object",
          response.status_code in (409, 412)
          and fixture_stats(compose, env, "storage-response")
          == {"attempts": 2, "commitStatus": commit_status, "completionAttempts": 0})
    next_file = allocate_file(session, csrf, len(payload))
    check("a later upload completes on the same proxy",
          put(session, next_file, csrf, payload).status_code == 201 and wait_for_file(session, next_file))
    record = session.get(f"{BASE}/api/files/{file_id}", timeout=5)
    check("the upload with an unobserved commit remains pending",
          record.status_code == 200 and record.json()["status"] == "pending")
    check("the owner cannot download the pending file",
          session.get(f"{BASE}/storage/files/{file_id}", timeout=5).status_code == 403)
    check("the relay observed three PUTs and only the later upload's completion",
          fixture_stats(compose, env, "storage-response")
          == {"attempts": 3, "commitStatus": commit_status, "completionAttempts": 1})


def proxy_log_output(compose, env):
    result = subprocess.run(
        [*compose, "logs", "--no-color", "--no-log-prefix", "--tail", "120", "proxy"],
        cwd=ROOT, env=env, text=True, timeout=10, capture_output=True, check=True,
    )
    return result.stdout + result.stderr


def log_fields(output):
    records = (json.loads(line) for line in output.splitlines() if line.startswith("{"))
    return [record["fields"] for record in records if "fields" in record]


def proxy_log_fields(compose, env):
    return log_fields(proxy_log_output(compose, env))


def report_fixture_database_failure(compose, env, diagnostic):
    request_id = re.search(r"\(request ID (r_[A-Za-z0-9_-]{1,128})\)", diagnostic)
    if request_id is None:
        return
    try:
        result = subprocess.run(
            [*compose, "logs", "--no-color", "--no-log-prefix", "--tail", "120", "backend"],
            cwd=ROOT, env=env, text=True, timeout=10, capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in (result.stdout + result.stderr).splitlines():
        event = re.fullmatch(
            r"ERROR:\s+(fixture_database_error status=(?:500|503) sqlite_code=[0-9]{1,5} "
            r"request_id=(r_[A-Za-z0-9_-]{1,128}))", line,
        )
        if event is not None and event[2] == request_id[1]:
            print(event[1], flush=True)


def check_completion_queue(compose, env, session, csrf):
    payload = b"ordinary fixture upload for completion delivery\n"
    stalled, queued, dropped, recovered = [allocate_file(session, csrf, len(payload)) for _ in range(4)]
    armed = fixture_stats(compose, env, "completion", "POST")
    check("the test relay is ready to stall one completion response",
          armed == {"completionAttempts": 0, "completionHeld": False})
    first = put(session, stalled, csrf, payload)
    check("the first upload succeeds while its completion response is held", first.status_code == 201)

    deadline = time.monotonic() + 3
    state = fixture_stats(compose, env, "completion")
    while not state["completionHeld"] and time.monotonic() < deadline:
        time.sleep(0.05)
        state = fixture_stats(compose, env, "completion")
    check("the sole completion worker is waiting for the held response",
          state == {"completionAttempts": 1, "completionHeld": True})
    second = put(session, queued, csrf, payload)
    queued_request = second.headers.get("X-Request-Id")
    deadline = time.monotonic() + 2
    # The proxy records access after submitting the completion to the channel.
    while True:
        submitted = any(fields.get("event") == "access" and fields.get("request_id") == queued_request
                        for fields in proxy_log_fields(compose, env))
        if submitted or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    check("the second upload submits its notification before the third upload", submitted)
    third = put(session, dropped, csrf, payload)
    check("both uploads return 201 while the completion worker is still held",
          second.status_code == third.status_code == 201
          and fixture_stats(compose, env, "completion") == {"completionAttempts": 1, "completionHeld": True})

    check("the queued notification reaches the application after the worker times out",
          wait_for_file(session, queued, attempts=60))
    fourth = put(session, recovered, csrf, payload)
    check("the same proxy delivers a new completion after the timeout",
          fourth.status_code == 201 and wait_for_file(session, recovered))
    records = [session.get(f"{BASE}/api/files/{file_id}", timeout=5) for file_id in (stalled, dropped)]
    check("the timed-out and dropped notifications leave their saved files pending",
          all(record.status_code == 200 and record.json()["status"] == "pending" for record in records))
    check("the completion relay observes only the held, queued and recovery notifications",
          fixture_stats(compose, env, "completion") == {"completionAttempts": 3, "completionHeld": False})

    expected = {response.headers["X-Request-Id"]: event for response, event in (
        (first, "completion_failed"), (second, "completion_delivered"),
        (third, "completion_dropped"), (fourth, "completion_delivered"),
    )}
    events = [fields for fields in proxy_log_fields(compose, env) if fields.get("request_id") in expected
              and fields.get("event", "").startswith("completion_")]
    check("proxy logs identify the timeout, queue drop and successful notifications by request ID",
          len(events) == len(expected) and {fields["request_id"]: fields["event"] for fields in events} == expected
          and all(fields.get("status") == 0 and fields.get("duration_ms", 0) >= COMPLETION_TIMEOUT_MS - 100
                  for fields in events if fields["event"] == "completion_failed"))


def check_stalled_download(compose, env, session, csrf):
    block = bytes(range(256)) * 256
    size = LARGE_FILE_SIZE
    file_id = allocate_file(session, csrf, size)
    with TemporaryFile() as source:
        for _ in range(size // len(block)):
            source.write(block)
        source.seek(0)
        uploaded = put(session, file_id, csrf, source)
    request_id = uploaded.headers.get("X-Request-Id")
    check("a 50 MiB PUT commits before the stalled download test",
          uploaded.status_code == 201, f"status {uploaded.status_code}; request {request_id}")
    ready = wait_for_file(session, file_id)
    if not ready:
        events = [event for event in proxy_log_fields(compose, env) if event.get("request_id") == request_id]
        print(f"50 MiB upload log events: {events}")
    check("a 50 MiB file is ready for the stalled download test", ready, f"request {request_id}")

    check("the test relay is ready to stall one download",
          fixture_stats(compose, env, "download", "POST") == {"downloadAttempts": 0, "downloadHeld": False})
    resource = f"{BASE}/storage/files/{file_id}"
    started = time.monotonic()
    with session.get(resource, stream=True, timeout=(3, 10)) as response:
        chunks = response.iter_content(chunk_size=1024)
        prefix = next(chunks, b"")
        check("the download starts with the expected length and content",
              response.status_code == 200 and response.headers.get("Content-Length") == str(size)
              and prefix == block[:1024])
        busy = session.get(resource, headers={"Range": "bytes=0-31"}, timeout=3)
        check("the stalled download holds the only storage permit",
              busy.status_code == 503 and busy.json()["error"]["code"] == "storage_busy"
              and busy.headers.get("Retry-After") == "1"
              and fixture_stats(compose, env, "download") == {"downloadAttempts": 1, "downloadHeld": True})
        received = len(prefix)
        interrupted = False
        try:
            for chunk in chunks:
                received += len(chunk)
        except requests.exceptions.ChunkedEncodingError:
            interrupted = True
        elapsed = time.monotonic() - started
        check("the proxy truncates the stalled response within the upstream read budget",
              interrupted and 0 < received < size and 2 <= elapsed < 7,
              f"elapsed {elapsed:.2f}s, received {received} bytes")
    deadline = time.monotonic() + 2
    state = fixture_stats(compose, env, "download")
    while state["downloadHeld"] and time.monotonic() < deadline:
        time.sleep(0.05)
        state = fixture_stats(compose, env, "download")
    check("the stalled download closes at the relay without a retry",
          state == {"downloadAttempts": 1, "downloadHeld": False})
    head = session.head(resource, timeout=5)
    tail = session.get(resource, headers={"Range": "bytes=0-31"}, timeout=5)
    check("a new HEAD and Range GET use the recovered storage permit",
          head.status_code == 200 and head.headers.get("Content-Length") == str(size)
          and tail.status_code == 206 and tail.content == block[:32])
    return file_id


def ingress_containers(compose, env):
    return {
        service: subprocess.check_output([*compose, "ps", "-q", service], cwd=ROOT, env=env,
                                         text=True, timeout=10).strip()
        for service in ("proxy", "ingress")
    }


def check_peak_growth(containers, baseline, scenario):
    for service, container in containers.items():
        peak = peak_rss_kib(container)
        print(f"{service} {scenario} peak RSS {baseline[service] / 1024:.1f} -> {peak / 1024:.1f} MiB")
        check(f"the {service} stays within the {scenario} memory budget",
              peak <= baseline[service] + MAX_PEAK_GROWTH_KIB,
              f"baseline {baseline[service]} KiB, observed {peak} KiB")


@contextmanager
def get_with_small_receive_buffer(target, headers=None):
    origin = urlsplit(BASE)
    tls = ssl.create_default_context(cafile=smoke_options.ca)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024)
        tcp.settimeout(5)
        tcp.connect(("127.0.0.1", origin.port))
        with tls.wrap_socket(tcp, server_hostname=origin.hostname) as wire, closing(
            HTTPSConnection(origin.hostname, origin.port, timeout=5, context=tls)
        ) as connection:
            connection.sock = wire
            connection.request("GET", target, headers=headers or {})
            with connection.getresponse() as response:
                yield response


def head_after_slot_release(session, target):
    deadline = time.monotonic() + 2
    while True:
        head = session.head(BASE + target, timeout=3)
        if head.status_code != 503 or time.monotonic() >= deadline:
            return head
        time.sleep(0.05)


def check_static_delivery(compose, env, small_digest, large_digest):
    target = "/static/fixture-large.bin"
    containers = ingress_containers(compose, env)

    def check_contents(session, path, size, expected):
        digest = hashlib.sha256()
        count = 0
        with session.get(BASE + path, stream=True, timeout=15) as response:
            check(f"the {size // (1024 * 1024)} MiB static file reports its size and type",
                  response.status_code == 200 and response.headers.get("Content-Length") == str(size)
                  and response.headers.get("Content-Type") == "application/octet-stream")
            for chunk in response.iter_content(chunk_size=len(STATIC_BLOCK)):
                count += len(chunk)
                digest.update(chunk)
        check(f"the {size // (1024 * 1024)} MiB static file preserves its length and SHA-256",
              count == size and digest.digest() == expected)

    def check_prefix(response):
        check("a static download starts with the expected size and bytes",
              response.status == 200 and response.getheader("Content-Length") == str(LARGE_FILE_SIZE)
              and response.read(1024) == bytes(4) + STATIC_BLOCK[4:1024])

    def check_busy(session):
        refused = session.get(BASE + "/static/fixture-small.bin", timeout=3)
        check("an additional static GET is rejected while both slots are occupied",
              refused.status_code == 503 and refused.headers.get("Retry-After") == "1"
              and refused.json()["error"]["code"] == "static_busy")

    with client() as session:
        missing = session.get(BASE + "/static/fixture-missing.bin", timeout=3)
        check("a missing static file returns asset_not_found",
              missing.status_code == 404 and missing.json()["error"]["code"] == "asset_not_found")
        for name in ("nested", "file-link.txt", "directory-link/content.txt"):
            rejected = session.get(BASE + f"/static/fixture-types/{name}", timeout=3)
            check(f"static entry {name} returns asset_not_found",
                  rejected.status_code == 404 and rejected.json()["error"]["code"] == "asset_not_found")
        nested = session.get(BASE + "/static/fixture-types/nested/content.txt", timeout=3)
        check("a regular file in a nested static directory is served",
              nested.status_code == 200 and nested.content == STATIC_NESTED_TEXT)
        check_contents(session, "/static/fixture-small.bin", STATIC_SMALL_SIZE, small_digest)
        baseline = {service: peak_rss_kib(container) for service, container in containers.items()}
        with get_with_small_receive_buffer(target) as first:
            check_prefix(first)
            with get_with_small_receive_buffer(target) as second:
                check_prefix(second)
                check_busy(session)
                ingress_held_peak = peak_rss_kib(containers["ingress"])
            head = head_after_slot_release(session, target)
            check("disconnecting one static client frees a slot for HEAD",
                  head.status_code == 200 and head.headers.get("Content-Length") == str(LARGE_FILE_SIZE))
            with get_with_small_receive_buffer(target) as replacement:
                check_prefix(replacement)
                check_busy(session)
        check("static slots are available again after both clients disconnect",
              head_after_slot_release(session, target).status_code == 200)
        check_contents(session, target, LARGE_FILE_SIZE, large_digest)
        check_peak_growth({"proxy": containers["proxy"]}, baseline, "concurrent static download")
        ingress_peak = peak_rss_kib(containers["ingress"])
        print(f'ingress concurrent static download peak RSS {baseline["ingress"] / 1024:.1f}'
              f" -> {ingress_held_peak / 1024:.1f} -> {ingress_peak / 1024:.1f} MiB")


def check_slow_reader(compose, env, session, file_id):
    size = LARGE_FILE_SIZE
    target = f"/storage/files/{file_id}"
    containers = ingress_containers(compose, env)
    baseline = {service: peak_rss_kib(container) for service, container in containers.items()}
    check("the relay is ready to observe a client-paused download",
          fixture_stats(compose, env, "client-download", "POST")
          == {"watchedDownloadActive": False, "watchedDownloadBytes": 0})
    headers = {"Cookie": f'__Host-session={session.cookies.get("__Host-session")}'}
    with get_with_small_receive_buffer(target, headers) as response:
        check("the paused client receives the expected download prefix",
              response.status == 200 and response.getheader("Content-Length") == str(size)
              and response.read(1024) == bytes(range(256)) * 4)
        time.sleep(0.5)
        held = session.get(BASE + target, headers={"Range": "bytes=0-31"}, timeout=3)
        check("a paused client retains the storage permit",
              held.status_code == 503 and held.json()["error"]["code"] == "storage_busy")
        check_peak_growth(containers, baseline, "paused download")
        observed = fixture_stats(compose, env, "client-download")
        print(f'storage relayed {observed["watchedDownloadBytes"] / (1024 * 1024):.2f} MiB before client close')
        check("the storage relay does not finish sending the file to a paused client",
              observed["watchedDownloadActive"] and 1024 <= observed["watchedDownloadBytes"] < size)

    head = head_after_slot_release(session, target)
    check("the proxy recovers its storage permit after the paused client disconnects",
          head.status_code == 200 and head.headers.get("Content-Length") == str(size))
    result = session.get(BASE + target, headers={"Range": "bytes=0-31"}, timeout=5)
    check("a new range download returns the expected bytes after client disconnect",
          result.status_code == 206 and result.content == bytes(range(32)))


def check_slow_storage_receiver(compose, env, session, csrf, ready_file):
    size = LARGE_FILE_SIZE
    file_id = allocate_file(session, csrf, size)
    target = f"/storage/files/{file_id}"
    containers = ingress_containers(compose, env)
    baseline = {service: peak_rss_kib(container) for service, container in containers.items()}
    armed = fixture_stats(compose, env, "storage-upload", "POST")
    check("the storage relay is ready to pause the next upload",
          armed == {"pausedUploadAttempts": 0, "pausedUploadBytes": 0, "uploadHeld": False})
    sent = 0
    expected = hashlib.sha256()
    block = bytes(range(256)) * 256
    origin = urlsplit(BASE)
    tls = ssl.create_default_context(cafile=smoke_options.ca)

    def upload():
        nonlocal sent
        with closing(HTTPSConnection(origin.hostname, origin.port, timeout=15, context=tls)) as connection:
            connection.connect()
            connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, len(block))
            connection.putrequest("PUT", target)
            connection.putheader("Cookie", f'__Host-session={session.cookies.get("__Host-session")}')
            connection.putheader("Origin", BASE)
            connection.putheader("X-CSRF-Token", csrf)
            connection.putheader("Content-Length", str(size))
            connection.putheader("Content-Type", "application/octet-stream")
            connection.endheaders()
            for index in range(size // len(block)):
                chunk = index.to_bytes(4, "big") + block[4:]
                connection.send(chunk)
                sent += len(chunk)
                expected.update(chunk)
            with connection.getresponse() as response:
                return response.status

    with ThreadPoolExecutor(max_workers=1) as executor:
        sender = executor.submit(upload)
        try:
            deadline = time.monotonic() + 3
            while True:
                observed = fixture_stats(compose, env, "storage-upload")
                if observed["uploadHeld"] or sender.done() or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            check("the relay pauses after receiving part of the upload",
                  observed["uploadHeld"] and observed["pausedUploadAttempts"] == 1
                  and 0 < observed["pausedUploadBytes"] < size)
            held = session.head(f"{BASE}/storage/files/{ready_file}", timeout=3)
            check("the paused upload holds the only storage permit",
                  held.status_code == 503 and held.headers.get("Retry-After") == "1")
            # Allow transport buffers to fill under emulation. Resume as soon
            # as the sender shows a full 250 ms interval without progress.
            deadline = time.monotonic() + 5
            while True:
                before = sent
                time.sleep(0.25)
                observed_sent = sent
                if observed_sent == before or sender.done() or time.monotonic() >= deadline:
                    break
            print(f"client sent {observed_sent / (1024 * 1024):.2f} MiB before the storage relay resumed")
            check("the sender stops making progress before sending the entire file",
                  not sender.done() and 0 < observed_sent == before < size,
                  f"{before} bytes at the start of the interval; {observed_sent} after 250 ms")
        finally:
            fixture_stats(compose, env, "storage-upload", "PATCH")
        check("the same PUT completes after the storage relay resumes", sender.result(timeout=20) == 201)

    observed = fixture_stats(compose, env, "storage-upload")
    check("the resumed relay receives the full upload without a second PUT",
          observed == {"pausedUploadAttempts": 1, "pausedUploadBytes": size, "uploadHeld": False})
    check_peak_growth(containers, baseline, "paused upload")
    check("the resumed upload reaches ready through its completion notification", wait_for_file(session, file_id))
    digest = hashlib.sha256()
    count = 0
    with session.get(BASE + target, stream=True, timeout=15) as response:
        check("the resumed upload releases the permit and serves the expected length",
              response.status_code == 200 and response.headers.get("Content-Length") == str(size))
        for chunk in response.iter_content(chunk_size=len(block)):
            count += len(chunk)
            digest.update(chunk)
    check("the resumed upload preserves the length and SHA-256",
          count == size and digest.digest() == expected.digest())


def check_storage_throttling(compose, env, session, csrf, ready_file, payload):
    containers = ingress_containers(compose, env)
    proxy = {"proxy": containers["proxy"]}
    file_id = allocate_file(session, csrf, len(payload))
    ready_path = f"/storage/files/{ready_file}"

    def check_throttle(method, request):
        control = f"throttle-{method.lower()}"
        armed = fixture_stats(compose, env, control, "POST")
        check(f"the local storage relay arms a single {method} throttling response",
              armed == {"method": method, "attempts": 0, "bytes": 0, "closed": False})
        baseline = {"proxy": peak_rss_kib(proxy["proxy"])}
        failed = request()
        check(f"storage {method} 429 becomes a private empty 502 without provider headers",
              failed.status_code == 502 and failed.headers.get("Content-Length") == "0"
              and failed.content == b"" and failed.headers.get("Cache-Control") == "private, no-store"
              and failed.headers.get("X-Content-Type-Options") == "nosniff"
              and "Retry-After" not in failed.headers and "X-Fixture-Provider-Diagnostic" not in failed.headers,
              f"status {failed.status_code}; {len(failed.content)} response bytes")
        deadline = time.monotonic() + 5
        while True:
            state = fixture_stats(compose, env, control)
            if state["closed"] or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        print(f"storage emitted {state['bytes'] / (1024 * 1024):.2f} MiB for the {method} 429")
        check(f"the {method} error stream closes and storage sees no automatic retry",
              state["closed"] and state["attempts"] == 1 and 0 < state["bytes"] <= LARGE_FILE_SIZE)
        check_peak_growth(proxy, baseline, f"storage {method} throttling")
        head = head_after_slot_release(session, ready_path)
        check(f"the storage permit is available after the {method} 429",
              head.status_code == 200 and head.headers.get("Content-Length") == str(len(payload)))

    check_throttle("PUT", lambda: put(session, file_id, csrf, payload))
    record = session.get(f"{BASE}/api/files/{file_id}", timeout=5)
    check("the throttled upload stays pending without a completion",
          record.status_code == 200 and record.json()["status"] == "pending")
    check("an explicit retry of the same upload succeeds and emits completion",
          put(session, file_id, csrf, payload).status_code == 201 and wait_for_file(session, file_id)
          and fixture_stats(compose, env, "throttle-put")["attempts"] == 2)

    def download():
        return session.get(BASE + ready_path, timeout=5)

    check_throttle("GET", download)
    recovered = download()
    check("an explicit download after throttling returns the original bytes",
          recovered.status_code == 200 and recovered.content == payload
          and fixture_stats(compose, env, "throttle-get")["attempts"] == 2)


def check_storage_tls_rejection(session, file_id, csrf, payload, cause):
    response = put(session, file_id, csrf, payload)
    check(f"the proxy rejects storage TLS with {cause}",
          response.status_code == 502 and response.headers.get("Content-Type", "").startswith("application/json")
          and response.json()["error"]["code"] == "upstream_failed",
          f"status {response.status_code}; {len(response.content)} response bytes")
    record = session.get(f"{BASE}/api/files/{file_id}", timeout=5)
    check("the rejected storage connection leaves the file pending",
          record.status_code == 200 and record.json()["status"] == "pending")


def check_trusted_storage(session, file_id, csrf, payload):
    response = put(session, file_id, csrf, payload)
    check("trusted storage TLS accepts the upload and completion is delivered",
          response.status_code == 201 and wait_for_file(session, file_id), f"PUT status {response.status_code}")
    path = f"{BASE}/storage/files/{file_id}"
    properties = session.head(path, timeout=10)
    check("trusted storage TLS returns the saved object's length",
          properties.status_code == 200 and properties.headers.get("Content-Length") == str(len(payload)))
    tail = session.get(path, headers={"Range": "bytes=-7"}, timeout=10)
    check("trusted storage TLS retrieves the correct suffix range",
          tail.status_code == 206 and tail.content == payload[-7:])


def storage_rotation_certificates(directory):
    directory.mkdir()
    ca_cert, ca_key = fixture_certificate(directory, "next-storage-ca", subject_alt_name="DNS:localhost")
    ca_key.chmod(0o600)
    (directory / "index.txt").touch()
    (directory / "serial").write_text("1000\n")
    (directory / "issuing.cnf").write_text("""[ca]
default_ca = fixture
[fixture]
database = index.txt
serial = serial
new_certs_dir = .
default_md = sha256
policy = subject
x509_extensions = leaf
[subject]
commonName = supplied
[leaf]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost,IP:::1
""")
    now = datetime.now(timezone.utc)
    signed = []
    for name, start, end in (("expired", now - timedelta(days=2), now - timedelta(days=1)),
                             ("valid", now - timedelta(minutes=1), now + timedelta(hours=12))):
        cert, key, request = (directory / f"{name}-{kind}.pem" for kind in ("cert", "key", "csr"))
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-batch",
                        "-subj", f"/CN=BareAppProxy test storage {name}", "-keyout", key, "-out", request],
                       check=True, capture_output=True, timeout=20)
        subprocess.run(["openssl", "ca", "-batch", "-notext", "-config", "issuing.cnf", "-cert", ca_cert,
                        "-keyfile", ca_key, "-startdate", start.strftime("%Y%m%d%H%M%SZ"),
                        "-enddate", end.strftime("%Y%m%d%H%M%SZ"), "-in", request, "-out", cert],
                       cwd=directory, check=True, capture_output=True, timeout=15)
        key.chmod(0o644)
        signed.append((cert, key))
    expired, valid = signed
    verify = ["openssl", "verify", "-purpose", "sslserver", "-verify_hostname", "localhost", "-CAfile", ca_cert]
    result = subprocess.run([*verify, expired[0]], capture_output=True, text=True, timeout=10)
    check("the expired fixture leaf fails verification at depth zero for expiry",
          result.returncode != 0 and "error 10 at 0 depth" in result.stderr)
    subprocess.run([*verify, valid[0]], check=True, capture_output=True, timeout=10)
    return ca_cert, expired, valid


def proxy_ca_override(override, ca):
    override.write_text(f"""services:
  proxy:
    environment:
      SSL_CERT_FILE: /fixture-outbound-ca.pem
    volumes:
      - {json.dumps(str(ca) + ":/fixture-outbound-ca.pem:ro")}
""")
    return override


def check_storage_ca_rotation(compose, env, directory, original_trust, idp_cert, old_ca,
                              session, me, original_id, payload):
    next_ca, expired_leaf, valid_leaf = storage_rotation_certificates(directory / "issued")
    overlap_ca = directory / "overlap-ca.pem"
    next_only_ca = directory / "next-only-ca.pem"
    next_only_ca.write_bytes(idp_cert.read_bytes() + next_ca.read_bytes())
    overlap_ca.write_bytes(next_only_ca.read_bytes() + old_ca.read_bytes())
    overlap = proxy_ca_override(directory / "overlap-ca.yaml", overlap_ca)
    next_only = proxy_ca_override(directory / "next-only-ca.yaml", next_only_ca)

    def recreate(service, override=None):
        stack = [*compose, "-f", str(override)] if override else compose
        subprocess.run([*stack, "up", "--no-build", "--no-deps", "--force-recreate", "-d", service],
                       cwd=ROOT, env=env, check=True, timeout=40)
        wait_ready()

    def use_leaf(leaf):
        cert, key = leaf
        override = directory / "rotation-leaf.yaml"
        override.write_text(f"""services:
  ingress:
    volumes:
      - {json.dumps(str(cert) + ":/fixture-storage/cert.pem:ro")}
      - {json.dumps(str(key) + ":/fixture-storage/key.pem:ro")}
""")
        recreate("ingress", override)

    def container(service):
        return subprocess.check_output([*compose, "ps", "-q", service], cwd=ROOT, env=env,
                                       text=True, timeout=10).strip()

    path = f"{BASE}/storage/files/{original_id}"
    csrf = me["csrfToken"]
    cookie = session.cookies["__Host-session"]
    redis_id = container("redis")

    recreate("proxy", overlap)
    stored = session.get(path, timeout=10)
    check("the old storage certificate works after both trust anchors are loaded",
          stored.status_code == 200 and stored.content == payload)
    proxy_id = container("proxy")

    next_id = allocate_file(session, csrf, len(payload))
    use_leaf(expired_leaf)
    check_storage_tls_rejection(session, next_id, csrf, payload, "an expired leaf from the trusted new CA")
    use_leaf(valid_leaf)
    check_trusted_storage(session, next_id, csrf, payload)
    check("changing the server leaf does not replace the proxy with both trust anchors",
          bool(proxy_id) and container("proxy") == proxy_id)

    recreate("proxy", next_only)
    stored = session.get(path, timeout=10)
    check("the new anchor alone permits reading pre-rotation data",
          stored.status_code == 200 and stored.content == payload)
    recreate("ingress")
    rollback_id = allocate_file(session, csrf, len(payload))
    check_storage_tls_rejection(session, rollback_id, csrf, payload, "the retired trust anchor")
    recreate("proxy", original_trust)
    check_trusted_storage(session, rollback_id, csrf, payload)

    identity = session.get(BASE + "/auth/me", timeout=5)
    check("rotation and rollback preserve the Redis container and original browser session",
          bool(redis_id) and container("redis") == redis_id and identity.status_code == 200
          and identity.json()["principalId"] == me["principalId"] and session.cookies["__Host-session"] == cookie)


def check_azure_suffix_metadata(compose, env, session, file_id, payload):
    path = f"{BASE}/storage/files/{file_id}"
    byte_range = f"bytes={len(payload) - 7}-{len(payload) - 1}"

    def suffix():
        return session.get(path, headers={"Range": "bytes=-7"}, timeout=5)

    try:
        stale = fixture_stats(compose, env, "suffix-metadata", "POST")["tag"]
        rejected = suffix()
        check("Azurite rejects a suffix GET bound to the stale metadata ETag",
              rejected.status_code == 412 and not rejected.content
              and rejected.headers.get("Cache-Control") == "private, no-store"
              and "x-ms-error-code" not in rejected.headers,
              f"status {rejected.status_code}; {len(rejected.content)} response bytes")
        check("the proxy sends one HEAD and one conditional GET with the translated range",
              fixture_stats(compose, env, "suffix-metadata")
              == {"tag": stale, "heads": 1, "gets": 1, "range": byte_range, "matchesTag": True, "status": 412})

        weak = fixture_stats(compose, env, "suffix-metadata", "PATCH")["tag"]
        invalid = suffix()
        check("Azure suffix download rejects a weak metadata ETag before starting a GET",
              invalid.status_code == 502
              and invalid.json() == {"error": {"code": "storage_metadata_invalid",
                                               "requestId": invalid.headers.get("X-Request-Id")}}
              and fixture_stats(compose, env, "suffix-metadata")
              == {"tag": weak, "heads": 1, "gets": 0, "range": None, "matchesTag": False, "status": None},
              f"status {invalid.status_code}")
    finally:
        fixture_stats(compose, env, "suffix-metadata", "DELETE")

    recovered = suffix()
    check("an explicit suffix request with current metadata returns the exact bytes",
          recovered.status_code == 206
          and recovered.headers.get("Content-Range") == f"bytes {byte_range.removeprefix('bytes=')}/{len(payload)}"
          and recovered.headers.get("Content-Length") == "7" and recovered.content == payload[-7:],
          f"status {recovered.status_code}; {len(recovered.content)} response bytes")


def check_auth_log_events(compose, env, failures, revocations, private_values):
    deadline = time.monotonic() + 2
    while True:
        output = proxy_log_output(compose, env)
        records = log_fields(output)
        keys = {(record.get("request_id"), record.get("event")) for record in records}
        if all((request_id, "access") in keys for request_id in failures.keys() | revocations.keys()):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    for request_id, (event, route, status, error_code) in failures.items():
        matched = [record for record in records if record.get("request_id") == request_id]
        expected = (route, status, error_code)
        for kind in (event, "access"):
            found = [(record.get("route_id"), record.get("status"), record.get("error_code"))
                     for record in matched if record.get("event") == kind]
            check(f"{kind} correlates the {route} error using only its request ID", found == [expected])

    if revocations:
        seen = [(record.get("request_id"), record.get("reason")) for record in records
                if record.get("event") == "session_revoked"]
        check("session revocation events match the confirmed removals",
              len(seen) == len(revocations) and dict(seen) == revocations)
    check("proxy logs omit fixture secrets, identity, request input and IdP error details",
          all(value and value not in output for value in private_values))


def idp_stats(observer, idp_cert):
    result = observer.get(TLS_FIXTURE_ISSUER + "/health", verify=idp_cert, timeout=3)
    result.raise_for_status()
    return result.json()


def arm_token_mode(observer, idp_cert, mode):
    result = observer.post(TLS_FIXTURE_ISSUER + "/_fixture/token-fault", params={"mode": mode},
                           verify=idp_cert, timeout=3)
    check(f"the local IdP arms {mode}", result.status_code == 200 and result.json() == {"armed": mode})


def check_oidc_cancellation_and_redirect(idp_cert, compose, env):
    def login_cookie(browser: requests.Session) -> dict[str, str]:
        return {name: value for name, value in browser.cookies.items()
                if name.startswith("__Host-bap-login-")}

    def expires_attempt(reply: requests.Response, browser: requests.Session, attempt: dict[str, str]) -> bool:
        expiration = reply.headers.get("Set-Cookie", "")
        return (len(attempt) == 1 and not set(attempt).intersection(browser.cookies.keys())
                and expiration.startswith(next(iter(attempt)) + "=; ") and "Max-Age=0" in expiration)

    def repeat_callback(callback: str, attempt: dict[str, str]) -> requests.Response:
        with client() as stale_browser:
            cookie_header = "; ".join(f"{name}={value}" for name, value in attempt.items())
            return stale_browser.get(callback, headers={"Cookie": cookie_header}, allow_redirects=False, timeout=5)

    failures = {}
    private_values = []
    with client() as observer, client() as browser:
        before = idp_stats(observer, idp_cert)
        callback = begin_login(browser, "cancel", issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
        query = parse_qs(urlsplit(callback).query)
        check("the IdP cancellation returns an error without an authorization code",
              query.get("error") == ["access_denied"] and "code" not in query)
        attempt = login_cookie(browser)
        reply = browser.get(callback, allow_redirects=False, timeout=5)
        request_id = reply.headers.get("X-Request-Id")
        check("cancelling at the IdP leaves the browser unauthenticated without exchanging a code",
              reply.status_code == 401
              and reply.json() == {"error": {"code": "login_cancelled", "requestId": request_id}}
              and "__Host-session" not in browser.cookies
              and idp_stats(observer, idp_cert)["codeRequests"] == before["codeRequests"]
              and browser.get(BASE + "/auth/me", timeout=5).status_code == 401)
        failures[request_id] = ("oidc_failed", "auth-callback", 401, "login_cancelled")
        private_values.extend((query["state"][0], query["error_description"][0], *attempt.values()))
        check("cancellation expires only the completed browser attempt",
              expires_attempt(reply, browser, attempt))
        repeated = repeat_callback(callback, attempt)
        check("the cancelled attempt was consumed even if the browser retains its old cookie",
              repeated.status_code == 401 and repeated.json()["error"]["code"] == "login_transaction_invalid"
              and "Set-Cookie" not in repeated.headers
              and idp_stats(observer, idp_cert)["codeRequests"] == before["codeRequests"])

        callback = begin_login(browser, "alice", issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
        attempt = login_cookie(browser)
        arm_token_mode(observer, idp_cert, "code_redirect")
        reply = browser.get(callback, allow_redirects=False, timeout=8)
        request_id = reply.headers.get("X-Request-Id")
        check("a token endpoint redirect is rejected without a browser redirect or session",
              reply.status_code == 401
              and reply.json() == {"error": {"code": "oidc_exchange_failed", "requestId": request_id}}
              and "Location" not in reply.headers and "__Host-session" not in browser.cookies
              and browser.get(BASE + "/auth/me", timeout=5).status_code == 401)
        failures[request_id] = ("oidc_failed", "auth-callback", 401, "oidc_exchange_failed")
        query = parse_qs(urlsplit(callback).query)
        private_values.extend((query["state"][0], query["code"][0], *attempt.values()))
        check("the failed exchange expires only the completed browser attempt",
              expires_attempt(reply, browser, attempt))
        repeated = repeat_callback(callback, attempt)
        observed = idp_stats(observer, idp_cert)
        check("the failed login consumes the transaction and does not retry the exchange",
              repeated.status_code == 401 and repeated.json()["error"]["code"] == "login_transaction_invalid"
              and observed["codeRequests"] == before["codeRequests"] + 1)
        check("the proxy does not contact the token redirect destination",
              observed["tokenRedirectRequests"] == before["tokenRedirectRequests"])
        check("cancellation and redirect rejection have separate request IDs", len(failures) == 2)
        login("alice", session=browser, issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
    check_auth_log_events(compose, env, failures, {}, private_values)


def check_identity_faults(idp_cert, compose, env):
    failures, revocations = {}, {}
    private_values = []
    with client() as observer:
        # The refresh wait is as long as the IdP fixture's HTTP keep-alive.
        # Send each observation on a fresh connection across that boundary.
        observer.headers["Connection"] = "close"

        callback_faults = {
            "code_unavailable": (503, "oidc_transport_failed"),
            "code_oversize": (503, "oidc_transport_failed"),
            "code_wrong_issuer": (401, "id_token_invalid"),
            "code_wrong_audience": (401, "id_token_invalid"),
            "code_wrong_nonce": (401, "id_token_invalid"),
            "code_expired_token": (401, "id_token_invalid"),
            "code_future_not_before": (401, "id_token_invalid"),
            "code_wrong_access_hash": (401, "id_token_invalid"),
            "code_wrong_authorized_party": (401, "id_token_invalid"),
        }
        for mode, (status, error_code) in callback_faults.items():
            with client() as browser:
                before = idp_stats(observer, idp_cert)["codeRequests"]
                callback = begin_login(browser, "alice", issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
                original_cookie_values = list(browser.cookies.values())
                arm_token_mode(observer, idp_cert, mode)
                failed = browser.get(callback, allow_redirects=False, timeout=8)
                check(f"the {mode} callback returns a safe {status} without issuing a session",
                      failed.status_code == status
                      and failed.json() == {"error": {"code": error_code,
                                                     "requestId": failed.headers.get("X-Request-Id")}}
                      and "Location" not in failed.headers and "__Host-session" not in browser.cookies,
                      f"status {failed.status_code}")
                failures[failed.headers["X-Request-Id"]] = (
                    "oidc_failed", "auth-callback", status, error_code,
                )
                query = parse_qs(urlsplit(callback).query)
                private_values.extend((query["code"][0], query["state"][0], *original_cookie_values))
                repeated = browser.get(callback, headers={"Cookie": failed.request.headers["Cookie"]},
                                       allow_redirects=False, timeout=5)
                check("the failed login consumes the transaction and does not retry the exchange",
                      repeated.status_code == 401 and repeated.json()["error"]["code"] == "login_transaction_invalid"
                      and idp_stats(observer, idp_cert)["codeRequests"] == before + 1)
                check("the failed callback leaves the browser unauthenticated",
                      browser.get(BASE + "/auth/me", timeout=5).status_code == 401)

        refresh_faults = ("rotated_refresh_timeout", "refresh_wrong_authorized_party",
                          "refresh_future_not_before")
        for mode in refresh_faults:
            with client() as browser:
                _, me = login("alice", session=browser, issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
                csrf = me["csrfToken"]
                old_cookies = browser.cookies.copy()
                before = idp_stats(observer, idp_cert)["refreshRequests"]
                arm_token_mode(observer, idp_cert, mode)
                start = time.monotonic()
                failed = mutate(browser, "/auth/refresh", csrf)
                elapsed = time.monotonic() - start
                observed = idp_stats(observer, idp_cert)
                request_id = failed.headers.get("X-Request-Id")
                check(f"the {mode} refresh returns reauthentication_required without issuing a session",
                      failed.status_code == 401
                      and failed.json() == {"error": {"code": "reauthentication_required", "requestId": request_id}}
                      and "__Host-session" not in failed.cookies and observed["refreshRequests"] == before + 1,
                      f"status {failed.status_code}")
                if mode == "rotated_refresh_timeout":
                    check("refresh times out while the IdP response is in flight after rotation",
                          observed["refreshInFlight"] == 1 and 4 <= elapsed < 7, f"{elapsed:.2f}s")
                failures[request_id] = ("refresh_failed", "auth-refresh", 401, "reauthentication_required")
                revocations[request_id] = "refresh_failed"
                private_values.extend((me["principalId"], csrf, old_cookies["__Host-session"]))
            with client() as replay:
                replay.cookies.update(old_cookies)
                check("the old session cannot authenticate or send another refresh to the IdP",
                      replay.get(BASE + "/auth/me", timeout=5).status_code == 401
                      and mutate(replay, "/auth/refresh", csrf).status_code == 401
                      and idp_stats(observer, idp_cert)["refreshRequests"] == before + 1)
        with client() as fresh:
            arm_token_mode(observer, idp_cert, "code_matching_authorized_party")
            _, current = login("alice", session=fresh, issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
            check("a new login with the configured authorized party preserves the principal",
                  current["principalId"] == me["principalId"])
            before = idp_stats(observer, idp_cert)["refreshRequests"]
            arm_token_mode(observer, idp_cert, "refresh_matching_authorized_party")
            renewed = mutate(fresh, "/auth/refresh", current["csrfToken"])
            check("a refresh with the configured authorized party renews the session",
                  renewed.status_code == 204 and "__Host-session" in renewed.cookies
                  and idp_stats(observer, idp_cert)["refreshRequests"] == before + 1)

            active = fresh.get(BASE + "/auth/me", timeout=5).json()
            query = "fixture-query-log-sentinel-6fd23d5b"
            body = b"fixture-body-log-sentinel-71c8488a"
            authorization = "Bearer fixture-auth-header-sentinel-1ae0ca00"
            echoed = mutate(fresh, f"/api/echo?marker={query}", active["csrfToken"],
                            headers={"Authorization": authorization}, data=body)
            check("the authenticated API receives the log probe query and body",
                  echoed.status_code == 200 and echoed.json()["query"] == {"marker": query}
                  and echoed.json()["bodySha256"] == hashlib.sha256(body).hexdigest())
            private_values.extend((query, body.decode(), authorization.removeprefix("Bearer "),
                                   active["csrfToken"], fresh.cookies["__Host-session"]))
            logged_out = mutate(fresh, "/auth/logout", active["csrfToken"])
            check("explicit logout clears the refreshed session",
                  logged_out.status_code == 204 and fresh.get(BASE + "/auth/me", timeout=5).status_code == 401)
            revocations[logged_out.headers["X-Request-Id"]] = "logout"
        failure_count = len(callback_faults) + len(refresh_faults)
        check("each authentication fault and logout has a distinct request ID",
              len(failures) == failure_count
              and len(failures.keys() | revocations.keys()) == failure_count + 1)
        check_auth_log_events(compose, env, failures, revocations, private_values)


def check_refresh_after_jwks_expiry(idp_cert, browser, observer, principal, compose, env):
    identity = browser.get(BASE + "/auth/me", timeout=5)
    check("the session can start a refresh after the IdP key cache expires",
          identity.status_code == 200 and identity.json()["principalId"] == principal)
    csrf = identity.json()["csrfToken"]
    before = idp_stats(observer, idp_cert)

    def control(mode):
        response = observer.post(TLS_FIXTURE_ISSUER + "/_fixture/discovery-fault", params={"mode": mode},
                                 verify=idp_cert, timeout=3)
        check(f"the IdP can {mode} the discovery fault",
              response.status_code == 200 and response.json() == {"discoveryFault": mode})

    control("arm")
    with ThreadPoolExecutor(max_workers=1) as workers:
        refresh = workers.submit(mutate, browser, "/auth/refresh", csrf)
        try:
            deadline = time.monotonic() + 3
            observed = idp_stats(observer, idp_cert)
            while not observed["discoveryInFlight"] and time.monotonic() < deadline:
                time.sleep(0.05)
                observed = idp_stats(observer, idp_cert)
            check("the refresh waits for discovery without reaching token exchange",
                  observed["discoveryInFlight"] and observed["refreshRequests"] == before["refreshRequests"])
            leases = subprocess.check_output(
                [*compose, "exec", "-T", "redis", "sh", "-ec",
                 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --scan --pattern "$1"',
                 "redis", "bap:demo:v1:refresh-lock:*"],
                cwd=ROOT, env=env, text=True, timeout=3,
            )
            check("the proxy holds no Redis refresh lease during discovery", not leases.strip())
        finally:
            control("release")
        failed = refresh.result(timeout=10)

    check("failed discovery returns 503 without replacing the session cookie",
          failed.status_code == 503
          and failed.json()["error"]["code"] == "identity_provider_unavailable"
          and "__Host-session" not in failed.cookies)
    recovered = browser.get(BASE + "/auth/me", timeout=5)
    observed = idp_stats(observer, idp_cert)
    check("failed discovery preserves the session and unused refresh token",
          recovered.status_code == 200 and recovered.json()["principalId"] == principal
          and observed["refreshRequests"] == before["refreshRequests"]
          and observed["jwksRequests"] == before["jwksRequests"])

    renewed = mutate(browser, "/auth/refresh", recovered.json()["csrfToken"])
    observed = idp_stats(observer, idp_cert)
    current = browser.get(BASE + "/auth/me", timeout=5)
    check("discovery recovery fetches JWKS and exchanges the original token once",
          renewed.status_code == 204 and "__Host-session" in renewed.cookies
          and observed["refreshRequests"] == before["refreshRequests"] + 1
          and observed["jwksRequests"] == before["jwksRequests"] + 1
          and current.status_code == 200 and current.json()["principalId"] == principal)


def check_signing_key_rotation(idp_cert, session, principal, cache_ready, compose, env, *, wait_for_expiry):
    with client() as observer, client() as refresh_browser:
        def fetches():
            health = observer.get(TLS_FIXTURE_ISSUER + "/health", verify=idp_cert, timeout=3)
            health.raise_for_status()
            return health.json()["jwksRequests"]

        def change_key(mode):
            result = observer.post(TLS_FIXTURE_ISSUER + "/_fixture/signing-key", params={"mode": mode},
                                   verify=idp_cert, timeout=3)
            check(f"the local IdP can {mode} its signing key",
                  result.status_code == 200 and bool(result.json()["kid"]))
            return result.json()["kid"]

        if wait_for_expiry:
            login("alice", session=refresh_browser, issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
        before = fetches()
        kid = change_key("rotate")
        with client() as browser:
            callback = begin_login(browser, "alice", issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
            rejected = browser.get(callback, allow_redirects=False, timeout=8)
            check("the cached JWKS rejects a token signed with the new key before expiry",
                  rejected.status_code == 401 and rejected.json()["error"]["code"] == "id_token_invalid"
                  and "__Host-session" not in browser.cookies and fetches() == before,
                  f"status {rejected.status_code}")
        existing = session.get(BASE + "/auth/me", timeout=5)
        check("the existing session works while the IdP signing key changes",
              existing.status_code == 200 and existing.json()["principalId"] == principal)

        if wait_for_expiry:
            delay = max(0, cache_ready + JWKS_CACHE_SECONDS + 1 - time.monotonic())
            print(f"Waiting {delay:.0f}s for the JWKS cache to expire on the running proxy")
            time.sleep(delay)
            check_refresh_after_jwks_expiry(idp_cert, refresh_browser, observer, principal, compose, env)
        else:
            check("the IdP restores the currently cached signing key", change_key("reset") != kid)

        with client() as recovered:
            _, current = login("alice", session=recovered, issuer=TLS_FIXTURE_ISSUER, issuer_ca=idp_cert)
            check("a fresh login succeeds with the expected JWKS fetch count",
                  current["principalId"] == principal and fetches() == before + int(wait_for_expiry))
        refreshed = [fields for fields in proxy_log_fields(compose, env)
                     if fields.get("event") == "oidc_keys_loaded" and fields.get("refreshed")]
        expected = [{"event": "oidc_keys_loaded", "provider": "demo", "refreshed": True}] if wait_for_expiry else []
        check("the key reload event matches an actual JWKS refresh", refreshed == expected)


def hold_shutdown_completion(compose, env, session, csrf, pending, size):
    baseline = fixture_stats(compose, env, "completion", "POST")["completionAttempts"]
    first = put(session, pending, csrf, b"p" * size)
    check("the stored file initially succeeds while its completion response is held", first.status_code == 201)
    deadline = time.monotonic() + 2
    while True:
        state = fixture_stats(compose, env, "completion")
        if state["completionHeld"] or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    check("one completion is held before shutdown begins",
          state == {"completionAttempts": baseline + 1, "completionHeld": True})
    return first.headers["X-Request-Id"], baseline


def check_completion_only_shutdown(compose, env, session, csrf):
    proxy = subprocess.check_output([*compose, "ps", "-q", "proxy"], cwd=ROOT, env=env,
                                    text=True, timeout=10).strip()
    check("the disposable proxy is running before the completion-only shutdown test", bool(proxy))
    pending = allocate_file(session, csrf, 1)
    request_id, baseline = hold_shutdown_completion(compose, env, session, csrf, pending, 1)
    deadline = time.monotonic() + 2
    while True:
        recorded = any(fields.get("event") == "access" and fields.get("request_id") == request_id
                       for fields in proxy_log_fields(compose, env))
        if recorded or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    check("the upload is finished before SIGTERM while its notification is still held", recorded)

    started = time.monotonic()
    subprocess.run(["docker", "kill", "--signal=TERM", proxy], check=True, capture_output=True, timeout=5)
    # Leave the proxy without any open request for longer than its runtime teardown interval.
    time.sleep(max(0, started + 2.5 - time.monotonic()))
    state = fixture_stats(compose, env, "completion", "PATCH")
    check("the notification stays connected during shutdown with no HTTP work",
          state == {"completionAttempts": baseline + 1, "completionHeld": True})
    exit_code = subprocess.check_output(["docker", "wait", proxy], text=True, timeout=10).strip()
    events = [(event, fields.get("status"))
              for fields in proxy_log_fields(compose, env)
              if (event := fields.get("event")) in ("shutdown_started", "shutdown_drained", "shutdown_deadline")
              or (event in ("completion_delivered", "completion_failed") and fields.get("request_id") == request_id)]
    check("the proxy handles the released notification response before finishing the drain",
          exit_code == "0" and events == [("shutdown_started", None), ("completion_failed", 503),
                                           ("shutdown_drained", None)],
          f"proxy exit code {exit_code}; events {events}")
    subprocess.run([*compose, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                   cwd=ROOT, env=env, check=True, timeout=40)
    wait_ready()


def pause_shutdown_upload(compose, env, session, csrf, executor, committing, payload):
    armed = fixture_stats(compose, env, "storage-upload", "POST")
    check("the storage relay arms a PUT for the shutdown test",
          armed == {"pausedUploadAttempts": 0, "pausedUploadBytes": 0, "uploadHeld": False})
    cookies = session.cookies.copy()

    def upload():
        with client() as writer:
            writer.cookies.update(cookies)
            return put(writer, committing, csrf, payload)

    result = executor.submit(upload)
    deadline = time.monotonic() + 2
    while True:
        state = fixture_stats(compose, env, "storage-upload")
        if state["uploadHeld"] or result.done() or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    check("storage has received only part of the second PUT before SIGTERM",
          state["uploadHeld"] and state["pausedUploadAttempts"] == 1
          and 0 < state["pausedUploadBytes"] < len(payload) and not result.done())
    return result


def release_shutdown_upload(compose, env, committing, baseline, result):
    fixture_stats(compose, env, "storage-upload", "PATCH")
    completed = result.result(timeout=5)
    check("the in-flight PUT commits during shutdown",
          completed.status_code == 201 and completed.headers.get("Location") == f"/storage/files/{committing}"
          and not completed.content)
    request_id = completed.headers["X-Request-Id"]
    deadline = time.monotonic() + 1
    while True:
        submitted = any(fields.get("event") == "access" and fields.get("request_id") == request_id
                        for fields in proxy_log_fields(compose, env))
        if submitted or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    check("the proxy records the completed PUT before the held notification is released", submitted)
    state = fixture_stats(compose, env, "completion", "PATCH")
    check("the completed PUT queues its notification while the only worker is held",
          state == {"completionAttempts": baseline + 1, "completionHeld": True},
          f"relay attempts since arming: {state['completionAttempts'] - baseline}, "
          f"first completion still held: {state['completionHeld']}")
    return request_id


def check_stream_shutdown(compose, env, session, csrf, trusted):
    proxy = subprocess.check_output([*compose, "ps", "-q", "proxy"], cwd=ROOT, env=env,
                                    text=True, timeout=10).strip()
    check("the disposable proxy is running before the shutdown test", bool(proxy))
    payload = hashlib.shake_256(b"shutdown upload fixture").digest(1024 * 1024)
    pending = allocate_file(session, csrf, len(payload))
    committing = allocate_file(session, csrf, len(payload))
    held_request, baseline = hold_shutdown_completion(compose, env, session, csrf, pending, len(payload))
    # Let the timeout used by the separate queue test elapse before opening the streams.
    time.sleep(COMPLETION_TIMEOUT_MS / 1000)
    check("the drain fixture still holds the first completion past the usual hook timeout",
          fixture_stats(compose, env, "completion")
          == {"completionAttempts": baseline + 1, "completionHeld": True})
    with ThreadPoolExecutor(max_workers=1) as executor, fixture_websocket(session) as websocket:
        with session.get(BASE + "/api/stream/events", stream=True, timeout=3) as events:
            lines = events.iter_lines()
            check("an SSE stream is active at shutdown",
                  events.status_code == 200 and next(lines, None) == b"id: 0")
            websocket.send("before SIGTERM")
            check("a WebSocket is active at shutdown", websocket.recv(timeout=2) == "before SIGTERM")
            upload = pause_shutdown_upload(compose, env, session, csrf, executor, committing, payload)
            started = time.monotonic()
            subprocess.run(["docker", "kill", "--signal=TERM", proxy], check=True, capture_output=True, timeout=5)
            deadline = started + 3
            while True:
                ready = session.get(BASE + "/health/ready", timeout=2)
                if ready.status_code == 503 or time.monotonic() >= deadline:
                    break
                time.sleep(0.025)
            check("ingress readiness becomes 503 during shutdown",
                  ready.status_code == 503 and ready.json()["error"]["code"] == "draining")
            refused = session.get(BASE + "/api/echo", timeout=2)
            check("ingress rejects new work while shutdown drains",
                  refused.status_code == 503 and refused.json()["error"]["code"] == "shutting_down")
            committed_request = release_shutdown_upload(compose, env, committing, baseline, upload)
            time.sleep(max(0, started + 2 - time.monotonic()))
            subprocess.run(["docker", "kill", "--signal=TERM", proxy], check=True, capture_output=True, timeout=5)
            ready = session.get(BASE + "/health/ready", timeout=2)
            refused = session.get(BASE + "/api/echo", timeout=2)
            check("the repeated SIGTERM leaves readiness down and new work refused",
                  ready.status_code == refused.status_code == 503
                  and ready.json()["error"]["code"] == "draining"
                  and refused.json()["error"]["code"] == "shutting_down")
            websocket.send("after repeated SIGTERM")
            check("an established WebSocket still transfers after a repeated SIGTERM",
                  websocket.recv(timeout=2) == "after repeated SIGTERM")
            check("the SSE stream reaches its normal completion during drain",
                  list(lines)[-3:] == [b"event: done", b"data: {}", b""])

        try:
            websocket.recv(timeout=SHUTDOWN_GRACE_SECONDS)
        except ConnectionClosed:
            check("the open WebSocket closes when shutdown reaches its deadline", True)
        else:
            check("the open WebSocket closes when shutdown reaches its deadline", False)

    exit_code = subprocess.check_output(["docker", "wait", proxy], text=True, timeout=5).strip()
    elapsed = time.monotonic() - started
    logs = subprocess.run(["docker", "logs", "--tail", "120", proxy], check=True,
                          capture_output=True, text=True, timeout=10)
    lifecycle = {"shutdown_started": [], "shutdown_deadline": []}
    outcomes = {}
    for line in (logs.stdout + logs.stderr).splitlines():
        if line.startswith("{"):
            record = json.loads(line)
            fields = record.get("fields", {})
            event = fields.get("event")
            if event in lifecycle:
                lifecycle[event].append(datetime.fromisoformat(record["timestamp"]))
            if event in ("completion_failed", "completion_delivered"):
                outcomes[fields["request_id"]] = (fields, datetime.fromisoformat(record["timestamp"]))
    starts = lifecycle["shutdown_started"]
    deadlines = lifecycle["shutdown_deadline"]
    check("only one drain starts and reaches its deadline after repeated SIGTERM",
          len(starts) == len(deadlines) == 1)
    drain_seconds = (deadlines[0] - starts[0]).total_seconds()
    print(f"drain deadline reached {drain_seconds:.3f}s after the first SIGTERM")
    check("repeated SIGTERM preserves the first shutdown deadline",
          SHUTDOWN_GRACE_SECONDS - 0.25 <= drain_seconds <= SHUTDOWN_GRACE_SECONDS + 1,
          f"drain lasted {drain_seconds:.3f}s")
    check("the proxy exits normally within the bounded shutdown time",
          exit_code == "0" and elapsed < SHUTDOWN_GRACE_SECONDS + 6,
          f"proxy exit code {exit_code}; stopped after {elapsed:.2f}s")
    failed, failed_at = outcomes.get(held_request, ({}, None))
    delivered, delivered_at = outcomes.get(committed_request, ({}, None))
    check("the held notification fails and the queued notification is delivered before the drain deadline",
          failed.get("event") == "completion_failed" and failed.get("status") == 503
          and delivered.get("event") == "completion_delivered"
          and starts[0] <= failed_at <= delivered_at < deadlines[0]
          and fixture_stats(compose, env, "completion")
          == {"completionAttempts": baseline + 2, "completionHeld": False})
    subprocess.run([*trusted, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                   cwd=ROOT, env=env, check=True, timeout=40)
    wait_ready()
    record = session.get(f"{BASE}/api/files/{pending}", timeout=5)
    check("the failed notification leaves a committed object pending across restart",
          record.status_code == 200 and record.json()["status"] == "pending"
          and put(session, pending, csrf, b"x" * len(payload)).status_code in (409, 412))
    check("the upload committed during shutdown is ready after restart", wait_for_file(session, committing))
    recovered = session.get(f"{BASE}/storage/files/{committing}", timeout=5)
    check("the file committed during shutdown retains the exact bytes",
          recovered.status_code == 200 and recovered.content == payload,
          f"status {recovered.status_code}; returned {len(recovered.content)} of {len(payload)} expected bytes; "
          f"expected SHA-256 {hashlib.sha256(payload).hexdigest()}; "
          f"received SHA-256 {hashlib.sha256(recovered.content).hexdigest()}")


def check_log_backpressure(trusted, env, directory, config, session):
    config_path = directory / "proxy-blocked-log.toml"
    if config.count("buffer_lines = 4096") != 1:
        raise ValueError("the demo's logging configuration changed")
    config_path.write_text(config.replace("buffer_lines = 4096", "buffer_lines = 8"))
    override = directory / "blocked-log.yaml"
    # Keep the FIFO open for reading without draining it. The proxy stays PID 1
    # and Docker can still collect its standard-error drop reports.
    override.write_text(f"""services:
  proxy:
    entrypoint:
      - /bin/sh
      - -ec
      - |
        mkfifo /tmp/bap-log
        exec 3<>/tmp/bap-log
        exec /usr/local/bin/bare-app-proxy --config /app/config.toml >/tmp/bap-log
    command: []
    volumes:
      - {json.dumps(str(config_path) + ":/app/config.toml:ro")}
""")
    stack = [*trusted, "-f", str(override)]
    subprocess.run([*stack, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                   cwd=ROOT, env=env, check=True, timeout=40)
    wait_ready()

    # Bound the client workload. These small responses fill the paused pipe
    # and the configured eight-line queue without touching storage or the IdP.
    with client() as probe:
        for index in range(1, 513):
            response = probe.get(BASE + "/health/live", timeout=2)
            if response.status_code != 200:
                break
    check("all 512 liveness requests succeed while standard output is blocked",
          response.status_code == 200, f"probe {index} returned {response.status_code}")

    deadline = time.monotonic() + 35
    dropped = 0
    while time.monotonic() < deadline:
        for line in proxy_log_output(stack, env).splitlines():
            if line.startswith("{"):
                event = json.loads(line)
                if event.get("event") == "log_buffer_dropped":
                    dropped = event["total"]
        if dropped > 0:
            break
        time.sleep(1)
    check("the running proxy reports dropped log lines through standard error", dropped > 0)
    print(f"blocked log sink reported {dropped} dropped lines")

    ready = session.get(BASE + "/health/ready", timeout=2)
    api = session.get(BASE + "/api/echo", timeout=2)
    check("readiness and an authenticated API still succeed after the log queue fills",
          ready.status_code == api.status_code == 200 and bool(api.json()["principalId"]))

    proxy = subprocess.check_output([*stack, "ps", "-q", "proxy"], cwd=ROOT, env=env,
                                    text=True, timeout=10).strip()
    check("the disposable proxy is running with its blocked log sink", bool(proxy))
    subprocess.run(["docker", "kill", "--signal=TERM", proxy], check=True, capture_output=True, timeout=5)
    exit_code = subprocess.check_output(["docker", "wait", proxy], text=True, timeout=12).strip()
    check("SIGTERM exits normally with the log sink still blocked", exit_code == "0", f"exit code {exit_code}")


def write_static_fixture(destination, size):
    expected = hashlib.sha256()
    with destination.open("wb") as out:
        for index in range(size // len(STATIC_BLOCK)):
            chunk = index.to_bytes(4, "big") + STATIC_BLOCK[4:]
            out.write(chunk)
            expected.update(chunk)
    destination.chmod(0o644)
    return expected.digest()


def check_multiple_providers(compose, env, directory, config, idp_cert):
    second_issuer = f"https://127.0.0.1:{SECOND_ISSUER_PORT}"
    second_client = "bare-app-proxy-demo-secondary"
    second_path = "/auth/callback/secondary"
    multi_config = directory / "multiple-providers.toml"
    multi_config.write_text(config.replace("[auth.session]", """[[auth.providers]]
id = "secondary"
issuer_env = "OIDC_SECOND_ISSUER"
client_id_env = "OIDC_SECOND_CLIENT_ID"
client_secret_env = "OIDC_CLIENT_SECRET"
scopes = ["openid", "profile"]
transaction_ttl_seconds = 300
timeout_ms = 5000

[auth.session]""", 1))
    override = directory / "multiple-providers.yaml"
    override.write_text(f"""services:
  idp:
    environment:
      OIDC_FIXTURE_CALLBACK_PATH: /auth/callback/demo
  proxy:
    environment:
      OIDC_SECOND_ISSUER: {json.dumps(second_issuer)}
      OIDC_SECOND_CLIENT_ID: {json.dumps(second_client)}
    volumes:
      - {json.dumps(str(multi_config) + ":/app/config.toml:ro")}
""")
    stack = [*compose, "-f", str(override)]
    subprocess.run([*stack, "up", "--no-build", "--no-deps", "--wait", "--wait-timeout", "15", "idp"],
                   cwd=ROOT, env=env, check=True, timeout=25)
    alt_id = subprocess.check_output([
        *stack, "run", "--no-deps", "--detach", "--rm",
        "-e", f"OIDC_ISSUER={second_issuer}", "-e", f"OIDC_CLIENT_ID={second_client}",
        "-e", f"OIDC_FIXTURE_CALLBACK_PATH={second_path}", "-e", "OIDC_FIXTURE_OMIT_RESPONSE_ISSUER=1",
        "idp", "uvicorn", "idp.app:app", "--host", "0.0.0.0", "--port", str(SECOND_ISSUER_PORT),
        "--no-access-log", "--ssl-certfile", "/fixture-idp/cert.pem", "--ssl-keyfile", "/fixture-idp/key.pem",
    ], cwd=ROOT, env=env, text=True, timeout=25).strip()
    try:
        deadline = time.monotonic() + 15
        with client() as probe:
            while time.monotonic() < deadline:
                try:
                    response = probe.get(second_issuer + "/.well-known/openid-configuration",
                                         verify=str(idp_cert), timeout=2)
                    if response.status_code == 200 and response.json()["issuer"] == second_issuer:
                        break
                except requests.ConnectionError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("the second local identity provider did not become ready")
        subprocess.run([*stack, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                       cwd=ROOT, env=env, check=True, timeout=40)
        wait_ready()

        with client() as browser:
            for path in ("/auth/callback", "/auth/callback/unregistered"):
                response = browser.get(BASE + path, timeout=5)
                check("only registered provider callbacks are routed with multiple IdPs",
                      response.status_code == 404 and response.json()["error"]["code"] == "not_found")
        principals = []
        for provider, issuer, path in (("demo", TLS_FIXTURE_ISSUER, "/auth/callback/demo"),
                                       ("secondary", second_issuer, second_path)):
            try:
                with client() as browser:
                    callback = begin_login(browser, "alice", issuer=issuer, issuer_ca=str(idp_cert),
                                           provider=provider, callback_path=path)
                    fields = parse_qs(urlsplit(callback).query)
                    check(f"the {provider} fixture sends the expected authorization response fields",
                          fields.get("iss") == ([issuer] if provider == "demo" else None))
                    if provider == "demo":
                        wrong_route = browser.get(BASE + second_path,
                                                  params={"state": fields["state"][0], "code": "unissued-fixture-code"},
                                                  timeout=5, allow_redirects=False)
                        check("a transaction for another provider is rejected at the callback boundary",
                              wrong_route.status_code == 401
                              and wrong_route.json()["error"]["code"] == "login_transaction_invalid")
                        counts = [browser.get(origin + "/health", verify=str(idp_cert), timeout=5)
                                  for origin in (issuer, second_issuer)]
                        check("the rejected route sends no code exchange to either fixture",
                              all(count.status_code == 200 and count.json()["codeRequests"] == 0
                                  for count in counts))
                    response = browser.get(callback, timeout=10, allow_redirects=False)
                    check(f"the {provider} callback completes a normal login",
                          response.status_code == 302 and response.headers.get("Location") == "/app/")
                    me = browser.get(BASE + "/auth/me", timeout=5)
                    check(f"the {provider} login authenticates the browser", me.status_code == 200)
                    principals.append(me.json()["principalId"])
            except requests.RequestException as error:
                raise RuntimeError(f"the {provider} fixture login failed: {type(error).__name__}") from None
        check("the same subject at the two configured issuers has distinct principals",
              len(set(principals)) == 2 and all(principals))
    finally:
        subprocess.run(["docker", "stop", "--time", "2", alt_id], capture_output=True,
                       check=True, timeout=10)


def check_resolver_recovery(compose, env, hosts, session, principal):
    proxy = subprocess.check_output([*compose, "ps", "-q", "proxy"], cwd=ROOT, env=env,
                                    text=True, timeout=10).strip()
    inspect = ["docker", "inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}}", proxy]
    initial = subprocess.check_output(inspect, text=True, timeout=10)
    endpoint = BASE + "/api/echo"

    def set_address(address):
        hosts.write_text(RESOLVER_LOOPBACKS + f"{address} {RESOLVER_HOST}\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            lookup = subprocess.run(["docker", "exec", proxy, "getent", "ahostsv4", RESOLVER_HOST],
                                    capture_output=True, text=True, timeout=5)
            fields = lookup.stdout.split()
            if lookup.returncode == 0 and fields and fields[0] == address:
                return
            time.sleep(0.1)
        raise RuntimeError("the fixture resolver did not observe its new address")

    missing = session.get(endpoint, timeout=5)
    check("an unresolved backend hostname returns 502 dns_failed",
          missing.status_code == 502 and missing.json()["error"]["code"] == "dns_failed")
    check("readiness remains available while the backend hostname is unresolved",
          session.get(BASE + "/health/ready", timeout=5).status_code == 200)

    # This mode binds the fixture backend only to 127.0.0.1.
    set_address("127.0.0.2")
    unreachable = session.get(endpoint, timeout=5)
    cached = time.monotonic()
    code = unreachable.json().get("error", {}).get("code")
    check("the next lookup adopts the first address after a lookup failure",
          unreachable.status_code == 502 and code == "upstream_failed",
          f"status {unreachable.status_code}, code {code}")

    set_address("127.0.0.1")
    print("Waiting for the configured backend's 60-second resolver cache to expire")
    time.sleep(max(0, cached + 58 - time.monotonic()))
    stale = session.get(endpoint, timeout=5)
    check("the previous address is still cached just before expiry",
          stale.status_code == 502 and stale.json()["error"]["code"] == "upstream_failed")
    while stale.status_code == 502 and time.monotonic() < cached + 65:
        time.sleep(0.25)
        stale = session.get(endpoint, timeout=5)
    check("after expiry the new address serves the same authenticated request",
          stale.status_code == 200 and stale.json()["principalId"] == principal)
    check("the proxy process stays up throughout resolver recovery",
          subprocess.check_output(inspect, text=True, timeout=10) == initial)


def demo_ingress_config(provider):
    config = (ROOT / "config" / f"demo.{provider}.toml").read_text()
    for old, new in (
        ('listen = "0.0.0.0:9443"', 'listen = "127.0.0.1:8080"'),
        ('tls_cert = "/run/bap/tls/cert.pem"\n', ""),
        ('tls_key = "/run/bap/tls/key.pem"\n', ""),
        ("http2 = true", "http2 = false"),
        ("trusted_edge = false", "trusted_edge = true\ntrust_forwarded_for = true"),
        ("max_queued = 4\nmax_wait_ms = 2000", "max_queued = 1\nmax_wait_ms = 3500"),
        ('id = "streaming"\nmax_in_flight = 8', 'id = "streaming"\nmax_in_flight = 2'),
        ("max_upload_bytes = 52428800\nmax_in_flight = 4",
         "max_upload_bytes = 52428800\nmax_in_flight = 1"),
        ("timeout_ms = 1000\nmax_in_flight = 4\ncompletion_queue = 16",
         f"timeout_ms = {COMPLETION_TIMEOUT_MS}\nmax_in_flight = 1\ncompletion_queue = 1"),
        ("max_in_flight = 32\n\n[logging]", "max_in_flight = 2\n\n[logging]"),
        ("shutdown_grace_seconds = 20", f"shutdown_grace_seconds = {SHUTDOWN_GRACE_SECONDS}"),
    ):
        if config.count(old) != 1:
            raise ValueError("the demo's listener configuration changed")
        config = config.replace(old, new)
    return config


def production_ingress_config(provider, storage_variable):
    config = (ROOT / "config" / "production.example.toml").read_text()
    config = config.replace("https://app.example.com", BASE)
    if provider == "s3":
        config = config.replace('\nprovider = "azure"\n', '\nprovider = "s3"\n')
        config = config.replace('\nregion = "ap-northeast-1"\n', '\nregion = "us-east-1"\n')
        config = config.replace("\npath_style = false\n", "\npath_style = true\n")
    # Match the table header, which the template also mentions in a comment.
    section = f"\n[storage.{provider}]\n"
    if config.count(section) != 1:
        raise ValueError(f"the production template must define one {provider} storage table")
    config = config.replace(section, f'{section}endpoint_env = "{storage_variable}"\n')
    parsed = tomllib.loads(config)
    server = parsed["server"]
    if server["development"] or not server["trusted_edge"] or parsed["storage"]["provider"] != provider:
        raise ValueError("the production fixture requires strict settings behind the trusted edge")
    return config


def check_production_acceptance(compose, env, provider, session, idp_cert, file_id, csrf, payload):
    subprocess.run([*compose, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                   cwd=ROOT, env=env, check=True, timeout=40)
    wait_ready()
    check_trusted_storage(session, file_id, csrf, payload)
    check("the running production proxy records a successful listener startup",
          any(fields.get("event") == "proxy_start" for fields in proxy_log_fields(compose, env)))
    check_storage_response_loss(compose, env, provider, session, csrf)

    with client() as peer:
        try:
            login("bob", session=peer, issuer=TLS_FIXTURE_ISSUER, issuer_ca=str(idp_cert), provider="primary")
        except requests.RequestException as error:
            raise RuntimeError(f"production fixture login failed: {type(error).__name__}") from None
        cookies = [browser.cookies.get("__Host-session") for browser in (session, peer)]
        check("both production fixture sessions have a cookie", all(cookies))
        result = subprocess.run(
            [sys.executable, "scripts/provider-acceptance.py", "--origin", BASE, "--ca-bundle", smoke_options.ca,
             "--http2", "--streams", "--interrupted-upload", "--conditional-write", "--concurrent-http2",
             "--zero-byte-upload", "--session-lifecycle", "refresh"],
            cwd=ROOT, env=env, input="\n".join(cookies) + "\n", text=True, capture_output=True, timeout=240,
        )
        check("the production acceptance output omits both cookies",
              all(cookie not in result.stdout and cookie not in result.stderr for cookie in cookies))
        print(result.stdout, end="", flush=True)
        if result.returncode != 0:
            report_fixture_database_failure(compose, env, result.stderr)
        check("the authenticated production configuration acceptance passes", result.returncode == 0,
              result.stderr.strip())

    result = subprocess.check_output(
        [*compose, "exec", "-T", "backend", "python", "-"],
        cwd=ROOT, env=env, text=True, timeout=10, input="""import json
import sqlite3
with sqlite3.connect("file:/data/application.sqlite?mode=ro", uri=True) as database:
    rows = database.execute(
        "SELECT f.status, f.size, COUNT(e.id) FROM files f LEFT JOIN events e ON e.file_id = f.id "
        "WHERE f.filename LIKE ? GROUP BY f.id ORDER BY f.size", ("bap-acceptance-%",)
    ).fetchall()
print(json.dumps(rows))
""",
    )
    check("the production fixture records exactly one completion per acceptance file",
          json.loads(result) == [["ready", 0, 1], ["ready", 1048576, 1]] + [["ready", LARGE_FILE_SIZE, 1]] * 3)


def start_proxy_and_wait_for_exit(compose, env, *, timeout=20):
    subprocess.run([*compose, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                   cwd=ROOT, env=env, timeout=40, check=True)
    proxy = subprocess.check_output([*compose, "ps", "--all", "-q", "proxy"],
                                    cwd=ROOT, env=env, text=True, timeout=10).strip()
    try:
        exit_code = subprocess.check_output(["docker", "wait", proxy], text=True, timeout=timeout).strip()
    except subprocess.TimeoutExpired:
        raise AssertionError("the proxy stayed alive after a startup failure") from None
    logs = subprocess.run(["docker", "logs", "--tail", "20", proxy], check=True,
                          capture_output=True, text=True, timeout=10)
    return exit_code, logs.stdout + logs.stderr


def check_occupied_listener(compose, env, directory, config):
    listen = tomllib.loads(config)["server"]["listen"]
    conflicted = config.replace(f"listen = {json.dumps(listen)}", 'listen = "127.0.0.1:9000"', 1)
    if conflicted == config:
        raise ValueError("could not configure a port already used by the local test identity provider")
    config_path = directory / "occupied-port.toml"
    config_path.write_text(conflicted)
    override = directory / "occupied-port.yaml"
    override.write_text(json.dumps({"services": {
        "proxy": {"volumes": [f"{config_path}:/app/config.toml:ro"]},
    }}))
    code, output = start_proxy_and_wait_for_exit([*compose, "-f", str(override)], env, timeout=8)
    events = {fields.get("event") for fields in log_fields(output)}
    check("the proxy exits with a listener error when its port is occupied",
          code == "1" and "proxy listener startup failed" in output
          and "listener_startup_failed" in events and "proxy_start" not in events,
          f"proxy exit code {code}; expected a listener startup error and no startup success event")


def run(provider, project, image, *, wait_for_jwks_expiry=False, check_dns_rotation=False, check_ca_rotation=False,
        check_multiple_idps=False, production_profile=False):
    env = fixture_environment(provider)
    compose = ["docker", "compose", "--project-name", project, "--env-file", ".local/demo.env",
               "-f", "compose.yaml", "--profile", provider]
    active = subprocess.check_output([*compose, "ps", "--all", "-q"], cwd=ROOT, env=env,
                                     text=True, timeout=10)
    label = f"label=com.docker.compose.project={project}"
    resources = [subprocess.check_output(["docker", kind, "ls", "--filter", label, "-q"],
                                         text=True, timeout=10) for kind in ("volume", "network")]
    if any(output.strip() for output in (active, *resources)):
        raise ValueError("ingress checks require a fresh disposable Compose project")
    with TemporaryDirectory(prefix="ingress-", dir=ROOT / ".local") as temporary:
        directory = Path(temporary)
        idp_cert, idp_key = fixture_certificate(directory, "idp")
        storage_cert, storage_key = fixture_certificate(directory, "storage", subject_alt_name="DNS:localhost,IP:::1")
        static_mounts = ""
        if not production_profile:
            small_static = directory / "fixture-small.bin"
            large_static = directory / "fixture-large.bin"
            small_digest = write_static_fixture(small_static, STATIC_SMALL_SIZE)
            large_digest = write_static_fixture(large_static, LARGE_FILE_SIZE)
            asset_types = directory / "fixture-types"
            (asset_types / "nested").mkdir(parents=True)
            (asset_types / "nested/content.txt").write_bytes(STATIC_NESTED_TEXT)
            (asset_types / "file-link.txt").symlink_to("nested/content.txt")
            (asset_types / "directory-link").symlink_to("nested", target_is_directory=True)
            static_mounts = (
                f'\n      - {json.dumps(str(small_static) + ":/app/public/fixture-small.bin:ro")}'
                f'\n      - {json.dumps(str(large_static) + ":/app/public/fixture-large.bin:ro")}'
                f'\n      - {json.dumps(str(asset_types) + ":/app/public/fixture-types:ro")}'
            )
        storage_variable, storage_url = (
            ("AZURE_STORAGE_ENDPOINT", "https://localhost:9003/devstoreaccount1")
            if provider == "azure" else ("S3_ENDPOINT", "https://localhost:9003")
        )
        config = (production_ingress_config(provider, storage_variable) if production_profile
                  else demo_ingress_config(provider))
        config_path = directory / "proxy.toml"
        config_path.write_text(config)
        override = directory / "compose.yaml"
        override.write_text(f"""services:
  idp:
    environment:
      OIDC_ISSUER: {json.dumps(TLS_FIXTURE_ISSUER)}
      OIDC_FIXTURE_TOKEN_FAULTS: "1"
    command: ["uvicorn", "idp.app:app", "--host", "0.0.0.0", "--port", "9000", "--no-access-log", "--ssl-certfile", "/fixture-idp/cert.pem", "--ssl-keyfile", "/fixture-idp/key.pem"]
    volumes:
      - {json.dumps(str(idp_cert) + ":/fixture-idp/cert.pem:ro")}
      - {json.dumps(str(idp_key) + ":/fixture-idp/key.pem:ro")}
    healthcheck:
      test: ["CMD", "python", "-c", "import ssl, urllib.request; urllib.request.urlopen('{TLS_FIXTURE_ISSUER}/health', context=ssl.create_default_context(cafile='/fixture-idp/cert.pem'), timeout=2)"]
  proxy:
    image: {json.dumps(image)}
    environment:
      OIDC_ISSUER: {json.dumps(TLS_FIXTURE_ISSUER)}
      {storage_variable}: {json.dumps(storage_url)}
      STORAGE_COMPLETE_HOOK_URL: "https://localhost:9003/internal/storage/completed"
    volumes:
      - {json.dumps(str(config_path) + ":/app/config.toml:ro")}{static_mounts}
    healthcheck:
      disable: true
  ingress:
    image: node:22.16.0-bookworm-slim
    command: ["node", "/fixture-ingress.mjs"]
    environment:
      STORAGE_PROVIDER: {provider}
      NODE_EXTRA_CA_CERTS: /fixture-storage/cert.pem
    network_mode: "service:network"
    depends_on:
      proxy: {{condition: service_started}}
    volumes:
      - "./examples/ingress.mjs:/fixture-ingress.mjs:ro"
      - "./.local/tls:/run/bap/tls:ro"
      - {json.dumps(str(storage_cert) + ":/fixture-storage/cert.pem:ro")}
      - {json.dumps(str(storage_key) + ":/fixture-storage/key.pem:ro")}
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
""")
        published_ports = {"9443/tcp", "9000/tcp"}
        if check_multiple_idps:
            with override.open("a") as out:
                out.write(f'  network:\n    ports: ["127.0.0.1:{SECOND_ISSUER_PORT}:{SECOND_ISSUER_PORT}"]\n')
            published_ports.add(f"{SECOND_ISSUER_PORT}/tcp")
        compose += ["-f", str(override)]
        hosts = (directory / "upstream-hosts").resolve()
        if check_dns_rotation:
            hosts.write_text(RESOLVER_LOOPBACKS)
            nsswitch = directory / "upstream-nsswitch.conf"
            nsswitch.write_text("hosts: files\n")
            resolver = directory / "upstream-resolver.yaml"
            resolver.write_text(f"""services:
  backend:
    command: ["uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", "8000", "--no-access-log"]
  proxy:
    environment:
      APPLICATION_UPSTREAM: {json.dumps(f'http://{RESOLVER_HOST}:8000')}
    volumes:
      - {json.dumps(str(hosts) + ":/etc/hosts:ro")}
      - {json.dumps(str(nsswitch) + ":/etc/nsswitch.conf:ro")}
""")
            compose += ["-f", str(resolver)]
        startup = compose
        auth_ca = idp_cert
        untrusted_dependency = "IdP"
        if production_profile:
            redis_cert, redis_service = redis_tls_service(directory)
            redis_override = directory / "redis-tls.yaml"
            redis_override.write_text(json.dumps({"services": {
                "redis": redis_service,
                "proxy": {"environment": {"REDIS_URL": REDIS_TLS_URL, "APPLICATION_UPSTREAM": "http://127.0.0.1:8000"}},
            }}))
            compose += ["-f", str(redis_override)]
            auth_ca = directory / "auth-ca.pem"
            auth_ca.write_bytes(idp_cert.read_bytes() + redis_cert.read_bytes())
            idp_only = proxy_ca_override(directory / "idp-only.yaml", idp_cert)
            startup = [*compose, "-f", str(idp_only)]
            untrusted_dependency = "Redis"
        ca_bundle = directory / "outbound-ca.pem"
        ca_bundle.write_bytes(auth_ca.read_bytes() + storage_cert.read_bytes())
        trust = proxy_ca_override(directory / "auth-trust.yaml", auth_ca)
        storage_trust = proxy_ca_override(directory / "storage-trust.yaml", ca_bundle)
        wrong_host = directory / "storage-wrong-host.yaml"
        ipv6_host = directory / "storage-ipv6-host.yaml"
        for path, host in ((wrong_host, "127.0.0.1"), (ipv6_host, "[::1]")):
            path.write_text(f"""services:
  proxy:
    environment:
      {storage_variable}: {json.dumps(storage_url.replace("localhost", host))}
""")
        try:
            subprocess.run([*compose, "up", "--no-build", "-d", "--wait", "--wait-timeout", "60", "idp", "redis"],
                           cwd=ROOT, env=env, timeout=90, check=True)
            with client() as session:
                discovery = session.get(TLS_FIXTURE_ISSUER + "/.well-known/openid-configuration",
                                        verify=str(idp_cert), timeout=5)
                check("the HTTPS IdP publishes the configured discovery metadata",
                      discovery.status_code == 200 and discovery.json()["issuer"] == TLS_FIXTURE_ISSUER)
            if production_profile:
                subprocess.run([*startup, "run", "--rm", "--no-deps", "proxy", "--config", "/app/config.toml",
                                "--check-config"], cwd=ROOT, env=env, timeout=25, check=True)
                ping = subprocess.run([*compose, "exec", "-T", "redis", "redis-cli", *REDIS_TLS_OPTIONS, "PING"],
                                      cwd=ROOT, env=env, capture_output=True, timeout=10)
                check("the TLS Redis fixture requires password authentication", b"NOAUTH" in ping.stdout + ping.stderr)
            exit_code, output = start_proxy_and_wait_for_exit(startup, env)
            # Startup hides dependency error details. The trusted run below changes only the proxy's trust store.
            check(f"the proxy rejects the untrusted {untrusted_dependency} certificate at startup",
                  exit_code == "1"
                  and "startup dependency initialization failed" in output,
                  f"proxy exit code {exit_code}; expected the dependency startup error")

            trusted_startup = [*compose, "-f", str(trust)]
            if production_profile:
                check_occupied_listener(trusted_startup, env, directory, config)
            subprocess.run([*trusted_startup, "up", "--no-build", "-d", "--wait",
                            "--wait-timeout", "100"], cwd=ROOT, env=env, timeout=150, check=True)
            wait_ready()
            namespace = subprocess.check_output([*compose, "ps", "-q", "network"],
                                                cwd=ROOT, env=env, text=True, timeout=10).strip()
            ports = subprocess.check_output(["docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}",
                                             namespace], text=True, timeout=10)
            published = json.loads(ports)
            check("only the TLS ingress and local test IdP ports are published",
                  {port for port, bindings in published.items() if bindings} == published_ports
                  and all(binding["HostIp"] == "127.0.0.1" for bindings in published.values()
                          for binding in bindings or ()))
            try:
                session, me = login("alice", issuer=TLS_FIXTURE_ISSUER, issuer_ca=str(idp_cert),
                                    provider="primary" if production_profile else "demo")
            except requests.RequestException as error:
                # A login failure URL can contain a one-time authorization code.
                raise RuntimeError(f"ingress test login failed: {type(error).__name__}") from None
            with session:
                if check_dns_rotation:
                    check_resolver_recovery(compose, env, hosts, session, me["principalId"])
                csrf = me["csrfToken"]
                payload = b"ordinary upload over trusted storage TLS\n"
                file_id = allocate_file(session, csrf, len(payload))
                check_storage_tls_rejection(session, file_id, csrf, payload, "an untrusted certificate")
                trusted = [*compose, "-f", str(storage_trust)]
                if production_profile:
                    check_production_acceptance(trusted, env, provider, session, idp_cert, file_id, csrf, payload)
                    return
                for host_override in (wrong_host, ipv6_host, None):
                    stack = [*trusted, "-f", str(host_override)] if host_override else trusted
                    subprocess.run([*stack, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                                   cwd=ROOT, env=env, check=True, timeout=40)
                    wait_ready()
                    if host_override == wrong_host:
                        check_storage_tls_rejection(session, file_id, csrf, payload, "a different certificate host")
                    elif host_override == ipv6_host:
                        ipv6_file = allocate_file(session, csrf, len(payload))
                        print("Storage HTTPS checks using the IPv6 literal and matching IP certificate")
                        check_trusted_storage(session, ipv6_file, csrf, payload)
                check_trusted_storage(session, file_id, csrf, payload)
                if check_ca_rotation:
                    check_storage_ca_rotation(compose, env, directory, storage_trust, idp_cert, storage_cert,
                                              session, me, file_id, payload)
                cache_ready = time.monotonic()
                check_static_delivery(compose, env, small_digest, large_digest)
                if provider == "azure":
                    check_azure_suffix_metadata(compose, env, session, file_id, payload)
                startup = proxy_log_fields(compose, env)
                check("startup records only the configured session signing key ID and verification count",
                      [fields for fields in startup if fields.get("event") == "session_keys_loaded"]
                      == [{"event": "session_keys_loaded", "signing_key_id": "v1", "verification_key_count": 1}])
                check("OIDC startup records the first key load for the configured provider",
                      [fields for fields in startup if fields.get("event") == "oidc_keys_loaded"]
                      == [{"event": "oidc_keys_loaded", "provider": "demo", "refreshed": False}])
                try:
                    check_identity_faults(str(idp_cert), compose, env)
                    check_signing_key_rotation(str(idp_cert), session, me["principalId"], cache_ready, compose, env,
                                               wait_for_expiry=wait_for_jwks_expiry)
                except requests.RequestException as error:
                    raise RuntimeError(f"ingress identity fault test failed: {type(error).__name__}") from None
                subprocess.run([sys.executable, "scripts/http2-smoke.py", "--via-ingress", "--oidc-ca", str(idp_cert),
                                "--paced-upload"], cwd=ROOT, env=env, check=True, timeout=150)
                check_backend_outage(compose, env, session, me)
                check_storage_response_loss(compose, env, provider, session, me["csrfToken"])
                check_completion_queue(compose, env, session, me["csrfToken"])
                large_file = check_stalled_download(compose, env, session, me["csrfToken"])
                check_slow_reader(compose, env, session, large_file)
                check_slow_storage_receiver(compose, env, session, me["csrfToken"], large_file)
                check_storage_throttling(compose, env, session, me["csrfToken"], file_id, payload)
                # Give the normal login and key rotation checks their own admission budget.
                try:
                    check_oidc_cancellation_and_redirect(str(idp_cert), compose, env)
                except requests.RequestException as error:
                    raise RuntimeError(f"ingress OIDC cancellation test failed: {type(error).__name__}") from None
                shutdown_config = directory / "shutdown-proxy.toml"
                shutdown_config.write_text(config.replace(
                    f"timeout_ms = {COMPLETION_TIMEOUT_MS}\nmax_in_flight = 1\ncompletion_queue = 1",
                    f"timeout_ms = {SHUTDOWN_HOOK_TIMEOUT_MS}\nmax_in_flight = 1\ncompletion_queue = 1", 1))
                shutdown_override = directory / "shutdown.yaml"
                shutdown_override.write_text(f"""services:
  proxy:
    volumes:
      - {json.dumps(str(shutdown_config) + ":/app/config.toml:ro")}
""")
                shutdown_stack = [*trusted, "-f", str(shutdown_override)]
                subprocess.run([*shutdown_stack, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                               cwd=ROOT, env=env, check=True, timeout=40)
                wait_ready()
                check_completion_only_shutdown(shutdown_stack, env, session, me["csrfToken"])
                check_stream_shutdown(shutdown_stack, env, session, me["csrfToken"], trusted)
                check_log_backpressure(trusted, env, directory, config, session)
                if check_multiple_idps:
                    check_multiple_providers(trusted, env, directory, config, idp_cert)
        finally:
            subprocess.run([*compose, "down", "--volumes", "--remove-orphans"],
                           cwd=ROOT, env=env, check=True, timeout=90)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("azure", "s3"))
    parser.add_argument("--project-name", required=True)
    parser.add_argument("--proxy-image", required=True)
    parser.add_argument("--wait-jwks-expiry", action="store_true",
                        help="keep the rotated key and wait for the running proxy's five-minute JWKS cache")
    parser.add_argument("--check-dns-rotation", action="store_true",
                        help="exercise the local system resolver and wait for the backend's 60-second cache")
    parser.add_argument("--check-ca-rotation", action="store_true",
                        help="check storage certificate expiry, CA overlap, removal, and rollback")
    parser.add_argument("--check-multiple-idps", action="store_true",
                        help="verify distinct callback URLs with two local identity providers")
    parser.add_argument("--production-profile", action="store_true",
                        help="check the production template through local TLS ingress and dependencies")
    args = parser.parse_args()
    if args.production_profile and any((args.wait_jwks_expiry, args.check_dns_rotation,
                                        args.check_ca_rotation, args.check_multiple_idps)):
        parser.error("--production-profile runs a separate fixture from the demo fault checks")
    run(args.provider, args.project_name, args.proxy_image,
        wait_for_jwks_expiry=args.wait_jwks_expiry, check_dns_rotation=args.check_dns_rotation,
        check_ca_rotation=args.check_ca_rotation, check_multiple_idps=args.check_multiple_idps,
        production_profile=args.production_profile)
