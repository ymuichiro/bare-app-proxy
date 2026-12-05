#!/usr/bin/env python3
"""Check resource retention across repeated requests on a local Compose proxy."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
import subprocess
import time

from smoke import BASE, ROOT, allocate_file, check, client, expect_continue, login, put, wait_ready


WORKERS = 2
WINDOWS = 4
CYCLES = 50
CYCLE_SECONDS = 0.20
SETTLE_SECONDS = 1
MAX_RSS_GROWTH_KIB = 8 * 1024
MAX_FD_GROWTH = 4
MAX_THREAD_GROWTH = 2
MAX_REDIS_CLIENT_GROWTH = 1
PAYLOAD = bytes(range(256)) * 16


@dataclass
class Resources:
    rss_kib: int
    fds: int
    threads: int
    redis_clients: int


def snapshot(compose, proxy):
    command = """set -eu
test -r /proc/1/fd
awk '/^VmRSS:|^Threads:/ {print $2}' /proc/1/status
set -- /proc/1/fd/*
test "$#" -gt 2
printf '%s\n' "$#"
"""
    fields = subprocess.check_output(["docker", "exec", proxy, "sh", "-c", command], text=True, timeout=10)
    rss, threads, fds = (int(value) for value in fields.split())
    redis = subprocess.check_output(
        [*compose, "exec", "-T", "redis", "sh", "-c", 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw INFO clients'],
        cwd=ROOT, text=True, timeout=10,
    )
    match = re.search(r"^connected_clients:(\d+)$", redis, re.MULTILINE)
    if not match or int(match[1]) < 2:
        raise ValueError("Redis did not report the probe and a gateway connection")
    return Resources(rss, fds, threads, int(match[1]) - 1)


def check_status(response, expected, label):
    if response.status_code != expected:
        raise AssertionError(f"{label} returned {response.status_code}, expected {expected}")


def exercise_window(cookies, principal, csrf, seed_id):
    resource = f"{BASE}/storage/files/{seed_id}"
    with client() as anonymous, client() as session:
        session.cookies.update(cookies)
        check_status(anonymous.get(BASE + "/api/echo", timeout=5), 401, "anonymous API")
        check_status(session.head(BASE + "/static/fixture-absent.bin", timeout=5), 404, "missing asset")
        pending_id = allocate_file(session, csrf, len(PAYLOAD))
        with expect_continue(session, csrf, "PUT", f"/storage/files/{pending_id}", len(PAYLOAD),
                             content_type="application/octet-stream") as connection:
            connection.send(PAYLOAD[:64])
        record = session.get(f"{BASE}/api/files/{pending_id}", timeout=5)
        check("the cancelled soak upload remains pending",
              record.status_code == 200 and record.json()["status"] == "pending")

        for cycle in range(CYCLES):
            started = time.monotonic()
            echo = session.get(BASE + "/api/echo", params={"soak": cycle}, timeout=5)
            check_status(echo, 200, "authenticated API")
            data = echo.json()
            if data["principalId"] != principal or data["query"] != {"soak": str(cycle)}:
                raise AssertionError("the authenticated soak API changed the principal or query")
            check_status(session.head(BASE + "/static/index.html", timeout=5), 200, "static HEAD")
            head = session.head(resource, timeout=5)
            check_status(head, 200, "storage HEAD")
            if head.headers.get("Content-Length") != str(len(PAYLOAD)):
                raise AssertionError("the soak storage HEAD changed the object length")
            if cycle % 10 == 0:
                partial = session.get(resource, headers={"Range": "bytes=0-63"}, timeout=5)
                check_status(partial, 206, "storage range read")
                if partial.content != PAYLOAD[:64]:
                    raise AssertionError("the soak storage range returned unexpected bytes")
            time.sleep(max(0, CYCLE_SECONDS - (time.monotonic() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("azure", "s3"))
    parser.add_argument("--project-name", required=True)
    args = parser.parse_args()
    compose = ["docker", "compose", "--project-name", args.project_name, "--env-file", ".local/demo.env",
               "--profile", args.provider]
    proxy = subprocess.check_output([*compose, "ps", "-q", "proxy"], cwd=ROOT, text=True, timeout=10).strip()
    check("one proxy is running in the local Compose project", bool(re.fullmatch(r"[0-9a-f]{64}", proxy)))
    published = subprocess.check_output([*compose, "port", "network", "9443"], cwd=ROOT, text=True, timeout=10)
    check("the selected local Compose project owns the test listener", published.strip() == "127.0.0.1:9443")
    state = ["docker", "inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}}", proxy]
    before = subprocess.check_output(state, text=True, timeout=10)
    with client() as session, ThreadPoolExecutor(max_workers=WORKERS) as workers:
        _, me = login("alice", session=session)
        csrf = me["csrfToken"]
        seed_id = allocate_file(session, csrf, len(PAYLOAD))
        check("the soak seed is committed and ready",
              put(session, seed_id, csrf, PAYLOAD).status_code == 201 and wait_ready(session, seed_id))
        samples = []
        for window in range(WINDOWS + 1):
            jobs = [workers.submit(exercise_window, session.cookies, me["principalId"], csrf, seed_id)
                    for _ in range(WORKERS)]
            for job in jobs:
                job.result()
            time.sleep(SETTLE_SECONDS)
            current = snapshot(compose, proxy)
            samples.append(current)
            label = f"window {window}" if window else "warm-up"
            print(f"{label}: RSS {current.rss_kib} KiB, FD {current.fds}, threads {current.threads}, "
                  f"Redis clients {current.redis_clients}")

    baseline = samples[0]
    check("post-window RSS stays close to warm-up",
          max(sample.rss_kib for sample in samples) - baseline.rss_kib <= MAX_RSS_GROWTH_KIB)
    check("post-window file descriptors stay close to warm-up",
          max(sample.fds for sample in samples) - baseline.fds <= MAX_FD_GROWTH)
    check("post-window threads stay close to warm-up",
          max(sample.threads for sample in samples) - baseline.threads <= MAX_THREAD_GROWTH)
    check("post-window Redis clients stay close to warm-up",
          max(sample.redis_clients for sample in samples) - baseline.redis_clients <= MAX_REDIS_CLIENT_GROWTH)
    check("the original proxy process serves all soak windows",
          subprocess.check_output(state, text=True, timeout=10) == before)
    print(f"Completed {WORKERS * (WINDOWS + 1) * CYCLES} request cycles, including warm-up.")


if __name__ == "__main__":
    main()
