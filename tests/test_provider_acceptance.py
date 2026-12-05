import argparse
from contextlib import contextmanager, nullcontext
from io import BytesIO, StringIO
from pathlib import Path
import runpy
import socket
from subprocess import CompletedProcess
from tempfile import TemporaryFile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


acceptance = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/provider-acceptance.py"))
AcceptanceFailure = acceptance["AcceptanceFailure"]


class ProviderAcceptanceTest(unittest.TestCase):
    def test_http1_request_deadline_applies_after_the_response_starts(self):
        client = acceptance["TestClient"]("https://acceptance.example", None)
        for stalled in (False, True):
            receiver, sender = socket.socketpair()
            with self.subTest(stalled=stalled), receiver, sender:
                receiver.settimeout(2)
                sender.sendall(b"a" if stalled else b"ab")
                response = SimpleNamespace(read=receiver.recv)
                connection = SimpleNamespace(
                    sock=receiver, connect=lambda: None, close=receiver.close,
                    request=lambda *args, **kwargs: None, getresponse=lambda: nullcontext(response),
                )
                failure = self.assertRaisesRegex(AcceptanceFailure, "HTTP/1.1 request deadline") if stalled else nullcontext()
                factory = {"HTTPSConnection": lambda *args, **kwargs: connection}
                started = time.monotonic()
                with patch.dict(client.request.__wrapped__.__globals__, factory), failure:
                    with client.request("GET", "/fixture", timeout=0.15 if stalled else 1) as reply:
                        self.assertEqual(reply.read(1), b"a")
                        second = reply.read(1)
                        if not stalled:
                            self.assertEqual(second, b"b")
                if stalled:
                    self.assertLess(time.monotonic() - started, 1.5)

    def test_completion_poll_does_not_sleep_past_its_deadline(self):
        wait = acceptance["wait_for_completion"]
        response = BytesIO(b'{"status":"pending"}')
        response.status = 200
        time_calls = iter((0, 0, 19.75, 20))
        sleeps = []
        clock = SimpleNamespace(monotonic=lambda: next(time_calls, 20), sleep=sleeps.append)
        owner = SimpleNamespace(request=lambda *args, **kwargs: nullcontext(response))
        with patch.dict(wait.__globals__, {"time": clock}), self.assertRaisesRegex(AcceptanceFailure, "within 20 seconds"):
            wait(owner, "fixture", 1)
        self.assertEqual(sleeps, [0.25])

    def test_empty_upload_completion_requires_an_integer_zero(self):
        wait = acceptance["wait_for_completion"]
        for size, expected in ((b"0", True), (b"false", False), (b"0.0", False), (b"1", False)):
            response = BytesIO(b'{"status":"ready","size":' + size + b"}")
            response.status = 200
            owner = SimpleNamespace(request=lambda *args, **kwargs: nullcontext(response))
            failure = nullcontext() if expected else self.assertRaisesRegex(AcceptanceFailure, "completion size")
            with self.subTest(size=size), failure:
                wait(owner, "fixture", 0)

    def test_accepts_only_an_https_origin(self):
        parse = acceptance["https_origin"]
        self.assertEqual(parse("https://acceptance.example/"), "https://acceptance.example")
        self.assertEqual(parse("https://[::1]:9443"), "https://[::1]:9443")
        for invalid in (
            "http://acceptance.example", "https://user@acceptance.example",
            "https://acceptance.example/path", "https://acceptance.example?", "https://acceptance.example#",
            "https://acceptance.example:70000", "https://acceptance.example\\other",
            "https://%61cceptance.example", "https://[::1]other:9443",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(argparse.ArgumentTypeError):
                parse(invalid)

    def test_cookie_input_requires_two_distinct_values(self):
        read_cookies = acceptance["read_session_cookies"]
        with patch("sys.stdin", StringIO("owner.header.signature\npeer.header.signature\n")):
            self.assertEqual(read_cookies(), ["owner.header.signature", "peer.header.signature"])
        for invalid in ("owner.header.signature\n", "owner.header.signature\nowner.header.signature\n",
                        "Cookie: owner.header.signature\npeer.header.signature\n"):
            with self.subTest(invalid=invalid), patch("sys.stdin", StringIO(invalid)):
                with self.assertRaisesRegex(AcceptanceFailure, "two distinct test session cookie values"):
                    read_cookies()

    def test_response_size_is_bounded_before_json_decode(self):
        read_json = acceptance["json_object"]
        self.assertEqual(read_json(BytesIO(b'{"status":"ready"}'), "fixture"), {"status": "ready"})
        data = BytesIO(b" " * (3 * acceptance["JSON_LIMIT"]))
        with self.assertRaisesRegex(AcceptanceFailure, "expected byte limit"):
            read_json(data, "fixture")
        self.assertEqual(data.tell(), acceptance["JSON_LIMIT"] + 1)

    def test_identity_requires_no_store_and_only_public_fields(self):
        identity = acceptance["identity"]
        normal = b'{"authenticated":true,"principalId":"p_fixture"}'
        for cache, body, failure in (
            ("private, NO-STORE", normal, None),
            ("private, no-cache", normal, "Cache-Control"),
            ('private, extension="a,no-store,b"', normal, "Cache-Control"),
            ("no-store", b'{"authenticated":true,"principalId":"p_fixture","sessionToken":"secret-fixture"}',
             "unexpected fields"),
            ("no-store", b'{"authenticated":false,"principalId":"p_fixture"}', "did not authenticate"),
        ):
            response = BytesIO(body)
            response.status = 200
            response.getheader = lambda name, default=None: cache if name.lower() == "cache-control" else default
            client = SimpleNamespace(request=lambda *_: nullcontext(response))
            with self.subTest(cache=cache, failure=failure):
                if failure is None:
                    self.assertEqual(identity(client, "fixture")["principalId"], "p_fixture")
                else:
                    with self.assertRaisesRegex(AcceptanceFailure, failure) as raised:
                        identity(client, "fixture")
                    self.assertNotIn("secret-fixture", str(raised.exception))

    def test_gateway_error_requires_the_public_shape_and_matching_request_id(self):
        check = acceptance["expect_error"]
        for body, valid in (
            (b'{"error":{"code":"csrf_missing","requestId":"r_fixture"}}', True),
            (b'{"error":{"code":"csrf_missing","requestId":"r_other"}}', False),
            (b'{"error":{"code":"csrf_missing"}}', False),
            (b'{"error":{"code":"csrf_missing","requestId":"r_fixture","reason":"secret-fixture"}}', False),
            (b'{"error":{"code":"csrf_missing","requestId":"r_fixture"},"upstream":"secret-fixture"}', False),
        ):
            response = BytesIO(body)
            response.getheader = lambda name, default=None: "r_fixture" if name.lower() == "x-request-id" else default
            with self.subTest(body=body):
                if valid:
                    check(response, "csrf_missing", "fixture")
                else:
                    with self.assertRaisesRegex(AcceptanceFailure, "unexpected error") as raised:
                        check(response, "csrf_missing", "fixture")
                    self.assertNotIn("secret-fixture", str(raised.exception))

    def test_session_cookie_checks_browser_scope_and_expiry(self):
        parse = acceptance["session_cookie"]
        secure = "__Host-session=owner.header.signature; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=60"
        expired = secure.replace("owner.header.signature", "").replace("Max-Age=60", "Max-Age=0")
        self.assertEqual(parse(SimpleNamespace(getheaders=lambda: [("Set-Cookie", secure)])), "owner.header.signature")
        self.assertEqual(parse(SimpleNamespace(getheaders=lambda: [("Set-Cookie", expired)]), expired=True), "")
        for value in (secure.replace("; Secure", ""), secure + "; Domain=acceptance.example",
                      secure.replace("Path=/", "Path=/auth"), secure.replace("Max-Age=60", "Max-Age=0")):
            with self.subTest(value=value), self.assertRaises(AcceptanceFailure):
                parse(SimpleNamespace(getheaders=lambda: [("Set-Cookie", value)]))
        with self.assertRaisesRegex(AcceptanceFailure, "exactly one"):
            parse(SimpleNamespace(getheaders=lambda: [("Set-Cookie", secure), ("Set-Cookie", expired)]))

    def test_continue_reader_leaves_final_response_in_the_stream(self):
        read_continue = acceptance["read_continue"]
        final = b"HTTP/1.1 412 Precondition Failed\r\nContent-Length: 0\r\n\r\n"
        response = BytesIO(b"HTTP/1.1 100 Continue\r\nX-Fixture: value\r\n\r\n" + final)
        read_continue(response)
        self.assertEqual(response.read(), final)
        unavailable = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
        with self.assertRaisesRegex(AcceptanceFailure, "received HTTP 503"):
            read_continue(BytesIO(unavailable))
        with self.assertRaisesRegex(AcceptanceFailure, "did not return HTTP/1.1 100"):
            read_continue(BytesIO(b"other protocol\r\n"))
        with self.assertRaisesRegex(AcceptanceFailure, "expected byte limit"):
            read_continue(BytesIO(b"HTTP/1.1 100 Continue\r\nX: " + b"x" * acceptance["JSON_LIMIT"] + b"\r\n\r\n"))

    def test_conditional_upload_requires_one_commit_and_provider_conflict(self):
        outcome = acceptance["winning_upload"]
        with patch("sys.stdout", StringIO()) as output:
            for conflict in (409, 412):
                self.assertEqual(outcome([(conflict, "r_first", b"first"), (201, "r_second", b"second")]),
                                 (b"second", "r_second"))
            for status in (201, 403, 503):
                with self.subTest(status=status), self.assertRaisesRegex(AcceptanceFailure, "expected 201 and 409 or 412"):
                    outcome([(201, "r_first", b"first"), (status, "r_second", b"second")])
            with self.assertRaisesRegex(AcceptanceFailure, r"\[201, 503\]"):
                outcome([(201, "r_first", b"first"), (503, None, b"second")])
            self.assertIn("HTTP 503 (no valid request ID)", output.getvalue())

    def test_interrupted_upload_closes_before_checking_pending_and_download_denial(self):
        check = acceptance["check_interrupted_upload"]
        size = len(acceptance["PAYLOAD"])
        target = "/storage/files/test-file"
        for after_disconnect in (b'{"status":"pending"}', b'{"status":"ready"}'):
            steps = []
            states = iter((b'{"status":"pending"}', after_disconnect))

            def send(payload):
                self.assertEqual(len(payload), acceptance["CHUNK_SIZE"])
                self.assertNotEqual(payload, acceptance["PAYLOAD"][:len(payload)])
                steps.append("send")

            @contextmanager
            def prepare(owner, path, headers, declared):
                self.assertEqual((path, declared), (target, size))
                yield SimpleNamespace(send=send)
                steps.append("disconnect")

            def request(method, path):
                self.assertEqual(method, "GET")
                steps.append(path)
                response = BytesIO(next(states) if path != target else b"")
                response.status = 403 if path == target else 200
                return nullcontext(response)

            with self.subTest(state=after_disconnect), patch.dict(check.__globals__, {"prepare_upload": prepare}), \
                 patch("sys.stdout", StringIO()):
                owner = SimpleNamespace(request=request)
                if after_disconnect == b'{"status":"ready"}':
                    with self.assertRaisesRegex(AcceptanceFailure, "left the pending state"):
                        check(owner, "test-file", target, {})
                else:
                    check(owner, "test-file", target, {})
            expected = ["send", "/api/files/test-file", "disconnect", "/api/files/test-file"]
            if after_disconnect == b'{"status":"pending"}':
                expected.append(target)
            self.assertEqual(steps, expected)

    def test_http2_curl_requires_a_capped_download_and_protocol_support(self):
        check_curl = acceptance["require_http2_curl"]
        for output in (b"curl 8.3.1\nFeatures: HTTP2 SSL\n", b"curl 8.4.0\nFeatures: SSL\n"):
            with self.subTest(output=output), patch("subprocess.run", return_value=CompletedProcess([], 0, output)):
                with self.assertRaisesRegex(AcceptanceFailure, "requires curl 8.4.0"):
                    check_curl()
        with patch("subprocess.run", return_value=CompletedProcess([], 0, b"curl 8.4.0\nFeatures: HTTP2 SSL\n")):
            check_curl()

    def test_http2_download_keeps_cookie_off_the_command_line_and_rejects_fallback(self):
        get = acceptance["http2_get"]
        cookie = "fixture.header.signature"
        client = acceptance["TestClient"]("https://acceptance.example", None, cookie)
        resource = "/storage/files/test-file"
        reply = CompletedProcess([], 0, b"abc", b"2\n206\n0\nbytes 2-4/5\n\n\napplication/octet-stream\n")
        with patch("subprocess.run", return_value=reply) as curl:
            self.assertEqual(get(client, resource, 206, 3, None, range_header="bytes=-3"), (b"abc", b"bytes 2-4/5"))
        command = curl.call_args.args[0]
        self.assertNotIn(cookie, " ".join(command))
        self.assertNotIn("--location", command)
        self.assertIn(cookie.encode(), curl.call_args.kwargs["input"])
        fallback = CompletedProcess([], 0, b"abc", b"1.1\n200\n0\n\n\n\n\n")
        with patch("subprocess.run", return_value=fallback):
            with self.assertRaisesRegex(AcceptanceFailure, "did not negotiate HTTP/2"):
                get(client, resource, 200, 3, None)

    def test_concurrent_http2_requires_distinct_requests_and_a_shared_window(self):
        timing = acceptance["TransferTiming"]
        shared_window = acceptance["shared_transfer_window"]
        samples = [timing(0, 6, "r_a"), timing(1, 5, "r_b"), timing(2, 7, "r_c"), timing(3, 8, "r_d")]
        self.assertEqual(shared_window(samples), 2)
        with self.assertRaisesRegex(AcceptanceFailure, "share a one-second client window"):
            shared_window(samples[:3] + [timing(5, 10, "r_d")])
        with self.assertRaisesRegex(AcceptanceFailure, "its own request ID"):
            shared_window(samples[:3] + [timing(3, 8, "r_c")])

    def test_http2_bulk_response_limit_applies_to_file_output(self):
        transfer = acceptance["http2_transfer"]
        client = acceptance["TestClient"]("https://acceptance.example", None)
        reply = CompletedProcess([], 0, None, b"2\n200\n0\n\n\n\n\n")
        with TemporaryFile() as output, patch("subprocess.run", return_value=reply) as curl:
            output.write(b"four")
            with self.assertRaisesRegex(AcceptanceFailure, "exceeded its expected byte limit"):
                transfer(client, "/storage/files/test-file", 200, 3, None, output=output, timeout=90,
                         rate_limit="4M")
            command = curl.call_args.args[0]
            self.assertEqual(command[command.index("--limit-rate") + 1], "4M")
            self.assertIs(curl.call_args.kwargs["stdout"], output)
            self.assertEqual(curl.call_args.kwargs["timeout"], 95)

    def test_http2_transfer_reports_status_when_curl_rejects_the_response_size(self):
        transfer = acceptance["http2_transfer"]
        client = acceptance["TestClient"]("https://acceptance.example", None)
        reply = CompletedProcess([], 63, b"", b"curl diagnostic\n2\n413\n0\n\n\n\napplication/json\n")
        with patch("subprocess.run", return_value=reply):
            with self.assertRaisesRegex(AcceptanceFailure, r"curl exit 63 \(HTTP 413\)"):
                transfer(client, "/storage/files/test-file", 201, 0, None, source=Path("fixture"))

    def test_failed_requests_report_only_valid_request_ids(self):
        status = acceptance["status"]
        transfer = acceptance["http2_transfer"]
        client = acceptance["TestClient"]("https://acceptance.example", None)
        for reference in ("r_correlate", "r_invalid/synthetic-private-value"):
            response = SimpleNamespace(status=503, getheader=lambda name, default=None: reference)
            diagnostics = []
            with self.subTest(reference=reference):
                with self.assertRaises(AcceptanceFailure) as failed:
                    status(response, 201, "upload")
                diagnostics.append(str(failed.exception))
                metadata = b"ignored diagnostic\n2\n503\n0\n\n\n" + reference.encode() + b"\napplication/json\n"
                for exit_code in (0, 63):
                    reply = CompletedProcess([], exit_code, b"", metadata)
                    with patch("subprocess.run", return_value=reply), self.assertRaises(AcceptanceFailure) as failed:
                        transfer(client, "/storage/files/test-file", 201, 0, None)
                    diagnostics.append(str(failed.exception))
                for message in diagnostics:
                    self.assertIn("503", message)
                    self.assertEqual("request ID r_correlate" in message, reference == "r_correlate")
                    self.assertNotIn("synthetic-private-value", message)
                    self.assertNotIn("ignored diagnostic", message)

    def test_registration_names_the_synthetic_file_before_the_request(self):
        register = acceptance["register_file"]

        def fail_after_registration(method, path, *, headers, data):
            self.assertEqual((method, path), ("POST", "/api/files/init"))
            self.assertIn('"filename": "bap-acceptance-0123456789abcdef.bin"', data.decode())
            self.assertIn("bap-acceptance-0123456789abcdef.bin", output.getvalue())
            raise TimeoutError()

        owner = SimpleNamespace(request=fail_after_registration)
        with patch("sys.stdout", StringIO()) as output, patch("secrets.token_hex", return_value="0123456789abcdef"):
            with self.assertRaises(TimeoutError):
                register(owner, {}, 1048576)

    def test_concurrent_failure_preserves_successful_sibling_request_ids(self):
        check = acceptance["check_concurrent_http2"]
        timing = acceptance["TransferTiming"]

        def upload(owner, path, ca_bundle, headers, source, *, rate_limit):
            if path.endswith("first"):
                raise AcceptanceFailure("HTTP 503 (request ID r_failed)")
            return timing(0, 2, "r_successful_upload")

        records = iter((file_id, f"/storage/files/{file_id}") for file_id in ("first", "second"))
        replacements = {
            "write_bulk_payload": lambda source: (b"digest", b"suffix"),
            "register_file": lambda owner, headers, size: next(records),
            "bulk_upload": upload,
            "bulk_download": lambda *args, **kwargs: timing(0, 2, "r_successful_download"),
        }
        with patch.dict(check.__globals__, replacements), patch("sys.stdout", StringIO()) as output:
            with self.assertRaisesRegex(AcceptanceFailure, "r_failed"):
                check(None, {}, None, Path("fixture"), "/storage/files/read", b"digest")
            self.assertIn("request ID r_successful_upload", output.getvalue())
            self.assertEqual(output.getvalue().count("request ID r_successful_download"), 2)

    def test_http2_event_stream_requires_its_media_type_and_unbuffered_output(self):
        transfer = acceptance["http2_transfer"]
        client = acceptance["TestClient"]("https://acceptance.example", None)
        for media_type in (b"text/event-stream; charset=utf-8", b"application/json"):
            reply = CompletedProcess([], 0, b"", b"2\n200\n0\n\n\n\n" + media_type + b"\n")
            with self.subTest(media_type=media_type), patch("subprocess.run", return_value=reply) as curl:
                if media_type == b"application/json":
                    with self.assertRaisesRegex(AcceptanceFailure, "unexpected Content-Type"):
                        transfer(client, "/api/stream/events", 200, 100, None, stream_content_type=b"text/event-stream")
                else:
                    transfer(client, "/api/stream/events", 200, 100, None, stream_content_type=b"text/event-stream")
                self.assertIn("--no-buffer", curl.call_args.args[0])

    def test_event_stream_rejects_a_complete_response_delivered_in_one_write(self):
        check = acceptance["check_sse"]
        client = acceptance["TestClient"]("https://acceptance.example", None)
        ticks = "".join(f'id: {i}\nevent: tick\ndata: {{"tick": {i}}}\n\n' for i in range(20))
        buffered = (ticks + "event: done\ndata: {}\n\n").encode()

        def transfer(*args, output, **kwargs):
            output.write(buffered)
            output.flush()

        with patch.dict(check.__globals__, {"http2_get": lambda *args: None, "http2_transfer": transfer}):
            with self.assertRaisesRegex(AcceptanceFailure, "first event within 2 seconds before completion"):
                check(client, client, None)
