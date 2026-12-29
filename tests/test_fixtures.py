"""Offline tests for the application and identity-provider fixtures."""
from __future__ import annotations
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
from threading import Barrier
from types import ModuleType
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from httpx import Response
import jwt
import yaml

ROOT = Path(__file__).resolve().parents[1]
backend: ModuleType
idp: ModuleType


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    unittest.addModuleCleanup(sys.modules.pop, name, None)
    spec.loader.exec_module(module)
    return module


def setUpModule() -> None:
    global backend, idp
    directory = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    env = {
        "BACKEND_SERVICE_SECRET": "b" * 64,
        "HOOK_SERVICE_SECRET": "h" * 64,
        "OIDC_CLIENT_SECRET": "c" * 64,
        "DEMO_DB_PATH": str(Path(directory) / "test.sqlite"),
        "OIDC_ISSUER": "http://localhost:9000",
        "OIDC_CLIENT_ID": "bare-app-proxy-demo",
        "PUBLIC_ORIGIN": "https://localhost:9443",
    }
    with patch.dict(os.environ, env, clear=True):
        backend = load("test_backend", ROOT / "examples/backend/app.py")
        idp = load("test_idp", ROOT / "examples/idp/app.py")


class DeploymentConfigurationTests(unittest.TestCase):
    def test_proxy_image_sets_the_allocator_default(self) -> None:
        stages: list[str] = (ROOT / "Dockerfile").read_text().split("\nFROM ")
        proxy_stage: str = next(stage for stage in stages if stage.splitlines()[0].endswith(" AS proxy"))
        arena_defaults: list[str] = [line for line in proxy_stage.splitlines()
                                     if line.startswith("ENV MALLOC_ARENA_MAX=")]
        self.assertEqual(arena_defaults, ["ENV MALLOC_ARENA_MAX=2"])

    def test_tcp_limits_belong_to_the_shared_namespace_owner(self) -> None:
        services: dict = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
        self.assertEqual(services["network"]["sysctls"], {
            "net.ipv4.tcp_rmem": "4096 131072 4194304",
            "net.ipv4.tcp_wmem": "4096 16384 4194304",
        })
        self.assertNotIn("network_mode", services["network"])
        for name, service in services.items():
            if name != "network":
                with self.subTest(service=name):
                    self.assertEqual(service["network_mode"], "service:network")
                    self.assertNotIn("sysctls", service)


class BackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = self.enterContext(TestClient(backend.app))
        self.headers = {"X-Bap-Service-Token": backend.SECRET, "X-Authenticated-User": "p1_alice"}
        self.hook_headers = {"X-Bap-Service-Token": backend.HOOK_SECRET, "X-Authenticated-User": "p1_alice"}
        backend.control.update(authorization="normal", completion_fail=False)

    def init(self) -> str:
        r = self.client.post("/api/files/init", headers=self.headers, json={"filename":"example.txt", "sizeBytes":5})
        self.assertEqual(r.status_code, 201)
        return r.json()["fileId"]

    def authorize(self, fid: str, operation: str, principal: str = "p1_alice") -> Response:
        return self.client.post("/internal/storage/authorize", headers={**self.hook_headers,
            "X-Storage-File-Id":fid, "X-Storage-Operation":operation, "X-Authenticated-User":principal})

    def completion(self, fid: str, *, client: TestClient | None = None, **changes: str | int) -> Response:
        payload = {"version":1,"type":"storage.upload.completed","eventId":f"event-{fid}","fileId":fid,
                   "sizeBytes":5,"observedAt":"2026-11-05T00:00:00Z","requestId":"r_test"}
        payload.update(changes)
        return (client or self.client).post("/internal/storage/completed", headers=self.hook_headers, json=payload)

    def file_status(self, file_id: str) -> Response:
        return self.client.get(f"/api/files/{file_id}", headers=self.headers)

    def test_requires_gateway_credential(self):
        self.assertEqual(self.client.get("/api/files", headers={"X-Authenticated-User":"admin"}).status_code,401)

    def test_authorization_ownership_and_state(self):
        fid=self.init()
        self.assertEqual(self.authorize(fid,"upload").status_code,204)
        self.assertEqual(self.authorize(fid,"download").status_code,403)
        self.assertEqual(self.authorize(fid,"upload","p1_bob").status_code,404)
        self.assertEqual(self.completion(fid).status_code,204)
        self.assertEqual(self.authorize(fid,"download").status_code,204)
        self.assertEqual(self.authorize(fid,"upload").status_code,403)

    def test_completion_is_idempotent_and_checks_conflict(self):
        file_id = self.init()
        self.assertEqual(self.completion(file_id).status_code, 204)
        self.assertEqual(self.completion(file_id).status_code, 204)
        self.assertEqual(self.completion(file_id, sizeBytes=8).status_code, 409)
        self.assertEqual(self.completion(file_id, eventId=f"conflict-{file_id}", sizeBytes=8).status_code, 409)
        record = self.file_status(file_id)
        self.assertEqual((record.json()["status"], record.json()["size"]), ("ready", 5))
        with backend.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE file_id=?", (file_id,)).fetchone()[0], 1)

    def test_completion_event_cannot_be_reused_for_a_different_file(self):
        first, second = self.init(), self.init()
        event_id = f"event-{first}"
        self.assertEqual(self.completion(first, eventId=event_id).status_code, 204)
        self.assertEqual(self.completion(second, eventId=event_id).status_code, 409)
        self.assertEqual(self.authorize(second, "download").status_code, 403)
        self.assertEqual(self.completion(first, eventId=event_id).status_code, 204)
        self.assertEqual(self.completion(second).status_code, 204)
        self.assertEqual(self.authorize(second, "download").status_code, 204)

    def test_concurrent_completion_can_only_assign_one_file_to_an_event(self):
        first, second = self.init(), self.init()
        event_id = f"race-{first}"
        start = Barrier(2)

        def send(file_id: str) -> int:
            with TestClient(backend.app) as client:
                start.wait(timeout=5)
                return self.completion(file_id, client=client, eventId=event_id).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(send, (first, second)))
        self.assertEqual(sorted(results), [204, 409])
        winner, loser = (first, second) if results[0] == 204 else (second, first)
        self.assertEqual(self.authorize(winner, "download").status_code, 204)
        self.assertEqual(self.authorize(loser, "download").status_code, 403)
        with backend.database() as db:
            self.assertEqual(db.execute("SELECT file_id FROM events WHERE id=?", (event_id,)).fetchone()[0], winner)

    def test_lost_completion_stays_pending(self):
        fid=self.init();backend.control["completion_fail"]=True
        self.assertEqual(self.completion(fid).status_code,503)
        r=self.file_status(fid)
        self.assertEqual(r.json()["status"],"pending")

    def test_busy_completion_is_retryable_without_changing_the_file(self):
        file_id = self.init()
        event_id = f"event-{file_id}"
        with closing(sqlite3.connect(backend.DB_PATH)) as blocker, blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with patch.object(backend, "DB_BUSY_TIMEOUT_SECONDS", 0.05), self.assertLogs("uvicorn.error") as logs:
                response = self.completion(file_id, eventId=event_id)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {"detail": "fixture database unavailable"})
            self.assertIn("sqlite_code=5", "\n".join(logs.output))
        record = self.file_status(file_id)
        self.assertEqual(record.json()["status"], "pending")
        self.assertEqual(self.completion(file_id, eventId=event_id).status_code, 204)
        with backend.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE file_id=?", (file_id,)).fetchone()[0], 1)

    def test_database_read_failure_reports_only_safe_context(self):
        file_id = self.init()
        with tempfile.TemporaryDirectory(prefix="fixture-private-path-") as directory, patch.object(backend, "DB_PATH", Path(directory)):
            for request_id, expected in (("r_probe", "r_probe"), ("r_fixture/private-value", "-")):
                with self.subTest(request_id=request_id), self.assertLogs("uvicorn.error") as logs:
                    response = self.client.get(f"/api/files/{file_id}", headers={**self.headers, "X-Request-Id": request_id})
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": "fixture database unavailable"})
                details = "\n".join(logs.output)
                self.assertIn(f"sqlite_code=14 request_id={expected}", details)
                self.assertNotIn(directory, response.text + details)
                self.assertNotIn("private-value", response.text + details)

    def test_hook_has_empty_body(self):
        fid=self.init()
        r=self.client.post("/internal/storage/authorize", headers=self.hook_headers,content=b"not empty")
        self.assertEqual(r.status_code,400)
        self.assertTrue(fid)

    def test_unknown_file_and_foreign_file_hidden(self):
        fid=self.init()
        self.assertEqual(self.client.get(f"/api/files/{fid}", headers={**self.headers,"X-Authenticated-User":"p1_bob"}).status_code,404)
        self.assertEqual(self.authorize("missing","download").status_code,404)

    def test_failed_service_auth_on_completion(self):
        self.assertEqual(self.client.post("/internal/storage/completed",json={}).status_code,401)

    def test_websocket_service_boundary(self):
        from starlette.websockets import WebSocketDisconnect
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/api/ws/echo"): pass
        with self.client.websocket_connect("/api/ws/echo",headers=self.headers) as ws:
            ws.send_text("hello");self.assertEqual(ws.receive_text(),"hello")


