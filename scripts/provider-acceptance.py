#!/usr/bin/env python3
"""Check the authenticated storage contract on a dedicated test deployment."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from getpass import GetPassWarning, getpass
import hashlib
from http.client import HTTPException, HTTPSConnection
from http.cookies import CookieError, SimpleCookie
import json
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Barrier, BrokenBarrierError, Timer
import time
from typing import NamedTuple
import warnings
from urllib.parse import urlsplit
from urllib.request import parse_http_list

SESSION_COOKIE = "__Host-session"
SESSION_FIELDS = {"authenticated", "principalId", "displayName", "csrfToken", "sessionExpiresAt", "refreshAvailable"}
REQUEST_ID_PATTERN = r"r_[A-Za-z0-9_-]{1,128}"
JSON_LIMIT = 16 * 1024
CHUNK_SIZE = 64 * 1024
PAYLOAD = bytes(range(256)) * 4096
BULK_SIZE = 50 * 1024 * 1024
BULK_TIMEOUT = 90
CONCURRENT_RATE_LIMIT = "4M"


class AcceptanceFailure(Exception):
    pass


def https_origin(value):
    invalid = argparse.ArgumentTypeError("use an HTTPS origin with no credentials, path, query, or fragment")
    if not value.isascii() or re.search(r"[\x00-\x20\x7f\\?#]", value):
        raise invalid
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.path not in ("", "/") or url.port == 0
                or not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?", url.netloc)):
            raise invalid
    except ValueError:
        raise invalid from None
    return f"https://{url.netloc}"


def read_session_cookies():
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            tokens = [getpass(f"{account} test account {SESSION_COOKIE} value: ") for account in ("Owner", "Peer")]
    else:
        tokens = [sys.stdin.readline(4098).rstrip("\r\n") for _ in range(2)]
    if not all(is_session_cookie(value) for value in tokens) or tokens[0] == tokens[1]:
        raise AcceptanceFailure("provide two distinct test session cookie values")
    return tokens


def is_session_cookie(value):
    return len(value) <= 4096 and re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", value) is not None


class TestClient:
    def __init__(self, origin, tls, cookie=None):
        self.origin = origin
        self.endpoint = urlsplit(origin)
        self.tls = tls
        self.headers = {"Accept-Encoding": "identity"}
        if cookie is not None:
            self.headers["Cookie"] = f"{SESSION_COOKIE}={cookie}"

    @contextmanager
    def connection(self, timeout):
        deadline = time.monotonic() + timeout
        deadline_error = "HTTP/1.1 request deadline exceeded"
        with closing(HTTPSConnection(self.endpoint.hostname, self.endpoint.port, context=self.tls,
                                     timeout=timeout)) as connection:
            try:
                connection.connect()
                stream = connection.sock
                # Interrupt blocked I/O without closing the TLS stream from another thread.
                with socket.fromfd(stream.fileno(), stream.family, stream.type, stream.proto) as guard:
                    def interrupt():
                        with suppress(OSError):
                            guard.shutdown(socket.SHUT_RDWR)

                    remaining = deadline - time.monotonic()
                    require(remaining > 0, deadline_error)
                    timer = Timer(remaining, interrupt)
                    timer.start()
                    try:
                        yield connection
                    finally:
                        timer.cancel()
                        timer.join()
            except (AcceptanceFailure, OSError, HTTPException):
                if time.monotonic() >= deadline:
                    raise AcceptanceFailure(deadline_error) from None
                raise
            require(time.monotonic() < deadline, deadline_error)

    @contextmanager
    def request(self, method, path, *, data=None, headers=None, timeout=10):
        with self.connection(timeout) as connection:
            connection.request(method, path, body=data, headers={**self.headers, **(headers or {})})
            with connection.getresponse() as response:
                yield response


def require(condition, message):
    if not condition:
        raise AcceptanceFailure(message)


def request_id_details(value):
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="replace")
    return f" (request ID {value})" if re.fullmatch(REQUEST_ID_PATTERN, value) else ""


def status(response, expected, step, *, no_store=False):
    if response.status != expected:
        details = request_id_details(response.getheader("X-Request-Id", ""))
        raise AcceptanceFailure(f"{step} returned HTTP {response.status}; expected {expected}{details}")
    if no_store:
        directives = parse_http_list(response.getheader("Cache-Control", ""))
        require(any(directive.lower() == "no-store" for directive in directives),
                f"{step} did not include Cache-Control: no-store")


def require_http2_curl():
    result = subprocess.run(["curl", "--disable", "--version"], capture_output=True, timeout=5)
    version = re.match(rb"curl (\d+)\.(\d+)\.(\d+)\b", result.stdout)
    features = next((line.split()[1:] for line in result.stdout.splitlines() if line.startswith(b"Features:")), ())
    require(result.returncode == 0 and version is not None and tuple(map(int, version.groups())) >= (8, 4, 0)
            and b"HTTP2" in features, "--http2 requires curl 8.4.0 or later with HTTP2 support")


def http2_transfer(client, path, expected, byte_limit, ca_bundle, *,
                   headers=None, source=None, output=None, timeout=15, stream_content_type=None, rate_limit=None):
    command = ["curl", "--disable", "--silent", "--show-error", "--http2", "--tlsv1.2",
               "--proto", "=https", "--noproxy", "*", "--globoff", "--connect-timeout", "5", "--max-time", str(timeout),
               "--max-filesize", str(byte_limit + 1), "--config", "-",
               "--write-out", ("%{stderr}%{http_version}\n%{response_code}\n%{size_upload}\n"
                               "%header{content-range}\n%header{location}\n%header{x-request-id}\n%{content_type}\n")]
    if ca_bundle is not None:
        command.extend(["--cacert", str(ca_bundle)])
    if source is not None:
        command.extend(["--upload-file", str(source)])
    if rate_limit is not None:
        command.extend(["--limit-rate", rate_limit])
    if stream_content_type is not None:
        command.append("--no-buffer")
    command.extend(["--url", client.origin + path])
    request_headers = {**client.headers, **(headers or {})}
    private_config = "".join(f"header = {json.dumps(f'{name}: {value}')}\n" for name, value in request_headers.items())
    result = subprocess.run(command, input=private_config.encode(), stdout=output if output is not None else subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout + 5)
    fields = result.stderr.splitlines()[-7:]
    if result.returncode != 0:
        detail = ""
        if len(fields) == 7 and re.fullmatch(rb"[1-5][0-9]{2}", fields[1]):
            detail = f" (HTTP {fields[1].decode()}){request_id_details(fields[5])}"
        raise AcceptanceFailure(f"HTTP/2 request failed with curl exit {result.returncode}{detail}")
    require(len(fields) == 7 and re.fullmatch(rb"[1-5][0-9]{2}", fields[1]) and fields[2].isdigit(),
            "curl did not report the expected HTTP/2 metadata")
    version, code, uploaded, content_range, location, reference, content_type = fields
    require(version == b"2", "the HTTPS endpoint did not negotiate HTTP/2")
    if int(code) != expected:
        raise AcceptanceFailure(f"HTTP/2 request returned HTTP {int(code)}; expected {expected}"
                                f"{request_id_details(reference)}")
    if stream_content_type is not None:
        require(content_type.split(b";", 1)[0].strip().lower() == stream_content_type,
                "HTTP/2 stream returned an unexpected Content-Type")
    received = output.seek(0, 2) if output is not None else len(result.stdout)
    require(received <= byte_limit, "the HTTP/2 response exceeded its expected byte limit")
    return result.stdout, content_range, int(uploaded), location, reference


def http2_get(client, path, expected, byte_limit, ca_bundle, *, range_header=None):
    headers = {"Range": range_header} if range_header is not None else None
    body, content_range, _, _, _ = http2_transfer(client, path, expected, byte_limit, ca_bundle, headers=headers)
    return body, content_range


def limited_chunks(response, limit):
    count = 0
    while chunk := response.read(min(CHUNK_SIZE, limit - count + 1)):
        count += len(chunk)
        require(count <= limit, "the response exceeded its expected byte limit")
        yield chunk


def json_object(response, step):
    try:
        data = json.loads(b"".join(limited_chunks(response, JSON_LIMIT)))
    except (ValueError, RecursionError):
        raise AcceptanceFailure(f"{step} did not return valid JSON") from None
    require(isinstance(data, dict), f"{step} did not return a JSON object")
    return data


def expect_error(response, code, step):
    reference = request_id(response, step)
    require(json_object(response, step) == {"error": {"code": code, "requestId": reference}},
            f"{step} returned an unexpected error")


def csrf_token(account):
    token = account.get("csrfToken")
    require(isinstance(token, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", token)),
            "the owner session did not supply a valid CSRF token")
    return token


def session_cookie(response, *, expired=False):
    values = [value for name, value in response.getheaders()
              if name.lower() == "set-cookie" and value.startswith(f"{SESSION_COOKIE}=")]
    require(len(values) == 1, "expected exactly one session Set-Cookie header")
    cookies = SimpleCookie()
    try:
        cookies.load(values[0])
    except CookieError:
        raise AcceptanceFailure("malformed session Set-Cookie header") from None
    cookie = cookies.get(SESSION_COOKIE)
    require(cookie is not None and cookie["path"] == "/" and not cookie["domain"]
            and cookie["secure"] and cookie["httponly"] and cookie["samesite"].lower() == "lax",
            "session Set-Cookie attributes did not match")
    if expired:
        require(not cookie.value and cookie["max-age"] == "0", "logout did not expire the session cookie")
    else:
        require(is_session_cookie(cookie.value) and bool(re.fullmatch(r"[1-9][0-9]*", cookie["max-age"])),
                "refresh did not return an active session cookie")
    return cookie.value


def request_id(response, step, *, required=True):
    value = response.getheader("X-Request-Id", "")
    if re.fullmatch(REQUEST_ID_PATTERN, value):
        return value
    require(not required, f"{step} request ID did not match")
    return None


def identity(client, account):
    with client.request("GET", "/auth/me") as response:
        status(response, 200, f"{account} session", no_store=True)
        body = json_object(response, f"{account} session")
    require(body.keys() <= SESSION_FIELDS, f"{account} session returned unexpected fields")
    require(body.get("authenticated") is True, f"{account} session did not authenticate")
    require(isinstance(body.get("principalId"), str) and bool(body["principalId"]),
            f"{account} session did not identify a principal")
    return body


def wait_for_completion(owner, file_id, size):
    deadline = time.monotonic() + 20
    while (remaining := deadline - time.monotonic()) > 0:
        with owner.request("GET", f"/api/files/{file_id}", timeout=min(10, remaining)) as response:
            status(response, 200, "file record")
            record = json_object(response, "file record")
        if record.get("status") == "ready":
            require(time.monotonic() <= deadline, "completion arrived after the 20-second test deadline")
            stored_size = record.get("size")
            require(type(stored_size) is int and stored_size == size, "the completion size did not match the upload")
            return
        require(record.get("status") == "pending", "the file record left pending without completing")
        time.sleep(max(0, min(0.5, deadline - time.monotonic())))
    raise AcceptanceFailure("the application did not receive completion within 20 seconds")


def read_continue(reader):
    remaining = JSON_LIMIT
    line = reader.readline(remaining + 1)
    require(len(line) <= remaining, "the interim response exceeded its expected byte limit")
    status_line = re.fullmatch(rb"HTTP/1\.1 ([0-9]{3})(?: [^\r\n]*)?\r\n", line)
    require(status_line is not None,
            "the upload endpoint did not return HTTP/1.1 100 Continue")
    code = int(status_line[1])
    require(code == 100, f"the upload endpoint did not return HTTP/1.1 100 Continue; received HTTP {code}")
    remaining -= len(line)
    while remaining > 0:
        line = reader.readline(remaining + 1)
        require(len(line) <= remaining, "the interim response exceeded its expected byte limit")
        if line == b"\r\n":
            return
        require(line.endswith(b"\r\n"), "the interim response header was incomplete")
        remaining -= len(line)
    raise AcceptanceFailure("the interim response exceeded its expected byte limit")


@contextmanager
def prepare_upload(owner, path, mutation, size):
    with owner.connection(10) as connection:
        connection.request("PUT", path, headers={**owner.headers, **mutation, "Expect": "100-continue",
                                                  "Content-Length": str(size)})
        # Read precisely the interim header, leaving the final reply to http.client.
        with connection.sock.makefile("rb", buffering=0) as reader:
            read_continue(reader)
        yield connection


def check_interrupted_upload(owner, file_id, path, upload_headers):
    def require_pending():
        with owner.request("GET", f"/api/files/{file_id}") as response:
            status(response, 200, "interrupted upload file record")
            record = json_object(response, "interrupted upload file record")
        require(record.get("status") == "pending", "the incomplete upload left the pending state")

    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"Starting interrupted PUT for {file_id} at {started}", flush=True)
    with prepare_upload(owner, path, upload_headers, len(PAYLOAD)) as connection:
        # Use a prefix distinct from the eventual PUT to detect retained bytes.
        connection.send(b"x" * CHUNK_SIZE)
        require_pending()
    require_pending()
    with owner.request("GET", path) as response:
        status(response, 403, "download of interrupted upload")
    print(f"PASS sent {CHUNK_SIZE} of {len(PAYLOAD)} bytes before disconnect; file still pending", flush=True)


def accepted_upload(response, path):
    status(response, 201, "upload")
    require(response.getheader("Location") == path and not response.read(1),
            "upload did not return an empty response with its logical location")
    return request_id(response, "upload")


def winning_upload(results):
    for code, reference, _ in results:
        detail = f"request ID {reference}" if reference is not None else "no valid request ID"
        print(f"Conditional PUT returned HTTP {code} ({detail})", flush=True)
    codes = sorted(code for code, _, _ in results)
    require(codes in ([201, 409], [201, 412]), f"the two uploads returned {codes}; expected 201 and 409 or 412")
    return next((payload, reference) for code, reference, payload in results if code == 201)


def conditional_upload(owner, path, mutation):
    size = len(PAYLOAD)
    start = Barrier(2, timeout=10)

    def upload(connection, payload):
        start.wait()
        connection.send(payload)
        with connection.getresponse() as response:
            if response.status == 201:
                reference = accepted_upload(response, path)
            elif response.status in (409, 412):
                require(not response.read(1), "the competing upload conflict had a response body")
                reference = request_id(response, "competing upload")
            else:
                reference = request_id(response, "competing upload", required=False)
            return response.status, reference, payload

    with prepare_upload(owner, path, mutation, size) as first, prepare_upload(owner, path, mutation, size) as second:
        with ThreadPoolExecutor(max_workers=2) as workers:
            competing = (workers.submit(upload, first, PAYLOAD), workers.submit(upload, second, b"x" * size))
            return winning_upload([attempt.result() for attempt in competing])


def register_file(owner, mutation, size):
    filename = f"bap-acceptance-{secrets.token_hex(8)}.bin"
    registration_body = json.dumps({"filename": filename, "sizeBytes": size}).encode()
    print(f"Registering synthetic file {filename} ({size} bytes)", flush=True)
    with owner.request("POST", "/api/files/init", headers={**mutation, "Content-Type": "application/json"},
                       data=registration_body) as response:
        status(response, 201, "file registration")
        registration = json_object(response, "file registration")
    file_id = registration.get("fileId")
    require(isinstance(file_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id),
            "file registration returned an invalid file ID")
    path = f"/storage/files/{file_id}"
    print(f"Registered synthetic file {file_id}", flush=True)
    require(registration.get("uploadUrl") == path, "file registration returned an unexpected upload URL")
    return file_id, path


def check_storage(owner, peer, csrf, *, payload=PAYLOAD, conditional=False, interrupted=False):
    size = len(payload)
    mutation = {"Origin": owner.origin, "X-CSRF-Token": csrf}
    file_id, path = register_file(owner, mutation, size)
    with owner.request("HEAD", path) as response:
        status(response, 403, "pending file")
    with owner.request("PUT", path, headers={"Origin": owner.origin}, data=b"") as response:
        status(response, 403, "write without CSRF")
        expect_error(response, "csrf_missing", "write without CSRF")
    upload_headers = {**mutation, "Content-Type": "application/octet-stream"}
    if interrupted:
        check_interrupted_upload(owner, file_id, path, upload_headers)
    if conditional:
        payload, upload_request_id = conditional_upload(owner, path, upload_headers)
    else:
        with owner.request("PUT", path, headers=upload_headers, data=payload) as response:
            upload_request_id = accepted_upload(response, path)
    print(f"Upload request ID {upload_request_id}", flush=True)
    wait_for_completion(owner, file_id, size)
    print("PASS upload and completion")

    with peer.request("HEAD", path) as response:
        status(response, 404, "peer file access")
    with owner.request("HEAD", path) as response:
        status(response, 200, "owner file metadata")
        require(response.getheader("Content-Length") == str(size), "HEAD content length did not match")
    with owner.request("GET", path, headers={"Range": "bytes=-17"}) as response:
        if size == 0:
            status(response, 416, "suffix range of zero-byte file")
            require(not response.read(1), "zero-byte suffix range response had a body")
        else:
            status(response, 206, "suffix range")
            require(response.getheader("Content-Range") == f"bytes {size - 17}-{size - 1}/{size}"
                    and b"".join(limited_chunks(response, 17)) == payload[-17:], "suffix range did not match")
    with owner.request("GET", path, headers={"Range": f"bytes={size}-"}) as response:
        status(response, 416, "out-of-range request")
        require(not response.read(1), "out-of-range response had a body")
    with owner.request("GET", path) as response:
        status(response, 200, "download", no_store=True)
        require(response.getheader("Content-Length") == str(size)
                and response.getheader("Content-Disposition", "").startswith("attachment;")
                and response.getheader("X-Content-Type-Options") == "nosniff",
                "download length or security headers did not match")
        digest = hashlib.sha256()
        for chunk in limited_chunks(response, size):
            digest.update(chunk)
        require(digest.digest() == hashlib.sha256(payload).digest(), "download SHA-256 did not match")
    print("PASS ownership, HEAD, Range, attachment headers, and full download SHA-256")
    if interrupted:
        print("PASS a complete PUT after disconnect stored the correct contents for the same file ID")
    return path, payload


def check_http2_storage(owner, peer, path, payload, ca_bundle):
    size = len(payload)
    body, _ = http2_get(owner, path, 200, size, ca_bundle)
    require(hashlib.sha256(body).digest() == hashlib.sha256(payload).digest(), "HTTP/2 download SHA-256 did not match")
    partial, content_range = http2_get(owner, path, 206, 17, ca_bundle, range_header="bytes=-17")
    require(partial == payload[-17:] and content_range == f"bytes {size - 17}-{size - 1}/{size}".encode(),
            "HTTP/2 suffix range did not match")
    http2_get(peer, path, 404, JSON_LIMIT, ca_bundle)
    print("PASS HTTP/2 authenticated download, suffix range, and peer denial")


class TransferTiming(NamedTuple):
    started: float
    finished: float
    request_id: str


def write_bulk_payload(source):
    digest = hashlib.sha256()
    with source.open("wb") as body:
        for offset in range(0, BULK_SIZE, CHUNK_SIZE):
            chunk = secrets.token_bytes(min(CHUNK_SIZE, BULK_SIZE - offset))
            body.write(chunk)
            digest.update(chunk)
    return digest.digest(), chunk[-17:]


def bulk_upload(owner, path, ca_bundle, headers, source, *, rate_limit=None):
    started = time.monotonic()
    _, _, uploaded, location, reference = http2_transfer(
        owner, path, 201, 0, ca_bundle, headers=headers, source=source,
        timeout=BULK_TIMEOUT, rate_limit=rate_limit,
    )
    finished = time.monotonic()
    require(uploaded == BULK_SIZE and location == path.encode(),
            "HTTP/2 bulk upload size or logical location did not match")
    require(re.fullmatch(REQUEST_ID_PATTERN.encode(), reference), "HTTP/2 bulk upload request ID did not match")
    return TransferTiming(started, finished, reference.decode())


def bulk_download(owner, path, ca_bundle, directory, expected, *, rate_limit=None):
    with TemporaryFile(dir=directory) as download:
        started = time.monotonic()
        _, _, _, _, reference = http2_transfer(
            owner, path, 200, BULK_SIZE, ca_bundle, output=download,
            timeout=BULK_TIMEOUT, rate_limit=rate_limit,
        )
        finished = time.monotonic()
        received = download.tell()
        download.seek(0)
        require(received == BULK_SIZE and hashlib.file_digest(download, "sha256").digest() == expected,
                "HTTP/2 bulk download size or SHA-256 did not match")
    require(re.fullmatch(REQUEST_ID_PATTERN.encode(), reference), "HTTP/2 bulk download request ID did not match")
    return TransferTiming(started, finished, reference.decode())


def shared_transfer_window(transfers):
    require(len({item.request_id for item in transfers}) == 4,
            "each concurrent HTTP/2 transfer must have its own request ID")
    overlap = min(item.finished for item in transfers) - max(item.started for item in transfers)
    require(overlap >= 1, "the four concurrent HTTP/2 transfers did not share a one-second client window")
    return overlap


def check_concurrent_http2(owner, mutation, ca_bundle, directory, read_path, read_digest):
    upload_headers = {**mutation, "Content-Type": "application/octet-stream"}
    writes = []
    for index in range(2):
        source = directory / f"concurrent-upload-{index}"
        digest, _ = write_bulk_payload(source)
        file_id, path = register_file(owner, mutation, BULK_SIZE)
        writes.append((file_id, path, source, digest))
    write_paths = {path for _, path, _, _ in writes}
    require(len(write_paths) == 2 and read_path not in write_paths,
            "the concurrent probe requires distinct writable file IDs")
    start = Barrier(4, timeout=5)

    def transfer(method, operation, *args):
        start.wait()
        sample = operation(*args, rate_limit=CONCURRENT_RATE_LIMIT)
        print(f"Concurrent HTTP/2 {method} {BULK_SIZE} bytes in {sample.finished - sample.started:.3f}s "
              f"(request ID {sample.request_id})", flush=True)
        return sample

    print(f"Concurrent HTTP/2 probe started at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}", flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        uploads = [pool.submit(transfer, "PUT", bulk_upload, owner, path, ca_bundle, upload_headers, source)
                   for _, path, source, _ in writes]
        downloads = [pool.submit(transfer, "GET", bulk_download, owner, read_path, ca_bundle, directory, read_digest)
                     for _ in range(2)]
        samples = [job.result() for job in uploads + downloads]
    overlap = shared_transfer_window(samples)
    for file_id, path, _, digest in writes:
        wait_for_completion(owner, file_id, BULK_SIZE)
        checked = bulk_download(owner, path, ca_bundle, directory, digest)
        print(f"Verified concurrent upload {file_id} (readback request ID {checked.request_id})", flush=True)
    print(f"PASS two 50 MiB HTTP/2 uploads and two downloads shared a {overlap:.3f}s client window; "
          "completion and SHA-256 matched")


def check_bulk_http2(owner, peer, csrf, ca_bundle, *, concurrent=False):
    mutation = {"Origin": owner.origin, "X-CSRF-Token": csrf}
    with TemporaryDirectory(prefix="bap-acceptance-") as directory:
        directory = Path(directory)
        source = directory / "upload"
        digest, suffix = write_bulk_payload(source)
        file_id, path = register_file(owner, mutation, BULK_SIZE)
        upload_headers = {**mutation, "Content-Type": "application/octet-stream"}
        uploaded = bulk_upload(owner, path, ca_bundle, upload_headers, source)
        print(f"HTTP/2 bulk upload {BULK_SIZE} bytes in {uploaded.finished - uploaded.started:.3f}s "
              f"(request ID {uploaded.request_id})", flush=True)
        wait_for_completion(owner, file_id, BULK_SIZE)
        downloaded = bulk_download(owner, path, ca_bundle, directory, digest)
        partial, content_range = http2_get(owner, path, 206, 17, ca_bundle, range_header="bytes=-17")
        require(partial == suffix and content_range == f"bytes {BULK_SIZE - 17}-{BULK_SIZE - 1}/{BULK_SIZE}".encode(),
                "HTTP/2 bulk suffix range did not match")
        http2_get(peer, path, 404, JSON_LIMIT, ca_bundle)
        print(f"HTTP/2 bulk download {BULK_SIZE} bytes in {downloaded.finished - downloaded.started:.3f}s "
              f"(request ID {downloaded.request_id})")
        print("PASS HTTP/2 50 MiB upload, completion, full download SHA-256, suffix range, and peer denial")
        if concurrent:
            check_concurrent_http2(owner, mutation, ca_bundle, directory, path, digest)


def check_sse(owner, anonymous, ca_bundle):
    path = "/api/stream/events"
    http2_get(anonymous, path, 401, JSON_LIMIT, ca_bundle)
    ticks = [f'id: {i}\nevent: tick\ndata: {{"tick": {i}}}\n\n'.encode() for i in range(20)]
    done = b"event: done\ndata: {}\n\n"
    with TemporaryDirectory(prefix="bap-events-") as directory:
        body_path = Path(directory) / "events"
        with body_path.open("wb") as output, ThreadPoolExecutor(max_workers=1) as workers:
            started = time.monotonic()
            transfer = workers.submit(
                http2_transfer, owner, path, 200, JSON_LIMIT, ca_bundle,
                headers={"Accept": "text/event-stream"}, output=output,
                stream_content_type=b"text/event-stream",
            )
            first_elapsed = None
            while not transfer.done() and time.monotonic() - started < 2:
                observed = body_path.read_bytes()
                if observed.startswith(ticks[0]):
                    elapsed = time.monotonic() - started
                    if done not in observed and not transfer.done() and elapsed < 2:
                        first_elapsed = elapsed
                    break
                time.sleep(0.025)
            transfer.result()
        require(first_elapsed is not None, "HTTP/2 SSE did not deliver its first event within 2 seconds before completion")
        require(body_path.read_bytes() == b"".join(ticks) + done,
                "HTTP/2 SSE did not deliver the 20 events and completion in order")
    print(f"PASS HTTP/2 SSE first event in {first_elapsed:.3f}s, ordered completion, and anonymous denial")


def check_websocket(owner, anonymous):
    try:
        from websockets.exceptions import InvalidStatus, WebSocketException
        from websockets.sync.client import connect
    except ImportError:
        raise AcceptanceFailure("--streams requires the websockets client used by the integration tests") from None

    @contextmanager
    def open_echo(client, origin):
        endpoint = (client.endpoint.hostname, client.endpoint.port or 443)
        # A preconnected socket fixes the destination and prevents the client from
        # forwarding the test Cookie to any address named in a redirect.
        with socket.create_connection(endpoint, timeout=5) as tcp:
            with connect(f"wss://{client.endpoint.netloc}/api/ws/echo", sock=tcp, ssl=client.tls,
                         origin=origin, additional_headers=client.headers, proxy=None,
                         open_timeout=5, close_timeout=2, max_size=1024, compression=None) as websocket:
                yield websocket

    try:
        for client, origin, expected in ((anonymous, owner.origin, 401),
                                          (owner, "https://example.invalid", 403)):
            try:
                with open_echo(client, origin):
                    raise AcceptanceFailure(f"WebSocket upgraded instead of returning HTTP {expected}")
            except InvalidStatus as error:
                require(error.response.status_code == expected,
                        f"WebSocket returned HTTP {error.response.status_code}; expected {expected}")
        with open_echo(owner, owner.origin) as websocket:
            for _ in range(2):
                message = f"bap-acceptance-{secrets.token_hex(8)}"
                websocket.send(message)
                require(websocket.recv(timeout=5) == message, "WebSocket echo did not match the sent message")
    except WebSocketException as error:
        raise AcceptanceFailure(f"WebSocket acceptance failed: {type(error).__name__}") from None
    print("PASS WebSocket authenticated two round trips and rejected anonymous and cross-origin upgrades")


def check_session_lifecycle(owner, peer, owner_identity, peer_identity, mode):
    origin = {"Origin": owner.origin}
    for action in ("refresh", "logout"):
        step = f"{action} without CSRF"
        with owner.request("POST", f"/auth/{action}", headers=origin) as response:
            status(response, 403, step, no_store=True)
            expect_error(response, "csrf_missing", step)
    print("PASS refresh and logout reject missing CSRF with non-cacheable public errors")

    mutation = {**origin, "X-CSRF-Token": csrf_token(owner_identity)}
    active = owner
    with owner.request("POST", "/auth/refresh", headers=mutation) as response:
        if mode == "refresh":
            status(response, 204, "session refresh", no_store=True)
            active = TestClient(owner.origin, owner.tls, session_cookie(response))
        else:
            status(response, 401, "refresh without an IdP token", no_store=True)
            expect_error(response, "reauthentication_required", "refresh without an IdP token")
        print(f"Refresh request ID {request_id(response, 'refresh')}", flush=True)
    current = identity(active, "owner after refresh attempt")
    require(current["principalId"] == owner_identity["principalId"], "the owner principal changed")
    if mode == "refresh":
        print("PASS refresh preserves the principal and returns an active secure cookie")
    else:
        print("PASS refresh without an IdP token requires reauthentication")

    with active.request("POST", "/auth/logout", headers={**origin, "X-CSRF-Token": csrf_token(current)}) as response:
        status(response, 204, "logout", no_store=True)
        session_cookie(response, expired=True)
        print(f"Logout request ID {request_id(response, 'logout')}", flush=True)
    for client in (owner, active) if mode == "refresh" else (owner,):
        with client.request("GET", "/auth/me") as response:
            status(response, 401, "logged-out session", no_store=True)
            expect_error(response, "session_invalid", "logged-out session")
    require(identity(peer, "peer after owner logout")["principalId"] == peer_identity["principalId"],
            "the peer principal changed after the owner logged out")
    print("PASS logout revokes the owner session and preserves the peer")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, type=https_origin, help="HTTPS origin of the dedicated test deployment")
    parser.add_argument("--ca-bundle", type=Path, help="CA bundle for a locally issued test certificate")
    parser.add_argument("--http2", action="store_true", help="also validate HTTP/2 negotiation and authenticated downloads")
    parser.add_argument("--bulk-http2", action="store_true", help="also upload and download a separate 50 MiB file over HTTP/2")
    parser.add_argument("--concurrent-http2", action="store_true",
                        help="run the 50 MiB HTTP/2 checks and overlap two uploads and two downloads")
    parser.add_argument("--streams", action="store_true", help="also check the fixture's HTTP/2 SSE and HTTP/1.1 WebSocket")
    parser.add_argument("--conditional-write", action="store_true",
                        help="race two authorized uploads to the same synthetic file ID and verify one commit")
    parser.add_argument("--interrupted-upload", action="store_true",
                        help="disconnect a partial upload before completing the same synthetic file")
    parser.add_argument("--zero-byte-upload", action="store_true", help="also store and retrieve a separate zero-byte file")
    parser.add_argument("--session-lifecycle", choices=("refresh", "reauthenticate"),
                        help="verify the expected IdP refresh policy and log out the owner test session")
    args = parser.parse_args()
    try:
        tls = ssl.create_default_context(cafile=str(args.ca_bundle) if args.ca_bundle else None)
        anonymous = TestClient(args.origin, tls)
        if args.http2 or args.bulk_http2 or args.concurrent_http2 or args.streams:
            require_http2_curl()
            http2_get(anonymous, "/health/live", 200, JSON_LIMIT, args.ca_bundle)
            print("PASS HTTP/2 health check")
        owner_cookie, peer_cookie = read_session_cookies()
        for name in ("live", "ready"):
            with anonymous.request("GET", f"/health/{name}") as response:
                status(response, 200, f"health {name}")
        with anonymous.request("GET", "/auth/me") as response:
            status(response, 401, "anonymous session", no_store=True)
            expect_error(response, "authentication_required", "anonymous session")
        owner = TestClient(args.origin, tls, owner_cookie)
        peer = TestClient(args.origin, tls, peer_cookie)
        owner_identity = identity(owner, "owner")
        peer_identity = identity(peer, "peer")
        require(owner_identity["principalId"] != peer_identity["principalId"],
                "the two test sessions identify the same principal")
        csrf = csrf_token(owner_identity)
        if args.session_lifecycle:
            require(owner_identity.get("refreshAvailable") is (args.session_lifecycle == "refresh"),
                    "the owner session's refresh availability did not match the selected mode")
        print("PASS health and two distinct test sessions")
        print("PASS auth/me responses are non-cacheable and expose only public fields")
        if args.streams:
            check_websocket(owner, anonymous)
            check_sse(owner, anonymous, args.ca_bundle)
        path, payload = check_storage(owner, peer, csrf, conditional=args.conditional_write,
                                      interrupted=args.interrupted_upload)
        if args.http2:
            check_http2_storage(owner, peer, path, payload, args.ca_bundle)
        if args.zero_byte_upload:
            check_storage(owner, peer, csrf, payload=b"")
            print("PASS zero-byte upload, completion, HEAD, download, and Range rejection")
        if args.bulk_http2 or args.concurrent_http2:
            check_bulk_http2(owner, peer, csrf, args.ca_bundle, concurrent=args.concurrent_http2)
        if args.session_lifecycle:
            check_session_lifecycle(owner, peer, owner_identity, peer_identity, args.session_lifecycle)
    except AcceptanceFailure as error:
        sys.exit(f"Provider acceptance failed: {error}")
    except (OSError, HTTPException, ValueError, EOFError, GetPassWarning, subprocess.TimeoutExpired,
            BrokenBarrierError) as error:
        sys.exit(f"Provider acceptance failed: {type(error).__name__}")


if __name__ == "__main__":
    main()
