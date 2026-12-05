#!/usr/bin/env python3
"""Run the local shared-Redis contracts against two real proxy containers."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import tomllib

import requests

from smoke import (
    BASE, REDIS_TLS_OPTIONS, REDIS_TLS_URL, ROOT, allocate_file, backend_work, check, checks, client,
    expect_continue, fixture_certificate, fixture_environment, login, mutate, put, redis_tls_service, wait_ready,
)


PEER = "https://localhost:9444"
EDGE = "https://localhost:9445"
IDP_HEALTH = "http://localhost:9000/health"
SECONDS_PER_DAY = 86_400
NEXT_SIGNING_KEY = "BAP_FIXTURE_NEXT_SESSION_SIGNING_KEY"


def replace_setting(config, current, replacement):
    if config.count(current) != 1:
        raise ValueError(f"demo config must contain exactly one {current!r}")
    return config.replace(current, replacement)


def compose_override(directory, provider, proxy_image):
    config = (ROOT / "config" / f"demo.{provider}.toml").read_text()
    config = replace_setting(config, "trusted_edge = false",
                             "trusted_edge = true\ntrust_forwarded_for = true")
    config = replace_setting(config, "requests_per_second = 2\nburst = 3",
                             "requests_per_second = 1\nburst = 2")
    config = replace_setting(config, "downloads_per_day = 100", "downloads_per_day = 2")
    primary = directory / "primary.toml"
    primary.write_text(config)
    peer = directory / "peer.toml"
    peer.write_text(replace_setting(config, 'listen = "0.0.0.0:9443"', 'listen = "0.0.0.0:9444"'))
    override = directory / "compose.yaml"
    image = f"    image: {json.dumps(proxy_image)}\n" if proxy_image else ""
    override.write_text(f"""services:
  network:
    ports:
      - "127.0.0.1:9444:9444"
      - "127.0.0.1:9445:9445"
  idp:
    environment:
      OIDC_FIXTURE_DELAY_REFRESH: "1"
  proxy:
{image}    environment:
      {NEXT_SIGNING_KEY}: "${{{NEXT_SIGNING_KEY}:?missing fixture signing key}}"
    volumes:
      - {json.dumps(str(primary) + ":/app/config.toml:ro")}
    healthcheck:
      disable: true
  peer:
    extends:
      file: {json.dumps(str(ROOT / "compose.yaml"))}
      service: proxy
{image}    environment:
      {NEXT_SIGNING_KEY}: "${{{NEXT_SIGNING_KEY}:?missing fixture signing key}}"
    volumes:
      - {json.dumps(str(peer) + ":/app/config.toml:ro")}
    healthcheck:
      disable: true
  replica-ingress:
    image: node:22.16.0-bookworm-slim
    command: ["node", "/fixture-ingress.mjs"]
    environment:
      REPLICA_INGRESS: "1"
    network_mode: "service:network"
    depends_on:
      network: {{condition: service_started}}
    volumes:
      - "./examples/ingress.mjs:/fixture-ingress.mjs:ro"
      - "./.local/tls:/run/bap/tls:ro"
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
""")
    return override


def redis_tls_overrides(directory):
    cert, service = redis_tls_service(directory)
    redis_client = {"environment": {"REDIS_URL": REDIS_TLS_URL}}
    transport = directory / "redis-tls.yaml"
    transport.write_text(json.dumps({"services": {"redis": service, "proxy": redis_client, "peer": redis_client}}))
    trust = directory / "redis-trust.yaml"
    ca = f"""    environment:
      SSL_CERT_FILE: /redis-ca.pem
    volumes:
      - {json.dumps(str(cert) + ":/redis-ca.pem:ro")}
"""
    trust.write_text(f"services:\n  proxy:\n{ca}  peer:\n{ca}")
    wrong_host = directory / "redis-host.yaml"
    wrong_host.write_text(f"""services:
  proxy:
    environment:
      REDIS_URL: {json.dumps(REDIS_TLS_URL.replace("127.0.0.1", "localhost"))}
