#!/usr/bin/env python3
"""Exercise --check-config in a separate process using only offline fixtures."""

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
TEMPORARY_S3_TOKEN = "fixture-temporary-session-token"


def key(byte, length=32):
    return base64.b64encode(bytes([byte]) * length).decode()


SECRETS = {
    "SESSION_SIGNING_KEY": key(1),
    "PEER_SIGNING_KEY": key(6),
    "NEXT_SIGNING_KEY": key(7),
    "PEER_CSRF_SECRET": key(8),
    "PEER_REFRESH_KEY": key(9),
    "REFRESH_ENCRYPTION_KEY": key(2),
    "CSRF_SECRET": key(3),
    "AZURE_STORAGE_KEY": key(4),
    "BACKEND_SERVICE_SECRET": "fixture-backend-secret-" * 2,
    "HOOK_SERVICE_SECRET": "fixture-hook-secret-" * 2,
    "OIDC_CLIENT_SECRET": "fixture-oidc-secret",
    "AWS_SECRET_ACCESS_KEY": "fixture-s3-secret-" * 2,
}
ENV = {
    **SECRETS,
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "OIDC_ISSUER": "https://idp.example.invalid",
    "OIDC_CLIENT_ID": "fixture-client",
    "AZURE_STORAGE_ACCOUNT": "devstoreaccount1",
    "AZURE_STORAGE_ENDPOINT": "http://127.0.0.1:10000/devstoreaccount1",
    "S3_BUCKET": "user-files",
    "S3_ENDPOINT": "http://127.0.0.1:9001",
    "AWS_ACCESS_KEY_ID": "fixtureuser",
}


def replace(doc, old, new):
    if old not in doc:
        raise ValueError(f"example config no longer contains {old!r}")
    return doc.replace(old, new, 1)


