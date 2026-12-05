import base64
from contextlib import redirect_stdout
from io import StringIO
import os
import unittest
from unittest.mock import patch

import requests

from scripts import init_storage


class StorageInitializationTests(unittest.TestCase):
    def setUp(self):
        environment = {
            "AZURE_STORAGE_ACCOUNT": "demoaccount",
            "AZURE_STORAGE_KEY": base64.b64encode(b"synthetic-demo-key").decode(),
            "AZURE_STORAGE_ENDPOINT": "http://127.0.0.1:10000/demoaccount",
            "S3_ENDPOINT": "http://127.0.0.1:9001",
            "S3_BUCKET": "user-files",
            "AWS_ACCESS_KEY_ID": "demo-access-key",
            "AWS_SECRET_ACCESS_KEY": "synthetic-demo-secret",
            "HTTP_PROXY": "http://127.0.0.1:8888",
        }
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.sleep = self.enterContext(patch.object(init_storage.time, "sleep"))
        self.send = self.enterContext(patch.object(requests.Session, "send"))

    @staticmethod
    def response(status, *, error_code=None, body=b""):
        response = requests.Response()
        response.status_code = status
        if error_code:
            response.headers["x-ms-error-code"] = error_code
        response._content = body
        return response

    def test_success_on_first_request_for_both_providers(self):
        for provider, status in (("azure", 201), ("s3", 200)):
            with self.subTest(provider=provider):
                self.send.reset_mock()
                self.send.return_value = self.response(status)
                init_storage.initialize(provider)
                self.assertIn(f"Local {provider} storage ready (HTTP {status})", self.output.getvalue())
                self.send.assert_called_once()
        self.sleep.assert_not_called()

    def test_retries_startup_503_and_transport_timeouts_with_fresh_signatures(self):
        self.send.side_effect = [requests.ConnectionError(), self.response(503), requests.ReadTimeout(), self.response(200)]
        with patch.object(init_storage, "s3_headers", wraps=init_storage.s3_headers) as sign:
            init_storage.initialize("s3")
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(sign.call_count, 4)
        self.assertEqual(self.sleep.call_count, 3)
        self.assertIn("storage ready (HTTP 200)", self.output.getvalue())

    def test_lost_create_response_is_safe_when_resource_is_already_owned(self):
        cases = (
            ("azure", self.response(409, error_code="ContainerAlreadyExists")),
            ("s3", self.response(409, body=b"<Error><Code>BucketAlreadyOwnedByYou</Code></Error>")),
        )
        for provider, already_owned in cases:
            with self.subTest(provider=provider):
                self.send.reset_mock()
                self.send.side_effect = [requests.ReadTimeout(), already_owned]
                init_storage.initialize(provider)
                self.assertEqual(self.send.call_count, 2)

    def test_other_conflicts_never_report_ready(self):
        conflicts = (
            ("azure", self.response(409, error_code="ContainerBeingDeleted")),
            ("s3", self.response(409, body=b"<Error><Code>BucketAlreadyExists</Code></Error>")),
            ("s3", self.response(409, body=b"malformed response")),
        )
        for provider, conflict in conflicts:
            with self.subTest(provider=provider):
                self.send.reset_mock()
                self.send.return_value = conflict
                with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
                    init_storage.initialize(provider)
                self.send.assert_called_once()
        self.assertNotIn("storage ready", self.output.getvalue())
        self.sleep.assert_not_called()

    def test_auth_failure_stops_and_omits_response_contents(self):
        self.send.return_value = self.response(403, body=b"synthetic-sensitive-details")
        with self.assertRaisesRegex(RuntimeError, "HTTP 403") as result:
            init_storage.initialize("s3")
        self.send.assert_called_once()
        self.sleep.assert_not_called()
        self.assertNotIn("synthetic-sensitive-details", str(result.exception) + self.output.getvalue())

    def test_redirect_stops_and_request_ignores_environment_proxies(self):
        self.send.return_value = self.response(307)
        with self.assertRaisesRegex(RuntimeError, "HTTP 307"):
            init_storage.initialize("s3")
        self.send.assert_called_once()
        self.assertFalse(self.send.call_args.kwargs["allow_redirects"])
        self.assertFalse(self.send.call_args.kwargs["proxies"])

    def test_retry_deadline_expires_with_last_status(self):
        self.send.return_value = self.response(503)
        with patch.object(init_storage.time, "monotonic", side_effect=[0.0, 0.0, 29.9, 30.0]):
            with self.assertRaisesRegex(RuntimeError, "deadline.*HTTP 503"):
                init_storage.initialize("s3")
        self.send.assert_called_once()
        self.assertAlmostEqual(self.sleep.call_args.args[0], 0.1)

    def test_external_endpoint_is_rejected_before_sending(self):
        with patch.dict(os.environ, {"S3_ENDPOINT": "https://example.invalid"}):
            with self.assertRaisesRegex(RuntimeError, "local emulators"):
                init_storage.initialize("s3")
        self.send.assert_not_called()
