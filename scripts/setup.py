#!/usr/bin/env python3
"""Generate local-only secrets/certificate. Existing secrets are never replaced."""
import base64
import os
from pathlib import Path
import secrets
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
local = ROOT / ".local"
local.mkdir(mode=0o700, exist_ok=True)
env = local / "demo.env"
if not env.exists():
    values = {name: base64.b64encode(secrets.token_bytes(32)).decode() for name in (
        "SESSION_SIGNING_KEY", "REFRESH_ENCRYPTION_KEY", "CSRF_SECRET", "AZURE_STORAGE_KEY")}
    values.update({name: secrets.token_hex(32) for name in (
        "REDIS_PASSWORD", "OIDC_CLIENT_SECRET", "BACKEND_SERVICE_SECRET", "HOOK_SERVICE_SECRET", "AWS_SECRET_ACCESS_KEY")})
    values["AWS_ACCESS_KEY_ID"] = "bareappdemo"
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write("# Generated local fixture secrets. Never use these for production.\n")
        for name, value in values.items():
            out.write(f"{name}={value}\n")

certs = local / "tls"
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
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
                    "-keyout", str(certs / "key.pem"), "-out", str(certs / "cert.pem"), "-config", str(config)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Test key must be readable by UID 10001 in a bind mount on Docker Desktop.
    # Parent .local is private. Production uses a dedicated permissioned secret mount.
    (certs / "key.pem").chmod(0o644)
print("Local fixtures prepared in .local/ (no cloud resources created).")