def run_suite(binary, tmp):
    static_root = tmp / "public"
    static_root.mkdir()
    (static_root / "index.html").write_text("<!doctype html><title>Fixture</title>")
    empty_root = tmp / "empty"
    empty_root.mkdir()
    linked_root = tmp / "linked"
    linked_root.mkdir()
    (linked_root / "index.html").symlink_to(static_root / "index.html")
    for prefix in ("", "peer-"):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", tmp / f"{prefix}key.pem", "-out", tmp / f"{prefix}cert.pem",
             "-days", "1", "-subj", "/CN=bap-config-fixture"],
            check=True, capture_output=True, timeout=20,
        )
    subprocess.run(
        ["openssl", "pkcs8", "-topk8", "-in", tmp / "key.pem", "-out", tmp / "encrypted.pem",
         "-passout", "pass:fixture-passphrase"],
        check=True, capture_output=True, timeout=20,
    )
    (tmp / "bad-secret-marker.pem").write_text("bad-secret-marker\n")
    configs = {}
    for name in ("demo.azure", "demo.s3", "production.example"):
        doc = (ROOT / "config" / f"{name}.toml").read_text()
        for original, path in (
            ("/app/public", static_root),
            ("/run/bap/tls/cert.pem", tmp / "cert.pem"),
            ("/run/bap/tls/key.pem", tmp / "key.pem"),
        ):
            doc = doc.replace(json.dumps(original), json.dumps(str(path)))
        configs[name] = doc
    azure, s3, prod = configs.values()
    prod_s3 = replace(prod, 'provider = "azure"', 'provider = "s3"')
    report = []

    def check(case, name, doc=azure, *, valid=False, env_changes=None, diagnostic=None, peers=(), startup=False):
        path = tmp / "config.toml"
        path.write_text(doc)
        child_env = {"PATH": os.defpath, **ENV}
        for variable, value in (env_changes or {}).items():
            if value is None:
                child_env.pop(variable, None)
            else:
                child_env[variable] = value
        command = [binary, "--config", path]
        for index, peer in enumerate(peers):
            peer_path = tmp / f"peer-{index}.toml"
            peer_path.write_text(peer)
            command.extend(["--check-session-peer", peer_path])
        if not peers and not startup:
            command.append("--check-config")
        result = subprocess.run(
            command,
            env=child_env, capture_output=True, text=True, timeout=6, stdin=subprocess.DEVNULL,
        )
        output = result.stdout + result.stderr
        hides_secrets = all(secret not in output
                            for secret in (*SECRETS.values(), TEMPORARY_S3_TOKEN, "bad-secret-marker"))
        has_diagnostic = diagnostic is None or diagnostic in output
        rejection_events = output.splitlines().count('{"event":"configuration_rejected"}')
        passed = (
            (result.returncode == 0 if valid else result.returncode > 0)
            and hides_secrets
            and has_diagnostic
            and rejection_events == int(not valid)
        )
        report.append({
            "case": case, "name": name, "passed": passed, "exit_code": result.returncode,
            "expected_valid": valid, "secrets_absent": hides_secrets,
            "expected_diagnostic_found": has_diagnostic,
            "configuration_rejected_events": rejection_events,
        })
        print(f"{'PASS' if passed else 'FAIL'} {case} {name}")

    for name, doc in configs.items():
        check("CFG-001", name, doc, valid=True, diagnostic="network dependencies not contacted")
    check("CFG-001", "production S3 uses its default HTTPS endpoint", prod_s3, valid=True,
          env_changes={"AZURE_STORAGE_ACCOUNT": None, "AZURE_STORAGE_KEY": None},
          diagnostic="network dependencies not contacted")
    check("CFG-001", "production S3 with a temporary credential", prod_s3, valid=True,
          env_changes={"AWS_SESSION_TOKEN": TEMPORARY_S3_TOKEN})
    check("CFG-001", "Redis TLS URL", prod, valid=True,
          env_changes={"REDIS_URL": "rediss://redis.example.invalid:6380/0"})
    check("CFG-001", "Redis nondefault database and RESP3", prod, valid=True,
          env_changes={"REDIS_URL": "redis://redis.example.invalid:6380/2?protocol=resp3"})
    for name, url in (
        ("missing hostname", "redis:///0"),
        ("nonnumeric database", "redis://:bad-secret-marker@redis.example.invalid/not-a-db"),
        ("invalid RESP protocol", "rediss://redis.example.invalid/0?protocol=bad-secret-marker"),
        ("invalid password encoding", "rediss://:bad-secret-marker%FF@redis.example.invalid/0"),
    ):
        check("CFG-003", f"Redis URL with {name}", prod, env_changes={"REDIS_URL": url},
              diagnostic="invalid Redis connection settings")
    for scheme in ("redis", "rediss"):
        check("CFG-003", f"{scheme} URL with a fragment",
              env_changes={"REDIS_URL": f"{scheme}://:bad-secret-marker@127.0.0.1:1/0#fixture"},
              diagnostic="Redis URL fragments are unsupported")
    for name, old, new in (
        ("malformed TOML", "[server]", "[server"),
        ("duplicate TOML key", "config_version = 1", "config_version = 1\nconfig_version = 1"),
        ("required setting missing", 'listen = "0.0.0.0:9443"\n', ""),
    ):
        check("CFG-002", name, replace(azure, old, new))
    check("CFG-003", "unsupported config version", replace(azure, "config_version = 1", "config_version = 2"),
          diagnostic="unsupported config_version")
    check("CFG-003", "unknown setting", replace(azure, "config_version = 1", "config_version = 1\nundefined_setting = 1"))
    check("CFG-003", "invalid TOML diagnostics omit the line contents",
          replace(azure, "config_version = 1", 'config_version = "bad-secret-marker"'),
          diagnostic="invalid TOML configuration")
    for name, value in (("missing", None), ("empty", ""), ("whitespace", " ")):
        check("CFG-004", f"OIDC credential {name}", env_changes={"OIDC_CLIENT_SECRET": value})
    for name, value in (("invalid Base64", "invalid"), ("31 bytes", key(5, 31)), ("33 bytes", key(5, 33))):
        check("CFG-005", f"signing key {name}", env_changes={"SESSION_SIGNING_KEY": value})
    check("CFG-006", "signing and CSRF share a key",
          env_changes={"CSRF_SECRET": ENV["SESSION_SIGNING_KEY"]}, diagnostic="separate keys")
    previous = replace(
        azure, "[[backends]]", '[auth.session.previous_signing_keys]\nv0 = "TEST_PREVIOUS_KEY"\n\n[[backends]]',
    )
    for name, value in (("CSRF", ENV["CSRF_SECRET"]), ("refresh encryption", ENV["REFRESH_ENCRYPTION_KEY"])):
        check("CFG-006", f"previous signing and {name} share a key", previous,
              env_changes={"TEST_PREVIOUS_KEY": value}, diagnostic="auth secrets must use separate keys")
    check("CFG-006", "peer configuration rejects reuse of a previous signing key", peers=(previous,),
          env_changes={"TEST_PREVIOUS_KEY": ENV["CSRF_SECRET"]}, diagnostic="auth secrets must use separate keys")
    check("CFG-007", "configured previous signing key", previous, valid=True, env_changes={"TEST_PREVIOUS_KEY": key(5)})
    check("CFG-007", "duplicate signing key ID", replace(previous, "v0 =", "v1 ="),
          env_changes={"TEST_PREVIOUS_KEY": key(5)})
    check("CFG-007", "missing previous key", previous)
    peer_alias = replace(azure, 'signing_key_env = "SESSION_SIGNING_KEY"', 'signing_key_env = "PEER_SIGNING_KEY"')
    v1_prepared = replace(
        azure, "[[backends]]", '[auth.session.previous_signing_keys]\nv2 = "NEXT_SIGNING_KEY"\n\n[[backends]]',
    )
    v2 = replace(azure, 'signing_key_id = "v1"\nsigning_key_env = "SESSION_SIGNING_KEY"',
                 'signing_key_id = "v2"\nsigning_key_env = "NEXT_SIGNING_KEY"')
    v2_retaining_v1 = replace(
        v2, "[[backends]]", '[auth.session.previous_signing_keys]\nv1 = "SESSION_SIGNING_KEY"\n\n[[backends]]',
    )
    check("REL-017", "equivalent peer key under a different environment alias", peers=(peer_alias,), valid=True,
          env_changes={"PEER_SIGNING_KEY": ENV["SESSION_SIGNING_KEY"]}, diagnostic="network dependencies not contacted")
    check("REL-017", "same key ID with a different value", peers=(peer_alias,),
          diagnostic="session verification keys do not match")
    check("REL-017", "three configurations signing with either of two shared keys", v1_prepared,
          peers=(v2_retaining_v1, v1_prepared), valid=True, diagnostic="all supplied configurations")
    check("REL-017", "peer unable to verify newly signed sessions", v2_retaining_v1,
          peers=(azure,), diagnostic="session verification keys do not match")
    check("REL-017", "peer unable to verify existing sessions", v1_prepared, peers=(v2,),
          diagnostic="session verification keys do not match")
    wrong_previous = replace(v2_retaining_v1, 'v1 = "SESSION_SIGNING_KEY"', 'v1 = "PEER_SIGNING_KEY"')
    check("REL-017", "the second peer retains the wrong key", v2_retaining_v1,
          peers=(v2_retaining_v1, wrong_previous), diagnostic="session peer configuration 2")
    for name, old, new in (
        ("issuer", 'issuer = "https://localhost:9443"', 'issuer = "https://sessions.example.invalid"'),
        ("audience", 'audience = "bare-app-proxy-session"', 'audience = "other-session-audience"'),
    ):
        check("REL-017", f"peer session {name} differs", peers=(replace(azure, old, new),),
              diagnostic="session issuer or audience does not match")
    check("REL-017", "peer signing key missing from the comparison environment", peers=(peer_alias,),
          env_changes={"PEER_SIGNING_KEY": None}, diagnostic="missing secret environment variable PEER_SIGNING_KEY")
    prefix_peer = replace(azure, 'key_prefix = "bap:demo:v1"', 'key_prefix = "bap:demo:other"')
    check("REL-017", "peer Redis key prefix differs", peers=(prefix_peer,),
          diagnostic="Redis key prefix does not match")
    listener_peer = replace(azure, 'listen = "0.0.0.0:9443"', 'listen = "0.0.0.0:9444"')
    check("REL-017", "distinct listeners with the same session settings", peers=(listener_peer,),
          valid=True, diagnostic="network dependencies not contacted")
    for setting, variable, alias, label, diagnostic in (
        ("csrf_secret_env", "CSRF_SECRET", "PEER_CSRF_SECRET", "CSRF key", "CSRF keys do not match"),
        ("refresh_encryption_key_env", "REFRESH_ENCRYPTION_KEY", "PEER_REFRESH_KEY",
         "refresh encryption key", "refresh encryption keys do not match"),
    ):
        alias_peer = replace(azure, f'{setting} = "{variable}"', f'{setting} = "{alias}"')
        check("REL-017", f"peer {label} value differs", peers=(alias_peer,), diagnostic=diagnostic)
        check("REL-017", f"peer {label} matches under a different environment alias",
              peers=(alias_peer,), valid=True, env_changes={alias: ENV[variable]},
              diagnostic="network dependencies not contacted")
    for value in (
        "https://localhost:9443/", "https://localhost:9443/app",
        "https://localhost:9443?test=x", "https://localhost:9443#app", "http://localhost:9443",
    ):
        check("CFG-008", f"public origin {value}", env_changes={"PUBLIC_ORIGIN": value})
    for value in ("ftp://localhost", "https://fixture@localhost", "https://localhost/?x=y", "https://localhost/#test", "https://"):
        check("CFG-009", f"backend URL {value}", env_changes={"APPLICATION_UPSTREAM": value})
    check("CFG-009", "HTTP issuer in production", prod, env_changes={"OIDC_ISSUER": "http://localhost:9000"})
    check("CFG-010", "backend URL with a path", env_changes={"APPLICATION_UPSTREAM": "https://localhost/upstream"},
          diagnostic="paths are not supported")
    check("CFG-010", "Hook URL outside internal route", env_changes={"STORAGE_AUTH_HOOK_URL": "https://localhost/authorize"},
          diagnostic="hook must use /internal/")
    for address in ("0.0.0.0:0", "[::1]:0"):
        check("CFG-011", f"ephemeral listener {address}",
              replace(azure, 'listen = "0.0.0.0:9443"', f'listen = "{address}"'),
              diagnostic="listen requires a fixed nonzero port")
    check("CFG-011", "TLS certificate without key", replace(azure, f'tls_key = {json.dumps(str(tmp / "key.pem"))}\n', ""),
          diagnostic="must be set together")
    def tls_file(doc, from_name, to_name):
        return replace(doc, json.dumps(str(tmp / from_name)), json.dumps(str(tmp / to_name)))

    invalid_cert = tls_file(azure, "cert.pem", "bad-secret-marker.pem")
    invalid_key = tls_file(azure, "key.pem", "bad-secret-marker.pem")
    encrypted_key = tls_file(azure, "key.pem", "encrypted.pem")
    mismatched_key = tls_file(azure, "key.pem", "peer-key.pem")
    check("CFG-011", "invalid TLS certificate PEM", invalid_cert,
          diagnostic="invalid or unreadable TLS certificate chain")
    check("CFG-011", "invalid TLS private key PEM", invalid_key,
          diagnostic="TLS private key must be unencrypted PEM")
    check("CFG-011", "encrypted TLS private key", encrypted_key,
          diagnostic="TLS private key must be unencrypted PEM")
    for startup in (False, True):
        check("CFG-011", "mismatched TLS key" + (" at startup" if startup else ""), mismatched_key,
              diagnostic="TLS certificate and private key do not match", startup=startup)
    check("CFG-011", "peer configuration with a mismatched TLS key", peers=(mismatched_key,),
          diagnostic="TLS certificate and private key do not match")
    check("CFG-011", "peer configuration with its own TLS pair",
          peers=(tls_file(mismatched_key, "cert.pem", "peer-cert.pem"),), valid=True)
    check("CFG-011", "direct listener without TLS", replace(prod, "trusted_edge = true", "trusted_edge = false"),
          diagnostic="requires TLS")
    check("CFG-011", "direct TLS listener cannot trust a forwarding header",
          replace(azure, "trusted_edge = false", "trusted_edge = false\ntrust_forwarded_for = true"),
          diagnostic="trust_forwarded_for requires trusted_edge")
    check("CFG-011", "existing trusted ingress without forwarding opt-in",
          replace(prod, "trust_forwarded_for = true\n", ""), valid=True)
    check("CFG-011", "HTTP/2 on a plaintext listener", replace(prod, "trusted_edge = true", "http2 = true\ntrusted_edge = true"),
          diagnostic="HTTP/2 requires direct TLS")
    legacy = azure
    for field in (
        "http1_header_timeout_seconds", "http2_handshake_timeout_seconds",
        "http2_header_timeout_seconds", "http2_idle_seconds",
    ):
        legacy = replace(legacy, f"{field} = 4\n", "")
        for value in (0, 4294967296):
            check("CFG-013", f"{field} rejects {value}",
                  replace(azure, f"{field} = 4", f"{field} = {value}"),
                  diagnostic="invalid server timeouts")
    check("CFG-013", "listener timeouts default for existing configs", legacy, valid=True)
    for name, old, new in (
        ("no worker threads", "threads = 2", "threads = 0"),
        ("too many threads", "threads = 2", "threads = 129"),
        ("header limit", "max_header_bytes = 32768", "max_header_bytes = 65537"),
        ("active request limit", "max_active_requests = 256", "max_active_requests = 0"),
        ("body idle timeout", "body_idle_seconds = 30", "body_idle_seconds = 0"),
        ("timeout beyond numeric limit", "body_idle_seconds = 30", "body_idle_seconds = 4294967296"),
        ("session lifetime beyond numeric limit", "absolute_ttl_seconds = 604800", "absolute_ttl_seconds = 4294967296"),
        ("excessive log capacity", "buffer_lines = 4096", "buffer_lines = 100001"),
    ):
        check("CFG-013", name, replace(azure, old, new))
    check("CFG-014", "unknown pool", replace(azure, 'pool = "default"', 'pool = "absent"'))
    check("CFG-014", "duplicate backend", replace(azure, 'id = "streaming"', 'id = "application"'))
    check("CFG-014", "pool size exceeds runtime limits",
          replace(azure, "max_in_flight = 16", "max_in_flight = 9000000000000000000"),
          diagnostic="invalid pool size")
    check("CFG-015", "duplicate prefix", replace(azure, 'path_prefix = "/api/limited/"', 'path_prefix = "/api/"'))
    check("CFG-015", "non-canonical prefix", replace(azure, 'path_prefix = "/api/"', 'path_prefix = "/api"'))
    spa_setting: str = 'spa_prefixes = ["/app/", "/admin/", "/fixture-shell/"]'
    for prefix in ("auth", "storage", "internal", "health", "static"):
        check("CFG-016", f"reserved {prefix} prefix", replace(azure, 'path_prefix = "/api/"', f'path_prefix = "/{prefix}/"'))
    check("CFG-016", "SPA cannot shadow storage routes",
          replace(azure, spa_setting, 'spa_prefixes = ["/storage/"]'))
    check("CFG-016", "static assets cannot shadow health routes",
          replace(azure, 'url_prefix = "/static/"', 'url_prefix = "/health/"'))
    without_api_routes: str = azure.replace('path_prefix = "/api/', 'path_prefix = "/backend/')
    for prefix in ("/api/", "/api/unconfigured/"):
        check("CFG-016", f"SPA cannot use {prefix} without a backend API route",
              replace(without_api_routes, spa_setting, f'spa_prefixes = ["{prefix}"]'),
              diagnostic="invalid SPA prefix")
        check("CFG-016", f"static assets cannot use {prefix} without a backend API route",
              replace(without_api_routes, 'url_prefix = "/static/"', f'url_prefix = "{prefix}"'),
              diagnostic="invalid asset prefix")
    check("CFG-016", "SPA can use admin as its only landing page",
          replace(azure, spa_setting, 'spa_prefixes = ["/admin/"]'), valid=True)
    shell_route: str = 'path_prefix = "/fixture-shell/"'
    for name, replacement in (
        ("public backend route", f"{shell_route}\nauth_required = false"),
        ("WebSocket route", f"{shell_route}\nwebsocket = true"),
        ("narrower backend path", 'path_prefix = "/fixture-shell/settings/"'),
    ):
        check("CFG-016", f"SPA cannot share a {name}",
              replace(azure, shell_route, replacement),
              diagnostic="identical authenticated non-WebSocket backend route")
    for name, old, new in (
        ("queue capacity without wait", "max_wait_ms = 2000", "max_wait_ms = 0"),
        ("queue wait exceeds 30 seconds", "max_wait_ms = 2000", "max_wait_ms = 30001"),
        ("queue capacity too large", "max_queued = 4", "max_queued = 10001"),
    ):
        check("CFG-017", name, replace(azure, old, new))
    check("CFG-018", "WebSocket route is queued", replace(azure, "websocket = true", "websocket = true\nqueue = true"))
    pool_rate: str = "\npool_requests_per_second = 5\npool_burst = 8\n"
    pool_declared: str = replace(azure, '\n[[routes]]\nid = "fixture-shell"',
                                 f'{pool_rate}\n[[routes]]\nid = "fixture-shell"')
    check("CFG-018", "one route declares a shared pool rate for the pool", pool_declared, valid=True)
    check("CFG-018", "matching declarations of the shared pool rate are accepted",
          replace(pool_declared, '\n[[routes]]\nid = "limited"', f'{pool_rate}\n[[routes]]\nid = "limited"'),
          valid=True)
    check("CFG-018", "conflicting rates for two routes in the same pool are rejected",
          replace(pool_declared, '\n[[routes]]\nid = "limited"',
                  f'{pool_rate.replace("= 5", "= 6")}\n[[routes]]\nid = "limited"'),
          diagnostic="conflicting rate settings for the same pool")
    before_storage, storage = azure.split("[storage]", 1)
    check("CFG-019", "storage disabled", before_storage + "[assets]" + storage.split("[assets]", 1)[1], valid=True)
    before_hooks, hooks = azure.split("[storage.hooks]", 1)
    check("CFG-019", "storage with missing Hooks", before_hooks + "[storage.azure]" + hooks.split("[storage.azure]", 1)[1])
    check("CFG-019", "selected provider settings missing", replace(azure, 'provider = "azure"', 'provider = "s3"'))
    check("CFG-020", "invalid Azure key", env_changes={"AZURE_STORAGE_KEY": "notbase64"})
    check("CFG-020", "Azure version with legacy zero-length signing",
          replace(azure, 'api_version = "2023-11-03"', 'api_version = "2014-02-14"'), valid=True)
    for version in ("2023-02-29", "2023-13-01", "2023-1-001"):
        check("CFG-020", f"invalid Azure API date {version}",
              replace(azure, 'api_version = "2023-11-03"', f'api_version = "{version}"'),
              diagnostic="invalid Azure API version")
    check("CFG-020", "invalid S3 bucket", s3, env_changes={"S3_BUCKET": "INVALID_BUCKET"})
    for name in ("S3_BUCKET", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        check("CFG-020", f"production S3 requires {name}", prod_s3, env_changes={name: None})
    for name, access_key in (("newline", "bad-secret-marker\nfixture"), ("scope delimiter", "bad-secret-marker/fixture"),
                             ("field delimiter", "bad-secret-marker,fixture"), ("space", "bad-secret-marker fixture")):
        check("CFG-020", f"invalid S3 access key with {name}", prod_s3, env_changes={"AWS_ACCESS_KEY_ID": access_key},
              diagnostic="invalid S3 access key")
    check("CFG-020", "empty optional S3 session token", prod_s3, valid=True, env_changes={"AWS_SESSION_TOKEN": ""})
    for name, token in (("newline", "bad-secret-marker\nfixture"), ("space", "bad-secret-marker fixture"),
                        ("non-Unicode bytes", b"bad-secret-marker-\xff")):
        check("CFG-020", f"invalid S3 session token with {name}", prod_s3, env_changes={"AWS_SESSION_TOKEN": token},
              diagnostic="invalid S3 session token")
    dotted = {"S3_BUCKET": "fixture.example"}
    check("CFG-020", "dotted production S3 bucket with virtual hosting", prod_s3, env_changes=dotted,
          diagnostic="dotted S3 bucket requires path_style")
    check("CFG-020", "dotted production S3 bucket with path addressing",
          replace(prod_s3, "path_style = false", "path_style = true"), valid=True, env_changes=dotted)
    custom_endpoint = replace(prod_s3, "path_style = false", 'path_style = false\nendpoint_env = "S3_ENDPOINT"')
    check("CFG-020", "dotted production S3 bucket with an explicit HTTPS endpoint", custom_endpoint, valid=True,
          env_changes={**dotted, "S3_ENDPOINT": "https://storage.example.invalid"})
    check("CFG-020", "plaintext custom S3 endpoint in production", custom_endpoint)
    check("CFG-021", "static root missing", replace(azure, json.dumps(str(static_root)), json.dumps(str(tmp / "missing"))))
    check("CFG-021", "index outside static root", replace(azure, 'index_file = "index.html"', 'index_file = "../index.html"'))
    check("CFG-021", "index missing", replace(azure, json.dumps(str(static_root)), json.dumps(str(empty_root))))
    check("CFG-021", "index cannot be a symlink",
          replace(azure, json.dumps(str(static_root)), json.dumps(str(linked_root))),
          diagnostic="static index must be a regular file")
    check("CFG-022", "environment takes precedence over TOML",
          replace(azure, 'url = "http://127.0.0.1:8000"', 'url = "invalid"'),
          valid=True, env_changes={"APPLICATION_UPSTREAM": "http://127.0.0.1:8000"})
    check("CFG-022", "production API and streaming share the application upstream override",
          prod.replace('url = "http://127.0.0.1:8000"', 'url = "invalid"'),
          valid=True, env_changes={"APPLICATION_UPSTREAM": "https://application.example.invalid"})
    check("CFG-023", "configuration validation never contacts the dependencies", azure, valid=True,
          diagnostic="network dependencies not contacted")
    check("CFG-024", "invalid header credential and redacted diagnostics",
          env_changes={"HOOK_SERVICE_SECRET": "bad-secret-marker\n" + ENV["HOOK_SERVICE_SECRET"]})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="bap-config-tests-") as temp:
        checks = run_suite(args.binary.resolve(strict=True), Path(temp))
    passed = sum(item["passed"] for item in checks)
    print(f"Configuration CLI: {passed}/{len(checks)} passed")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"checks": checks}, indent=2) + "\n")
    return int(passed != len(checks))


if __name__ == "__main__":
    raise SystemExit(main())