""")
    return transport, trust, wrong_host


def check_redis_tls_startup(compose, env, trust, wrong_host):
    subprocess.run([*compose, "up", "--no-build", "-d", "--wait", "--wait-timeout", "30", "redis"],
                   cwd=ROOT, env=env, check=True, timeout=45)
    ping = subprocess.run([*compose, "exec", "-T", "redis", "redis-cli", *REDIS_TLS_OPTIONS, "PING"],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=5)
    check("the TLS Redis fixture still requires an authenticated client",
          "NOAUTH" in ping.stdout + ping.stderr)

    for label, overrides in (
        ("an untrusted Redis certificate", ()),
        ("a Redis certificate for a different host", ("-f", str(trust), "-f", str(wrong_host))),
    ):
        startup = [*compose, *overrides]
        subprocess.run([*startup, "up", "--no-build", "--no-deps", "--force-recreate", "-d", "proxy"],
                       cwd=ROOT, env=env, check=True, timeout=25)
        proxy = subprocess.check_output([*startup, "ps", "--all", "-q", "proxy"],
                                        cwd=ROOT, env=env, text=True, timeout=10).strip()
        code = subprocess.check_output(["docker", "wait", proxy], text=True, timeout=15).strip()
        logs = subprocess.run(["docker", "logs", "--tail", "12", proxy], check=True,
                              capture_output=True, text=True, timeout=10)
        check(f"the proxy refuses to start with {label}",
              code == "1" and "startup dependency initialization failed" in logs.stdout + logs.stderr,
              f"proxy exit code {code}; expected the dependency startup error")


def wait_for(condition, description, seconds=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(.025)
    check(description, False)


def wait_for_proxy(target):
    with client() as browser:
        def ready():
            try:
                return browser.get(target + "/health/ready", timeout=2).status_code == 200
            except (requests.ConnectionError, requests.Timeout):
                return False

        wait_for(ready, f"the proxy on {target} becomes ready", seconds=20)


def download_wave(session, resource, targets):
    start = Barrier(len(targets), timeout=5)

    def download(target):
        with client() as browser:
            browser.cookies.update(session.cookies)
            start.wait()
            return browser.get(target + resource, timeout=10)

    with ThreadPoolExecutor(max_workers=len(targets)) as executor:
        return list(executor.map(download, targets))


def daily_retry_matches(response, before, after, next_day):
    wait = int(response.headers.get("Retry-After", "0"))
    return (response.status_code == 429 and response.json()["error"]["code"] == "daily_limit"
            and wait > 0 and before + wait <= next_day <= after + wait)


def check_live_daily_rollover(session, redis, resource, payload, key, limit):
    def clock():
        return int(redis("TIME").splitlines()[0])

    def counter():
        return redis("HMGET", key, "day", "count").splitlines()

    now = clock()
    day = now // SECONDS_PER_DAY
    boundary = (day + 1) * SECONDS_PER_DAY
    remaining = boundary - now
    check("the live test is ready between 12 and 180 seconds before Redis midnight",
          12 <= remaining <= 180, f"seconds until Redis midnight: {remaining}")
    old_counter = [str(day), str(limit)]
    check("Redis holds the exhausted allowance for the current UTC day", counter() == old_counter)
    print(f"Waiting for the live UTC quota rollover using Redis TIME, {remaining}s to midnight")
    deadline = time.monotonic() + remaining + 15

    def wait_until(target):
        while (current := clock()) < target:
            if time.monotonic() >= deadline:
                raise AssertionError("the Redis clock did not reach the expected UTC boundary")
            time.sleep(min(2, max(.05, target - current - .75)))
        return current

    before = wait_until(boundary - 8)
    refused = download_wave(session, resource, (BASE, PEER))
    after = clock()
    check("both proxies decline downloads just before midnight with the correct Retry-After",
          before < boundary and after < boundary
          and all(daily_retry_matches(response, before, after, boundary) for response in refused))
    print(f"Redis TIME puts the exhausted-allowance wave {boundary - before} to {boundary - after}s before midnight")
    check("the pre-midnight refusals do not change the shared allowance", counter() == old_counter)

    crossed = wait_until(boundary)
    check("Redis TIME reaches the next UTC day", boundary <= crossed <= boundary + 5)
    heads = [session.head(target + resource, timeout=5) for target in (BASE, PEER)]
    check("HEAD succeeds after midnight on both proxies without consuming a new allowance",
          all(response.status_code == 200 and response.headers.get("Content-Length") == str(len(payload))
              for response in heads) and counter() == old_counter)

    before = clock()
    attempts = download_wave(session, resource, (BASE, PEER, BASE))
    first, second, denied = sorted(attempts, key=lambda response: response.status_code)
    after = clock()
    check("the two proxies allow exactly two downloads from the new shared allowance",
          after <= boundary + 8 and all(response.status_code == 200 and response.content == payload
                                        for response in (first, second))
          and daily_retry_matches(denied, before, after, boundary + SECONDS_PER_DAY)
          and counter() == [str(day + 1), str(limit)])
    print(f"Redis TIME puts the new-allowance wave {before - boundary} to {after - boundary}s after midnight")


def check_storage_quota(session, me, redis, config, *, utc_rollover=False):
    payload = b"shared storage quota"
    csrf = me["csrfToken"]
    file_id = allocate_file(session, csrf, len(payload))
    check("peer can upload a file allocated through the primary",
          put(session, file_id, csrf, payload, target=PEER).status_code == 201)
    check("primary observes completion of the peer upload", wait_ready(session, file_id))

    resource = "/storage/files/" + file_id
    whole = session.get(BASE + resource, timeout=10)
    partial = session.get(PEER + resource, headers={"Range": "bytes=1-2"}, timeout=10)
    denied = session.get(BASE + resource, timeout=10)
    check("GET and Range count towards the same daily quota across proxies",
          whole.status_code == 200 and whole.content == payload
          and partial.status_code == 206 and partial.content == payload[1:3]
          and denied.status_code == 429 and denied.json()["error"]["code"] == "daily_limit"
          and int(denied.headers.get("Retry-After", "0")) > 0)
    check("HEAD remains allowed after both proxies exhaust the shared quota",
          session.head(PEER + resource, timeout=10).status_code == 200)

    prefix = config["redis"]["key_prefix"]
    namespace = config["storage"]["namespace"]
    limit = config["storage"]["downloads_per_day"]
    key = f'{prefix}:daily:{namespace}:{me["principalId"]}:download'
    check("the existing counter contains the exhausted daily allowance",
          redis("HGET", key, "count") == str(limit))
    if utc_rollover:
        check_live_daily_rollover(session, redis, resource, payload, key, limit)
        return resource
    previous_day = int(redis("TIME").splitlines()[0]) // SECONDS_PER_DAY - 1
    # Age only this fixture's counter. The proxies continue to use Redis TIME.
    redis("HSET", key, "day", str(previous_day))
    head = session.head(BASE + resource, timeout=10)
    check("HEAD leaves the previous day's counter unchanged",
          head.status_code == 200 and redis("HGET", key, "day") == str(previous_day)
          and redis("HGET", key, "count") == str(limit))

    partial = session.get(PEER + resource, headers={"Range": "bytes=1-2"}, timeout=10)
    before = int(redis("TIME").splitlines()[0])
    day = before // SECONDS_PER_DAY
    check("the peer opens the new UTC allowance and charges the Range request",
          partial.status_code == 206 and partial.content == payload[1:3]
          and redis("HMGET", key, "day", "count").splitlines() == [str(day), "1"])

    results = download_wave(session, resource, (BASE, PEER))
    allowed, denied = sorted(results, key=lambda response: response.status_code)
    check("only one proxy can consume the last download in the new UTC allowance",
          allowed.status_code == 200 and allowed.content == payload and denied.status_code == 429
          and denied.json()["error"]["code"] == "daily_limit"
          and redis("HMGET", key, "day", "count").splitlines() == [str(day), str(limit)])
    after = int(redis("TIME").splitlines()[0])
    next_day = (day + 1) * SECONDS_PER_DAY
    check("the denied download reports the next UTC boundary",
          daily_retry_matches(denied, before, after, next_day))
    return resource


def check_rate_bucket(session):
    start = Barrier(4)

    def visit(target):
        with client() as browser:
            browser.cookies.update(session.cookies)
            browser.get(target + "/health/live", timeout=4).raise_for_status()
            start.wait(timeout=5)
            return browser.get(target + "/api/rate/ping", timeout=5)

    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(visit, (BASE, PEER, BASE, PEER)))
    status = sorted(response.status_code for response in responses)
    check("both processes enforce one shared rate bucket", status == [200, 200, 429, 429], str(status))
    check("shared rate rejection includes a retry interval and reason",
          all(response.json()["error"]["code"] == "rate_limited"
              and int(response.headers.get("Retry-After", "0")) > 0
              for response in responses if response.status_code == 429))


def check_concurrency(session):
    def work(target):
        with client() as holder:
            holder.cookies.update(session.cookies)
            return holder.get(target + "/api/limited/work", params={"ms": 4500}, timeout=10)

    with ThreadPoolExecutor(max_workers=4) as executor:
        primary = [executor.submit(work, BASE) for _ in range(2)]
        wait_for(lambda: backend_work(session)["active"] == 2, "primary pool fills")
        peer = [executor.submit(work, PEER) for _ in range(2)]
        wait_for(lambda: backend_work(session)["active"] == 4, "peer has its own two permits")
        check("both processes complete requests admitted to their local pools",
              all(request.result().status_code == 200 for request in primary + peer))
    check("the shared backend observes the sum of the two local capacities",
          backend_work(session)["peak"] == 4)


def container_id(compose, env, service):
    return subprocess.check_output([*compose, "ps", "-q", service], cwd=ROOT, env=env,
                                   text=True, timeout=10).strip()


def check_rolling_replacement(compose, env, session, me, resource):
    def check_session_and_quota(target, description):
        identity = session.get(target + "/auth/me", timeout=5)
        check(f"{description} recognizes the same session",
              identity.status_code == 200 and identity.json()["principalId"] == me["principalId"])
        denied = session.get(target + resource, timeout=5)
        check(f"{description} enforces the already exhausted storage quota",
              denied.status_code == 429 and denied.json()["error"]["code"] == "daily_limit"
              and int(denied.headers.get("Retry-After", "0")) > 0)

    revoked, revoked_me = login("bob", session=ingress_client("192.0.2.50"))
    with revoked:
        cookies = revoked.cookies.copy()
        check("a separate session is revoked before proxy replacement",
              mutate(revoked, "/auth/logout", revoked_me["csrfToken"]).status_code == 204)
        revoked.cookies.update(cookies)
        redis_id = container_id(compose, env, "redis")
        for service, target, survivor, survivor_target in (
            ("peer", PEER, "proxy", BASE),
            ("proxy", BASE, "peer", PEER),
        ):
            before, survivor_id = container_id(compose, env, service), container_id(compose, env, survivor)
            check("both proxies and Redis are running before replacement",
                  bool(before and survivor_id and redis_id))
            subprocess.run([*compose, "stop", service], cwd=ROOT, env=env, check=True, timeout=25)
            check(f"{service} stops before replacement", not container_id(compose, env, service))
            check_session_and_quota(survivor_target, f"the surviving {survivor}")

            subprocess.run([*compose, "up", "--no-deps", "--no-build", "--force-recreate", "-d", service],
                           cwd=ROOT, env=env, check=True, timeout=30)
            wait_for_proxy(target)
            after = container_id(compose, env, service)
            check(f"{service} has a new container and the survivor and Redis are retained",
                  bool(after) and after != before and container_id(compose, env, survivor) == survivor_id
                  and container_id(compose, env, "redis") == redis_id)
            check_session_and_quota(target, f"the replacement {service}")
            check(f"the replacement {service} accepts CSRF from the original session",
                  mutate(session, "/api/echo", me["csrfToken"], data=b"after replacement", target=target).status_code == 200)
            check(f"the replacement {service} rejects the revoked session",
                  revoked.get(target + "/auth/me", timeout=5).status_code == 401)


def check_forced_recovery(compose, env, session, resource):
    primary = container_id(compose, env, "proxy")
    peer = container_id(compose, env, "peer")
    redis = container_id(compose, env, "redis")
    check("both proxies and Redis are running before the forced stop", bool(primary and peer and redis))
    payload = b"ordinary transfer data\n" * 4096
    upload, me = login("bob", session=ingress_client("192.0.2.70"))
    with upload:
        def ready_through_ingress(port):
            try:
                ready = upload.get(EDGE + "/health/ready", timeout=2)
            except (requests.ConnectionError, requests.Timeout):
                return False
            return ready.status_code == 200 and ready.headers.get("X-Fixture-Replica") == str(port)

        wait_for(lambda: ready_through_ingress(9443), "the ingress selects the ready primary", seconds=6)
        identity = upload.get(EDGE + "/auth/me", timeout=5)
        check("the ingress initially serves the existing session through the primary",
              identity.status_code == 200 and identity.headers.get("X-Fixture-Replica") == "9443"
              and identity.json()["principalId"] == me["principalId"])
        csrf = me["csrfToken"]
        file_id = allocate_file(upload, csrf, len(payload))
        path = f"/storage/files/{file_id}"
        with expect_continue(upload, csrf, "PUT", path, len(payload),
                             content_type="application/octet-stream") as connection:
            connection.send(payload[:65536])
            subprocess.run([*compose, "kill", "--signal", "SIGKILL", "proxy"],
                           cwd=ROOT, env=env, check=True, timeout=10)
            exit_code = subprocess.check_output(["docker", "wait", primary],
                                                env=env, text=True, timeout=10).strip()
            check("the primary exits via SIGKILL while the upload is incomplete", exit_code == "137")
            try:
                connection.getresponse().close()
            except (ConnectionError, ssl.SSLEOFError):
                interrupted = True
            else:
                interrupted = False
            check("the interrupted upload has no final HTTP response", interrupted)

        with client() as observer:
            try:
                observer.get(BASE + "/health/ready", timeout=2)
            except requests.ConnectionError:
                offline = True
            else:
                offline = False
        check("the stopped proxy no longer serves its readiness endpoint", offline)
        wait_for(lambda: ready_through_ingress(9444), "the ingress routes to the ready peer after the stop", seconds=6)
        identity = upload.get(EDGE + "/auth/me", timeout=5)
        check("the same ingress accepts the upload session through the surviving peer",
              identity.status_code == 200 and identity.headers.get("X-Fixture-Replica") == "9444"
              and identity.json()["principalId"] == me["principalId"])
        limited = session.get(EDGE + resource, timeout=5)
        check("the surviving peer retains the exhausted shared download quota",
              limited.status_code == 429 and limited.headers.get("X-Fixture-Replica") == "9444"
              and limited.json()["error"]["code"] == "daily_limit")
        record = upload.get(f"{EDGE}/api/files/{file_id}", timeout=5)
        check("the interrupted upload remains pending on the surviving peer",
              record.status_code == 200 and record.headers.get("X-Fixture-Replica") == "9444"
              and record.json()["status"] == "pending")
        retried = put(upload, file_id, csrf, payload, target=EDGE)
        check("the surviving peer can explicitly retry the same upload",
              retried.status_code == 201 and retried.headers.get("X-Fixture-Replica") == "9444")

        subprocess.run([*compose, "up", "--no-deps", "--no-build", "--force-recreate", "-d", "proxy"],
                       cwd=ROOT, env=env, check=True, timeout=35)
        wait_for_proxy(BASE)
        replacement = container_id(compose, env, "proxy")
        check("the primary is replaced while the peer and Redis stay in place",
              bool(replacement) and replacement != primary and container_id(compose, env, "peer") == peer
              and container_id(compose, env, "redis") == redis)
        check("the replacement sees completion of the retried upload", wait_ready(upload, file_id))
        wait_for(lambda: ready_through_ingress(9443), "the ingress returns to the replaced primary", seconds=6)
        downloaded = upload.get(EDGE + path, timeout=5)
        check("the same ingress returns to the replacement and downloads the exact bytes",
              downloaded.status_code == 200 and downloaded.headers.get("X-Fixture-Replica") == "9443"
              and downloaded.content == payload)


def check_refresh_and_logout(session, me):
    csrf = me["csrfToken"]

    def refresh(target, cookies):
        with client() as browser:
            browser.cookies.update(cookies)
            return mutate(browser, "/auth/refresh", csrf, target=target)

    with client() as observer, ThreadPoolExecutor(max_workers=1) as executor:
        def stats():
            response = observer.get(IDP_HEALTH, timeout=3)
            response.raise_for_status()
            return response.json()

        before = stats()["refreshRequests"]
        in_flight = executor.submit(refresh, BASE, session.cookies.copy())
        wait_for(lambda: stats()["refreshInFlight"] == 1, "IdP holds the primary refresh in flight")
        duplicate = mutate(session, "/auth/refresh", csrf, target=PEER)
        winner = in_flight.result()
        check("only one refresh succeeds across the two processes",
              winner.status_code == 204 and "__Host-session" in winner.cookies
              and duplicate.status_code == 409
              and duplicate.json()["error"]["code"] == "refresh_in_progress"
              and duplicate.headers.get("Retry-After") == "1")
        check("the IdP receives one exchange for the competing refreshes",
              stats()["refreshRequests"] == before + 1)

        session.cookies.update(winner.cookies)
        response = session.get(PEER + "/auth/me", timeout=5)
        check("the peer accepts the renewed session and retains the principal",
              response.status_code == 200 and response.json()["principalId"] == me["principalId"])

        old_cookies = session.cookies.copy()
        in_flight = executor.submit(refresh, BASE, old_cookies)
        wait_for(lambda: stats()["refreshInFlight"] == 1, "IdP holds the next refresh in flight")
        logout = mutate(session, "/auth/logout", csrf, target=PEER)
        check("logout succeeds during a refresh on the other process", logout.status_code == 204)
        late = in_flight.result()
        check("a delayed refresh cannot issue a new session after logout",
              late.status_code == 401 and late.json()["error"]["code"] == "reauthentication_required"
              and "__Host-session" not in late.cookies and stats()["refreshRequests"] == before + 2)

    with client() as browser:
        browser.cookies.update(old_cookies)
        check("both processes reject the revoked session",
              all(browser.get(target + "/auth/me", timeout=5).status_code == 401
                  for target in (BASE, PEER)))


def ingress_client(address):
    browser = client()
    browser.headers["X-Forwarded-For"] = address
    return browser


def check_login_admission(redis, prefix):
    with ingress_client("192.0.2.10") as first, ingress_client("192.0.2.20") as second:
        path = "/auth/login?provider=demo"
        response = first.get(BASE + path, allow_redirects=False, timeout=5)
        check("first client can initialize a valid login transaction", response.status_code == 302)

        # Put the first client's fixture bucket in a deterministic exhausted state.
        keys = redis("--scan", "--pattern", f"{prefix}:auth-login-client:*").splitlines()
        check("admission created exactly one client key", len(keys) == 1)
        now = int(redis("TIME").splitlines()[0])
        redis("HSET", keys[0], "tokens", "0", "at", str(now + 30))
        redis("EXPIRE", keys[0], "30")

        def check_first_limited(target):
            response = first.get(target + path, allow_redirects=False, timeout=5)
            check("exhausted client receives 429 on " + target,
                  response.status_code == 429 and "Retry-After" in response.headers)

        check_first_limited(BASE)
        check_first_limited(PEER)
        _, me = login("bob", check_transaction=True, session=second)
        check("second client has an authenticated session while the first remains limited",
              bool(me["principalId"]))
        check_first_limited(PEER)


def exercise(compose, env, config, redis_tls, *, utc_rollover=False):
    options = " ".join(REDIS_TLS_OPTIONS) if redis_tls else ""

    def redis(*args):
        command = f'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli {options} --raw "$@"'
        return subprocess.check_output([*compose, "exec", "-T", "redis", "sh", "-c", command, "redis-cli", *args],
                                       cwd=ROOT, env=env, text=True, timeout=5).strip()

    if not utc_rollover:
        check_login_admission(redis, config["redis"]["key_prefix"])

    def process_start_times():
        ids = [container_id(compose, env, service) for service in ("proxy", "peer", "redis")]
        return subprocess.check_output(["docker", "inspect", "--format", "{{.Id}} {{.State.StartedAt}}", *ids],
                                       timeout=10, text=True)

    before = process_start_times() if utc_rollover else None
    session, me = login("alice", session=ingress_client("192.0.2.30"))
    with session:
        response = session.get(PEER + "/auth/me", timeout=5)
        check("the peer accepts the session issued by the primary",
              response.status_code == 200 and response.json()["principalId"] == me["principalId"])
        response = mutate(session, "/api/echo", me["csrfToken"], data=b"ordinary request", target=PEER)
        check("the peer accepts CSRF issued by the primary", response.status_code == 200)
        resource = check_storage_quota(session, me, redis, config, utc_rollover=utc_rollover)
        if utc_rollover:
            check("both proxies and Redis remain running across UTC midnight", process_start_times() == before)
            return
        check_rate_bucket(session)
        check_concurrency(session)
        check_rolling_replacement(compose, env, session, me, resource)
        check_forced_recovery(compose, env, session, resource)
        check_refresh_and_logout(session, me)


def check_store_recovery(compose, env):
    session, me = login("bob", session=ingress_client("192.0.2.40"))
    with session, client() as observer:
        csrf = me["csrfToken"]
        original_cookies = session.cookies.copy()
        payload = b"ordinary upload after the shared store returns\n"
        file_id = allocate_file(session, csrf, len(payload))
        other = session.get(PEER + "/auth/me", timeout=4)
        check("both processes recognize the session before the store is stopped",
              other.status_code == 200 and other.json()["principalId"] == me["principalId"])

        def probe(path):
            return [session.get(target + path, timeout=4) for target in (BASE, PEER)]

        def no_ready_replica():
            response = observer.get(EDGE + "/health/ready", timeout=3)
            return response.status_code == 503 and "X-Fixture-Replica" not in response.headers

        def refresh_requests():
            stats = observer.get(IDP_HEALTH, timeout=3)
            stats.raise_for_status()
            return stats.json()["refreshRequests"]

        def store_failure(response):
            return (response.status_code == 503 and response.json()["error"]["code"]
                    in ("store_unavailable", "store_timeout"))

        refresh_count = refresh_requests()
        subprocess.run([*compose, "stop", "redis"], cwd=ROOT, env=env, check=True, timeout=25)
        stopped = time.monotonic()
        liveness = probe("/health/live")
        wait_for(lambda: all(response.status_code == 503 for response in probe("/health/ready")),
                 "both readiness snapshots observe the Redis outage")
        wait_for(no_ready_replica, "the ingress stops routing when both replicas are unready", seconds=6)
        check("the ingress itself returns 503 when there are no ready replicas", True)
        protected = probe("/auth/me")
        check("both processes remain live with readiness down while Redis is unavailable",
              all(response.status_code == 200 for response in liveness))
        check("both processes fail closed for a previously valid session during the outage",
              all(store_failure(response) for response in protected))
        for action in ("logout", "refresh"):
            responses = [mutate(session, f"/auth/{action}", csrf, target=target) for target in (BASE, PEER)]
            check(f"both processes report {action} failure without setting a session cookie",
                  all(store_failure(response) and "Set-Cookie" not in response.headers for response in responses)
                  and session.cookies == original_cookies)
        check("failed refreshes never reach the identity provider", refresh_requests() == refresh_count)
        check("neither process accepts an upload while Redis is down",
              all(store_failure(put(session, file_id, csrf, payload, target=target)) for target in (BASE, PEER)))

        # Keep the store down across reconnect attempts before measuring recovery.
        time.sleep(max(0, 3 - (time.monotonic() - stopped)))
        subprocess.run([*compose, "up", "--no-deps", "--no-build", "-d", "--wait",
                        "--wait-timeout", "20", "redis"], cwd=ROOT, env=env, check=True, timeout=30)
        start = time.monotonic()
        wait_for(lambda: all(response.status_code == 200 for response in probe("/health/ready")),
                 "both readiness probes recover", seconds=12)
        check("both readiness probes recover after Redis restarts", True,
              f"{time.monotonic() - start:.2f}s after Redis became healthy")
        check("both processes resume authentication using the persisted Redis session",
              all(response.status_code == 200 and response.json()["principalId"] == me["principalId"]
                  for response in probe("/auth/me")))
        record = session.get(f"{BASE}/api/files/{file_id}", timeout=5)
        check("the upload rejected during the outage is still pending after recovery",
              record.status_code == 200 and record.json()["status"] == "pending")
        check("the same ID can be uploaded after recovery and emits its completion",
              put(session, file_id, csrf, payload, target=PEER).status_code == 201
              and wait_ready(session, file_id))
        recovered = session.get(f"{BASE}/storage/files/{file_id}", timeout=5)
        check("the recovered upload is readable through the other proxy",
              recovered.status_code == 200 and recovered.content == payload)

        logout = mutate(session, "/auth/logout", csrf, target=PEER)
        check("a successful logout after recovery clears the browser cookie",
              logout.status_code == 204 and "Max-Age=0" in logout.headers.get("Set-Cookie", "")
              and "__Host-session" not in session.cookies)
        with ingress_client("192.0.2.40") as original:
            original.cookies.update(original_cookies)
            check("both processes reject the previous session after the successful logout",
                  all(original.get(target + "/auth/me", timeout=5).status_code == 401
                      for target in (BASE, PEER)))


def session_kid(browser):
    encoded = browser.cookies["__Host-session"].split(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))["kid"]


def check_session_signing_rotation(compose, env, directory):
    config_files = {"proxy": directory / "primary.toml", "peer": directory / "peer.toml"}
    config = {service: file.read_text() for service, file in config_files.items()}
    targets = {"proxy": BASE, "peer": PEER}
    redis_id = container_id(compose, env, "redis")
    encryption_setting = 'refresh_encryption_key_env = "REFRESH_ENCRYPTION_KEY"\n'

    def with_verifier(settings, kid, variable):
        previous = f'\n[auth.session.previous_signing_keys]\n{kid} = "{variable}"\n'
        return replace_setting(settings, encryption_setting, encryption_setting + previous)

    def v2_signer(settings):
        return replace_setting(settings, 'signing_key_id = "v1"\nsigning_key_env = "SESSION_SIGNING_KEY"',
                               f'signing_key_id = "v2"\nsigning_key_env = "{NEXT_SIGNING_KEY}"')

    def replace(service, settings, phase):
        survivor = "peer" if service == "proxy" else "proxy"
        before, survivor_id = container_id(compose, env, service), container_id(compose, env, survivor)
        config_files[service].write_text(settings)
        subprocess.run([*compose, "up", "--no-deps", "--no-build", "--force-recreate", "-d", service],
                       cwd=ROOT, env=env, check=True, timeout=35)
        wait_for_proxy(targets[service])
        after = container_id(compose, env, service)
        check(f"{service} replaces its container during {phase} without replacing the peer or Redis",
              bool(after and before and survivor_id and redis_id) and after != before
              and container_id(compose, env, survivor) == survivor_id
              and container_id(compose, env, "redis") == redis_id)

    current, me = login("alice", session=ingress_client("192.0.2.60"))
    with current, ingress_client("192.0.2.60") as previous:
        principal = me["principalId"]
        previous.cookies.update(current.cookies)

        def accepts(browser, target):
            response = browser.get(target + "/auth/me", timeout=5)
            return response.status_code == 200 and response.json()["principalId"] == principal

        check("the original browser receives a v1 session", session_kid(previous) == "v1")
        for service in targets:
            replace(service, with_verifier(config[service], "v2", NEXT_SIGNING_KEY), "verifier preparation")
            check("the v1 session still works on both proxies while v2 verification is distributed",
                  all(accepts(previous, target) for target in targets.values()))

        replace("proxy", with_verifier(v2_signer(config["proxy"]), "v1", "SESSION_SIGNING_KEY"), "signer switch")
        renewed = mutate(current, "/auth/refresh", me["csrfToken"])
        check("the v2 signer renews the existing session with a v2 cookie",
              renewed.status_code == 204 and session_kid(current) == "v2")
        check("both proxies accept both cookies while signing with different keys",
              all(accepts(browser, target) for browser in (previous, current) for target in targets.values()))

        replace("peer", with_verifier(v2_signer(config["peer"]), "v1", "SESSION_SIGNING_KEY"), "signer switch")
        check("both proxies retain the previous key after switching their signer to v2",
              all(accepts(browser, target) for browser in (previous, current) for target in targets.values()))

        for service, target in targets.items():
            check(f"the v1 cookie works on {service} before its verifier is removed", accepts(previous, target))
            replace(service, v2_signer(config[service]), "old verifier removal")
            refused = previous.get(target + "/auth/me", timeout=5)
            check(f"{service} rejects the v1 cookie after its verifier is removed",
                  refused.status_code == 401 and refused.json()["error"]["code"] == "session_invalid")
            check("the v2 session continues on both proxies during old verifier removal",
                  all(accepts(current, endpoint) for endpoint in targets.values()))


def check_session_namespace_cutover(compose, env, directory):
    targets = (BASE, PEER)
    paths = (directory / "primary.toml", directory / "peer.toml")
    redis_id = container_id(compose, env, "redis")
    storage = b"file retained across the session namespace cutover\n"
    with ingress_client("192.0.2.80") as original, ingress_client("192.0.2.81") as fresh:
        _, identity = login("bob", session=original)
        check("both proxies accept the original session before the namespace cutover",
              all(original.get(target + "/auth/me", timeout=5).status_code == 200 for target in targets))
        file_id = allocate_file(original, identity["csrfToken"], len(storage))
        check("the application retains a ready file from before the namespace cutover",
              put(original, file_id, identity["csrfToken"], storage, target=PEER).status_code == 201
              and wait_ready(original, file_id))

        # Both readers must leave the old namespace before accepting public traffic.
        subprocess.run([*compose, "stop", "proxy", "peer"], cwd=ROOT, env=env, check=True, timeout=40)
        wait_for(lambda: fresh.get(EDGE + "/health/ready", timeout=3).status_code == 503,
                 "the ingress withdraws both older-namespace replicas", seconds=6)
        for path in paths:
            settings = path.read_text()
            old_prefix = tomllib.loads(settings)["redis"]["key_prefix"]
            path.write_text(replace_setting(settings, f"key_prefix = {json.dumps(old_prefix)}",
                                            f"key_prefix = {json.dumps(old_prefix + ':recovered')}"))
        subprocess.run([*compose, "up", "--no-deps", "--no-build", "--force-recreate", "-d", "proxy", "peer"],
                       cwd=ROOT, env=env, check=True, timeout=40)
        for target in (*targets, EDGE):
            wait_for_proxy(target)
        check("the same Redis container stays in place across the namespace cutover",
              bool(redis_id) and container_id(compose, env, "redis") == redis_id)

        for action in ("/auth/me", "/auth/refresh"):
            if action == "/auth/me":
                refused = [original.get(target + action, timeout=5) for target in (*targets, EDGE)]
            else:
                refused = [mutate(original, action, identity["csrfToken"], target=target) for target in targets]
            check(f"the new session namespace rejects {action} with the prior session",
                  all(response.status_code == 401
                      and response.json()["error"]["code"] == "session_invalid"
                      and "Set-Cookie" not in response.headers for response in refused))

        _, renewed = login("bob", session=fresh)
        check("a fresh login keeps the application principal and works on both proxies",
              renewed["principalId"] == identity["principalId"]
              and all(fresh.get(target + "/auth/me", timeout=5).status_code == 200 for target in targets))
        downloaded = fresh.get(EDGE + f"/storage/files/{file_id}", timeout=5)
        check("a fresh session can download the exact file saved before the namespace cutover",
              downloaded.status_code == 200 and downloaded.content == storage)


def run(provider, reuse_images, proxy_image, redis_tls, *, utc_rollover=False):
    subprocess.run([sys.executable, str(ROOT / "scripts/setup.py")], cwd=ROOT, check=True, timeout=60)
    local = ROOT / ".local"
    env = fixture_environment(provider)
    env[NEXT_SIGNING_KEY] = base64.b64encode(secrets.token_bytes(32)).decode()
    with TemporaryDirectory(prefix="replicas-", dir=local) as scratch:
        directory = Path(scratch)
        override = compose_override(directory, provider, proxy_image)
        config = tomllib.loads((directory / "primary.toml").read_text())
        compose = ["docker", "compose", "--project-name", f"bap-{directory.name}",
                   "--env-file", ".local/demo.env", "-f", "compose.yaml",
                   "-f", str(override), "--profile", provider]
        try:
            if not reuse_images:
                services = ["idp"] if proxy_image else ["proxy", "idp"]
                if provider == "s3":
                    services.append("minio")
                subprocess.run([*compose, "build", *services], cwd=ROOT, env=env,
                               check=True, timeout=1500)
            if redis_tls:
                transport, trust, wrong_host = redis_tls_overrides(directory)
                compose += ["-f", str(transport)]
                check_redis_tls_startup(compose, env, trust, wrong_host)
                compose += ["-f", str(trust)]
            subprocess.run([*compose, "up", "--no-build", "-d", "--wait", "--wait-timeout", "100"],
                           cwd=ROOT, env=env, check=True, timeout=150)
            wait_for_proxy(BASE)
            wait_for_proxy(PEER)
            exercise(compose, env, config, redis_tls, utc_rollover=utc_rollover)
            if not utc_rollover:
                check_store_recovery(compose, env)
                check_session_signing_rotation(compose, env, directory)
                check_session_namespace_cutover(compose, env, directory)
        finally:
            subprocess.run([*compose, "down", "--volumes", "--remove-orphans"], cwd=ROOT, env=env,
                           check=True, timeout=90)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("azure", "s3"), default="azure")
    parser.add_argument("--reuse-images", action="store_true", help="Use images from the selected demo build")
    parser.add_argument("--proxy-image", help="Use this built image for both proxies")
    parser.add_argument("--redis-tls", action="store_true", help="Use the TLS-only local Redis fixture")
    parser.add_argument("--utc-rollover", action="store_true", help="Run the shared quota check at live UTC midnight")
    args = parser.parse_args()
    try:
        run(args.provider, args.reuse_images, args.proxy_image, args.redis_tls, utc_rollover=args.utc_rollover)
    except AssertionError as exc:
        print(f"Replica check failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"Replica suite failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
    finally:
        passed = sum(row["passed"] for row in checks)
        print(f"Replica integration: {passed}/{len(checks)} completed checks passed")
