"""Provision the private container or bucket of a local storage emulator."""
from __future__ import annotations
import base64
import datetime as dt
from functools import partial
import hashlib
import hmac
import os
import sys
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree
import requests


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def mac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


def azure_headers(account: str, key: str, method: str, path: str, content_length: int | None = None, query: str = "") -> dict:
    now = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    headers = {"x-ms-date": now, "x-ms-version": "2023-11-03"}
    fields = [method, "", "", str(content_length) if content_length else "", "", "", "", "", "", "", "", ""]
    canonical = "\n".join(fields) + "\n" + "".join(f"{k}:{v}\n" for k, v in sorted(headers.items())) + f"/{account}{path}" + query
    headers["Authorization"] = f"SharedKey {account}:{base64.b64encode(mac(base64.b64decode(key), canonical)).decode()}"
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    return headers


def s3_headers(access: str, secret: str, region: str, method: str, url: str, payload: bytes = b"") -> dict:
    uri = urlsplit(url)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = {"host": uri.netloc, "x-amz-date": now, "x-amz-content-sha256": digest(payload)}
    names = ";".join(sorted(headers))
    canonical = f"{method}\n{uri.path}\n{uri.query}\n" + "".join(f"{k}:{v}\n" for k, v in sorted(headers.items())) + f"\n{names}\n{digest(payload)}"
    scope = f"{now[:8]}/{region}/s3/aws4_request"
    key = mac(mac(mac(mac(("AWS4" + secret).encode(), now[:8]), region), "s3"), "aws4_request")
    signature = mac(key, f"AWS4-HMAC-SHA256\n{now}\n{scope}\n{digest(canonical.encode())}").hex()
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={names}, Signature={signature}"
    return headers


def storage_is_ready(provider: str, response: requests.Response) -> bool:
    if response.status_code in (200, 201):
        return True
    if response.status_code != 409:
        return False
    if provider == "azure":
        return response.headers.get("x-ms-error-code") == "ContainerAlreadyExists"
    try:
        return ElementTree.fromstring(response.content).findtext("Code") == "BucketAlreadyOwnedByYou"
    except ElementTree.ParseError:
        return False


def initialize(provider: str) -> None:
    if provider == "azure":
        account, key = os.environ["AZURE_STORAGE_ACCOUNT"], os.environ["AZURE_STORAGE_KEY"]
        endpoint = os.environ["AZURE_STORAGE_ENDPOINT"]
        if urlsplit(endpoint).hostname not in ("127.0.0.1", "localhost"):
            raise RuntimeError("This bootstrap only provisions local emulators")
        url = endpoint.rstrip("/") + "/user-files?restype=container"
        sign = partial(azure_headers, account, key, "PUT", urlsplit(url).path, 0, "\nrestype:container")
    elif provider == "s3":
        endpoint = os.environ["S3_ENDPOINT"]
        if urlsplit(endpoint).hostname not in ("127.0.0.1", "localhost"):
            raise RuntimeError("This bootstrap only provisions local emulators")
        url = endpoint.rstrip("/") + "/" + os.environ["S3_BUCKET"]
        sign = partial(s3_headers, os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"], "us-east-1", "PUT", url)
    else:
        raise ValueError("provider must be azure or s3")
    deadline = time.monotonic() + 30
    last_failure = "no response"
    with requests.Session() as client:
        client.trust_env = False  # Use the local connection even when a host proxy is configured.
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                response = client.put(url, data=b"", headers=sign(), timeout=min(3, remaining), allow_redirects=False)
            except requests.exceptions.SSLError:
                raise RuntimeError(f"Local {provider} storage bootstrap TLS error") from None
            except requests.Timeout:
                last_failure = "request timed out"
            except requests.ConnectionError:
                last_failure = "connection failed"
            else:
                if storage_is_ready(provider, response):
                    print(f"Local {provider} storage ready (HTTP {response.status_code})")
                    return
                last_failure = f"HTTP {response.status_code}"
                if response.status_code != 503:
                    raise RuntimeError(f"Local {provider} storage bootstrap failed ({last_failure})")
            time.sleep(max(0, min(0.5, deadline - time.monotonic())))
    raise RuntimeError(f"Local {provider} storage bootstrap deadline reached ({last_failure})")


if __name__ == "__main__":
    try:
        initialize(sys.argv[1] if len(sys.argv) > 1 else "azure")
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
