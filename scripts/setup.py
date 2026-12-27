#!/usr/bin/env python3
"""Generate local-only secrets/certificate. Existing secrets are never replaced."""
import argparse
import base64
import os
from pathlib import Path
import secrets
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".local"
ENV_FILE = LOCAL / "demo.env"
BASE64_SECRETS = ("SESSION_SIGNING_KEY", "REFRESH_ENCRYPTION_KEY", "CSRF_SECRET", "AZURE_STORAGE_KEY")
HEX_SECRETS = (
    "REDIS_PASSWORD", "OIDC_CLIENT_SECRET", "BACKEND_SERVICE_SECRET", "HOOK_SERVICE_SECRET",
    "AWS_SECRET_ACCESS_KEY",
)


def fixture_environment(provider: str) -> dict[str, str]:
    # Shell variables take precedence over --env-file in Compose.
    fixture_names = {*BASE64_SECRETS, *HEX_SECRETS, "AWS_ACCESS_KEY_ID"}
    environment = {
        key: value for key, value in os.environ.items()
        if key not in fixture_names and not key.startswith("COMPOSE_")
    }
    environment["STORAGE_PROVIDER"] = provider
    return environment


def prepare_local_fixtures() -> None:
    LOCAL.mkdir(mode=0o700, exist_ok=True)
    if not ENV_FILE.exists():
        values = {name: base64.b64encode(secrets.token_bytes(32)).decode() for name in BASE64_SECRETS}
        values.update({name: secrets.token_hex(32) for name in HEX_SECRETS})
        values["AWS_ACCESS_KEY_ID"] = "bareappdemo"
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write("# Generated local fixture secrets. Never use these for production.\n")
            for name, value in values.items():
                out.write(f"{name}={value}\n")

    certs = LOCAL / "tls"
    certs.mkdir(mode=0o755, exist_ok=True)
    if not (certs / "cert.pem").exists():
        if not shutil.which("openssl"):
            raise SystemExit("openssl is required to generate the local TLS certificate")
        config = certs / "openssl.cnf"
        config.write_text("""[req]
prompt = no
distinguished_name = dn
x509_extensions = extensions
[dn]
CN = localhost
[extensions]
subjectAltName = DNS:localhost,IP:127.0.0.1
basicConstraints = critical,CA:TRUE
keyUsage = critical,digitalSignature,keyEncipherment,keyCertSign
extendedKeyUsage = serverAuth
""")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
             "-keyout", str(certs / "key.pem"), "-out", str(certs / "cert.pem"), "-config", str(config)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # Test key must be readable by UID 10001 in a bind mount on Docker Desktop.
        # Parent .local is private. Production uses a dedicated permissioned secret mount.
        (certs / "key.pem").chmod(0o644)
    print("Local fixtures prepared in .local/ (no cloud resources created).", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", choices=("azure", "s3"), help="Start the selected local demo")
    provider = parser.parse_args().start
    prepare_local_fixtures()
    if provider:
        result = subprocess.run(
            ["docker", "compose", "--project-name", f"bap-{provider}", "--env-file",
             ".local/demo.env", "--profile", provider, "up", "--build", "-d", "--wait"],
            cwd=ROOT, env=fixture_environment(provider), check=False,
        )
        if result.returncode:
            raise SystemExit(result.returncode)
        print("Open https://localhost:9443/app/ . Trust the generated local certificate for this test.")
        print("The IdP on http://localhost:9000 is a test fixture, not a production identity service.")


if __name__ == "__main__":
    main()