class FixtureDiagnosticsTests(unittest.TestCase):
    def test_acceptance_only_reports_database_events_matching_the_failed_request(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            ingress = load("test_ingress_smoke", ROOT / "scripts/ingress-smoke.py")
        output = subprocess.CompletedProcess([], 0, "\n".join((
            "ERROR:    fixture_database_error status=503 sqlite_code=5 request_id=r_other",
            "ERROR:    fixture_database_error status=500 sqlite_code=14 request_id=r_probe",
            "ERROR:    fixture_database_error status=500 sqlite_code=14 request_id=r_probe raw-private-data",
        )), "raw diagnostic")
        with patch("subprocess.run", return_value=output) as logs, patch("sys.stdout", StringIO()) as displayed:
            ingress.report_fixture_database_failure(["docker", "compose"], {}, "No request reference")
            logs.assert_not_called()
            ingress.report_fixture_database_failure(["docker", "compose"], {}, "HTTP 500 (request ID r_probe)")
            logs.assert_called_once()
            self.assertEqual(displayed.getvalue(), "fixture_database_error status=500 sqlite_code=14 request_id=r_probe\n")


class IdpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = self.enterContext(TestClient(idp.app, base_url=idp.ISSUER))
        self.verifier="a"*43
        self.challenge=base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        self.auth={"Authorization":"Basic "+base64.b64encode(f"{idp.CLIENT_ID}:{idp.CLIENT_SECRET}".encode()).decode()}

    def authorize(self) -> str:
        r=self.client.get("/authorize",params={"client_id":idp.CLIENT_ID,"redirect_uri":idp.REDIRECT,
            "response_type":"code","scope":"openid profile offline_access","state":"stateA","nonce":"nonceA",
            "code_challenge_method":"S256","code_challenge":self.challenge})
        self.assertEqual(r.status_code,200)
        tx=re.search('name="tx" value="([^"]+)"',r.text).group(1)
        r=self.client.post("/login",data={"tx":tx,"user":"alice"},follow_redirects=False)
        self.assertEqual(r.status_code,302)
        return parse_qs(urlsplit(r.headers["location"]).query)["code"][0]

    def exchange(self, code: str, verifier: str | None = None) -> Response:
        return self.client.post("/token",headers=self.auth,data={"grant_type":"authorization_code","code":code,
            "code_verifier":verifier or self.verifier,"redirect_uri":idp.REDIRECT})

    def test_signin_uses_shared_styles_and_preserves_each_submit_value(self):
        original = (ROOT / "public/vendor/notelligent-ui/notelligent-ui.css").read_text(encoding="utf-8")
        for user in ("alice", "bob", "cancel"):
            with self.subTest(user=user):
                page = self.client.get("/authorize", params={"client_id": idp.CLIENT_ID, "redirect_uri": idp.REDIRECT,
                    "response_type": "code", "scope": "openid", "state": "fixture-state", "nonce": "fixture-nonce",
                    "code_challenge_method": "S256", "code_challenge": self.challenge})
                self.assertEqual(page.status_code, 200)
                self.assertIn(original, page.text)
                self.assertIn('<form method="post" action="/login">', page.text)
                for account in ("alice", "bob", "cancel"):
                    self.assertRegex(page.text, f'<button class="nui-button nui-button--quiet[^"]*" type="submit" name="user" value="{account}">')
                tx = re.search('name="tx" value="([^"]+)"', page.text).group(1)
                result = self.client.post("/login", data={"tx": tx, "user": user}, follow_redirects=False)
                self.assertEqual(result.status_code, 302)
                query = parse_qs(urlsplit(result.headers["location"]).query)
                self.assertEqual(query["state"], ["fixture-state"])
                if user == "cancel":
                    self.assertEqual(query["error"], ["access_denied"])
                    self.assertNotIn("code", query)
                else:
                    token = self.exchange(query["code"][0])
                    self.assertEqual(token.status_code, 200)
                    claims = jwt.decode(token.json()["id_token"], idp.PRIVATE.public_key(), algorithms=["RS256"],
                        issuer=idp.ISSUER, audience=idp.CLIENT_ID)
                    self.assertEqual(claims["sub"], user)

    def test_discovery_and_jwks(self):
        d=self.client.get("/.well-known/openid-configuration").json()
        self.assertEqual(d["issuer"],idp.ISSUER)
        self.assertEqual(self.client.get("/jwks").json()["keys"][0]["alg"],"RS256")

    def test_code_one_use_pkce_nonce_and_signature(self):
        code=self.authorize();r=self.exchange(code)
        self.assertEqual(r.status_code,200)
        payload=r.json()
        claims=jwt.decode(payload["id_token"],idp.PRIVATE.public_key(),algorithms=["RS256"],issuer=idp.ISSUER,audience=idp.CLIENT_ID)
        self.assertEqual(claims["sub"],"alice");self.assertEqual(claims["nonce"],"nonceA")
        expected=base64.urlsafe_b64encode(hashlib.sha256(payload["access_token"].encode()).digest()[:16]).rstrip(b"=").decode()
        self.assertEqual(claims["at_hash"],expected)
        self.assertEqual(self.exchange(code).status_code,400)

    def test_wrong_pkce_rejected(self):
        self.assertEqual(self.exchange(self.authorize(),"b"*43).status_code,400)

    def test_refresh_rotates_and_reuse_is_rejected(self):
        old=self.exchange(self.authorize()).json()["refresh_token"]
        form={"grant_type":"refresh_token","refresh_token":old}
        r=self.client.post("/token",headers=self.auth,data=form)
        self.assertEqual(r.status_code,200);self.assertNotEqual(old,r.json()["refresh_token"])
        self.assertEqual(self.client.post("/token",headers=self.auth,data=form).status_code,400)

    def test_client_secret_required(self):
        self.assertEqual(self.client.post("/token",data={"grant_type":"refresh_token"}).status_code,401)

    def test_redirect_uri_not_arbitrary(self):
        self.assertEqual(self.client.get("/authorize",params={"client_id":idp.CLIENT_ID,"redirect_uri":"https://attacker.invalid/"}).status_code,400)


if __name__ == "__main__": unittest.main()
