#!/usr/bin/env python3
"""Check storage streaming and admission on a disposable local Compose proxy."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import itertools
import re
import subprocess
from threading import Barrier
import time
import tomllib

from smoke import (
    BASE, MAX_PEAK_GROWTH_KIB, ROOT, allocate_file, check, client, expect_continue, login, peak_rss_kib, put, wait_ready,
)


MIB = 1024 * 1024
CHUNK_SIZE = 64 * 1024
BYTES_PER_SECOND = 8 * MIB


def check_transfers(proxy, session, csrf, size, *, baseline, uploads=(), downloads=(), on_overlap=None):
    label = f"{size // MIB} MiB ({len(uploads)} PUT, {len(downloads)} GET)"
    chunks = size // CHUNK_SIZE
    joined = Barrier(len(uploads) + len(downloads), action=on_overlap, timeout=10)

    def upload(entry):
        file_id, pattern = entry
        block = bytes([pattern]) * CHUNK_SIZE
        with expect_continue(session, csrf, "PUT", f"/storage/files/{file_id}", size,
                             content_type="application/octet-stream") as connection:
            connection.send(block)
            joined.wait()
            for _ in range(chunks - 1):
                time.sleep(CHUNK_SIZE / BYTES_PER_SECOND)
                connection.send(block)
            response = connection.getresponse()
            response.read()
            check(f"{label} streamed upload succeeds", response.status == 201)

    def download(entry):
        file_id, pattern = entry
        block = bytes([pattern]) * CHUNK_SIZE
        expected = hashlib.sha256()
        for _ in range(chunks):
            expected.update(block)
        digest = hashlib.sha256()
        count = 0
        with client() as reader:
            reader.cookies.update(session.cookies)
            with reader.get(f"{BASE}/storage/files/{file_id}", stream=True, timeout=10) as response:
                check(f"{label} download starts with the expected length",
                      response.status_code == 200 and int(response.headers["Content-Length"]) == size)
                body = response.iter_content(chunk_size=CHUNK_SIZE)
                first = next(body)
                joined.wait()
                for chunk in itertools.chain((first,), body):
                    count += len(chunk)
                    digest.update(chunk)
                    time.sleep(len(chunk) / BYTES_PER_SECOND)
        check(f"{label} streamed download preserves bytes", count == size and digest.digest() == expected.digest())

    with ThreadPoolExecutor(max_workers=joined.parties) as executor:
        tasks = [executor.submit(upload, entry) for entry in uploads]
        tasks.extend(executor.submit(download, entry) for entry in downloads)
        for task in tasks:
            task.result()
    for file_id, _ in uploads:
        check(f"{label} upload emits completion", wait_ready(session, file_id))
    peak = peak_rss_kib(proxy)
    print(f"{label} peak RSS {peak / 1024:.1f} MiB")
    if baseline is not None:
        check(f"{label} stays within the peak RSS growth budget",
              peak <= baseline + MAX_PEAK_GROWTH_KIB,
              f"baseline {baseline} KiB, peak {peak} KiB")
    return peak


def check_pair(proxy, session, csrf, size, baseline):
    files = [(allocate_file(session, csrf, size), pattern) for pattern in (17, 31)]
    check_transfers(proxy, session, csrf, size, baseline=baseline, uploads=files)
    peak = check_transfers(proxy, session, csrf, size, baseline=baseline, downloads=files)
    return files, peak


def memory_stats(proxy):
    limit, swap, peak, *events = subprocess.check_output([
        "docker", "exec", proxy, "cat", "/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.swap.max",
        "/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory.events",
    ], text=True, timeout=10).splitlines()
    counts = {name: int(count) for name, count in (event.split() for event in events)}
    return limit, swap, int(peak), counts


def cpu_stats(proxy):
    limit, *events = subprocess.check_output([
        "docker", "exec", proxy, "cat", "/sys/fs/cgroup/cpu.max", "/sys/fs/cgroup/cpu.stat",
    ], text=True, timeout=10).splitlines()
    quota, period = limit.split()
    counts = {name: int(count) for name, count in (event.split() for event in events)}
    return quota, int(period), counts


def proxy_state(proxy):
    return subprocess.check_output([
        "docker", "inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}} {{.State.OOMKilled}}", proxy,
    ], text=True, timeout=10).split()


def check_proxy_ready(label):
    with client() as observer:
        check(label, observer.get(BASE + "/health/ready", timeout=4).status_code == 200)


def storage_busy(response):
    return response.status_code == 503 and response.json()["error"]["code"] == "storage_busy"


def check_storage_slots(session, csrf, slots):
    payload = b"ordinary fixture data\n" * 4096
    file_ids = [allocate_file(session, csrf, len(payload)) for _ in range(slots + 1)]
    held, extra = file_ids[:-1], file_ids[-1]
    path = f"/storage/files/{extra}"
    with ExitStack() as stack:
        connections = [stack.enter_context(expect_continue(
            session, csrf, "PUT", f"/storage/files/{file_id}", len(payload),
            content_type="application/octet-stream",
        )) for file_id in held]
        for connection in connections:
            connection.send(payload[:CHUNK_SIZE])

        started = time.monotonic()
        refused = put(session, extra, csrf, payload)
        check("an extra upload receives storage_busy and Retry-After immediately",
              storage_busy(refused) and refused.headers.get("Retry-After") == "1"
              and time.monotonic() - started < 2)

        connections[0].close()
        started = time.monotonic()
        time.sleep(int(refused.headers["Retry-After"]))
        resumed = put(session, extra, csrf, payload)
        check("one cancelled upload frees a slot while other uploads are in flight",
              resumed.status_code == 201 and time.monotonic() - started < 2)
        for connection in connections[1:]:
            connection.send(payload[CHUNK_SIZE:])
            response = connection.getresponse()
            response.read()
            check("an upload on another slot completes after recovery", response.status == 201)

    cancelled = session.get(f"{BASE}/api/files/{held[0]}", timeout=10)
    check("the cancelled upload remains pending", cancelled.status_code == 200
          and cancelled.json()["status"] == "pending")
    check("the upload admitted after recovery emits completion", wait_ready(session, extra))
    stored = session.get(BASE + path, timeout=10)
    check("the upload admitted after recovery preserves bytes", stored.status_code == 200
          and stored.content == payload)


def check_storage_outage(compose, proxy, provider, config, session, me):
    csrf = me["csrfToken"]
    payload = b"ordinary fixture data before a storage restart\n"
    seed = allocate_file(session, csrf, len(payload))
    check("a seed object is stored before the outage",
          put(session, seed, csrf, payload).status_code == 201 and wait_ready(session, seed))
    pending = allocate_file(session, csrf, len(payload))
    prefix = config["redis"]["key_prefix"]
    namespace = config["storage"]["namespace"]
    quota_key = f'{prefix}:daily:{namespace}:{me["principalId"]}:upload'

    def usage():
        command = 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw "$@"'
        values = subprocess.check_output(
            [*compose, "exec", "-T", "redis", "sh", "-c", command, "redis-cli", "HMGET", quota_key, "day", "count"],
            cwd=ROOT, text=True, timeout=5,
        )
        return tuple(map(int, values.splitlines()))

    inspect = ["docker", "inspect", "--format", "{{.State.StartedAt}}", proxy]
    started = subprocess.check_output(inspect, text=True, timeout=10)
    service = "azurite" if provider == "azure" else "minio"
    day, count = usage()
    try:
        subprocess.run([*compose, "stop", "--timeout", "5", service], cwd=ROOT, check=True, timeout=20)
        for _ in range(config["storage"]["max_in_flight"]):
            failed = put(session, pending, csrf, payload)
            check("an admitted upload returns upstream_failed when the provider is stopped",
                  failed.status_code == 502 and failed.json()["error"]["code"] == "upstream_failed")
            new_day, new_count = usage()
            check("the failed transfer charges the daily allowance once",
                  new_count == (count + 1 if new_day == day else 1))
            day, count = new_day, new_count
        record = session.get(f"{BASE}/api/files/{pending}", timeout=10)
        check("the failed uploads leave the file pending", record.status_code == 200
              and record.json()["status"] == "pending")
    finally:
        subprocess.run([*compose, "start", service], cwd=ROOT, check=True, timeout=20)

    seed_path = f"{BASE}/storage/files/{seed}"
    deadline = time.monotonic() + 15
    head = session.head(seed_path, timeout=4)
    while head.status_code in (502, 504) and time.monotonic() < deadline:
        time.sleep(0.25)
        head = session.head(seed_path, timeout=4)
    check("the seed object is available after the provider restarts",
          head.status_code == 200 and int(head.headers["Content-Length"]) == len(payload))
    check("the pending upload succeeds after recovery",
          put(session, pending, csrf, payload).status_code == 201 and wait_ready(session, pending))
    recovered = session.get(f"{BASE}/storage/files/{pending}", timeout=10)
    check("the recovered upload preserves bytes", recovered.status_code == 200 and recovered.content == payload)
    check("the same proxy process handles the outage and recovery",
          subprocess.check_output(inspect, text=True, timeout=10) == started)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("azure", "s3"))
    parser.add_argument("--project-name", required=True)
    parser.add_argument("--storage-outage", action="store_true", help="stop and restart this project's local emulator")
    parser.add_argument("--memory-limit-mib", type=int,
                        help="verify the proxy's cgroup v2 hard limit and test four concurrent transfers without swap")
    parser.add_argument("--cpu-limit-millicores", type=int,
                        help="verify the cgroup v2 CPU limit and observe throttling during concurrent transfers")
    args = parser.parse_args()
    if args.memory_limit_mib is not None and args.memory_limit_mib <= 0:
        parser.error("--memory-limit-mib must be positive")
    if args.cpu_limit_millicores is not None and args.cpu_limit_millicores <= 0:
        parser.error("--cpu-limit-millicores must be positive")
    compose = ["docker", "compose", "--project-name", args.project_name, "--env-file", ".local/demo.env",
               "--profile", args.provider]
    proxy = subprocess.check_output(
        [*compose, "ps", "-q", "proxy"], cwd=ROOT, text=True, timeout=10,
    ).strip()
    check("a single local Compose proxy is running", bool(re.fullmatch(r"[0-9a-f]{64}", proxy)))
    listener = subprocess.check_output(
        [*compose, "port", "network", "9443"], cwd=ROOT, text=True, timeout=10,
    ).strip()
    check("the selected Compose project owns the local test listener", listener == "127.0.0.1:9443")
    memory_limit = args.memory_limit_mib
    cpu_limit = args.cpu_limit_millicores
    limited = memory_limit is not None or cpu_limit is not None
    if memory_limit is not None:
        limit, swap, _, _ = memory_stats(proxy)
        check("cgroup v2 applies the requested hard memory limit with no swap",
              limit == str(memory_limit * MIB) and swap == "0", f"memory.max={limit}, memory.swap.max={swap}")
    if cpu_limit is not None:
        quota, period, cpu_before = cpu_stats(proxy)
        check("cgroup v2 applies the requested hard CPU limit",
              quota != "max" and int(quota) * 1000 == cpu_limit * period, f"cpu.max={quota} {period}")
    if limited:
        process_start = proxy_state(proxy)
    with (ROOT / f"config/demo.{args.provider}.toml").open("rb") as source:
        config = tomllib.load(source)
    with client() as session:
        _, me = login("alice", session=session)
        csrf = me["csrfToken"]
        _, baseline = check_pair(proxy, session, csrf, MIB, baseline=None)
        size = 50 * MIB
        existing, _ = check_pair(proxy, session, csrf, size, baseline)
        if limited:
            new_files = [(allocate_file(session, csrf, size), pattern) for pattern in (59, 97)]
            def ready_during_transfers():
                check_proxy_ready("readiness stays healthy while four transfers are in flight")

            check_transfers(proxy, session, csrf, size, baseline=baseline, uploads=new_files, downloads=existing,
                            on_overlap=ready_during_transfers if cpu_limit is not None else None)
            check_transfers(proxy, session, csrf, size, baseline=baseline, downloads=new_files)
        check_storage_slots(session, csrf, config["storage"]["max_in_flight"])
        if args.storage_outage:
            check_storage_outage(compose, proxy, args.provider, config, session, me)
    if memory_limit is not None:
        _, _, peak, events = memory_stats(proxy)
        limits = {key: events[key] for key in ("max", "oom", "oom_kill")}
        print(f"cgroup v2 peak memory {peak / MIB:.1f} MiB of {memory_limit} MiB; events {limits}")
        check("the cgroup stays below its limit without memory pressure or OOM",
              0 < peak < memory_limit * MIB and all(count == 0 for count in limits.values()), str(limits))
    if cpu_limit is not None:
        _, _, cpu_after = cpu_stats(proxy)
        throttled_periods = cpu_after["nr_throttled"] - cpu_before["nr_throttled"]
        throttled_usec = cpu_after["throttled_usec"] - cpu_before["throttled_usec"]
        print(f"cgroup v2 recorded {throttled_periods} throttled periods and {throttled_usec} throttle microseconds")
        check("the capped workload encounters real CPU throttling", throttled_periods > 0 and throttled_usec > 0)
        check_proxy_ready("readiness is healthy after the CPU-throttled workload")
    if limited:
        check("the same proxy process completes the capped workload without an OOM kill",
              proxy_state(proxy) == process_start and process_start[-1] == "false")


if __name__ == "__main__":
    main()
