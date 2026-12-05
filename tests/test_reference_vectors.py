"""Reference arithmetic only. Rust uses the same golden values but is unexecuted."""
import hashlib
import hmac
import json
from pathlib import Path
import struct
import unittest


def encoded(domain, fields):
    data = domain.encode() + b"\0"
    for field in fields:
        value = field.encode()
        data += struct.pack(">I", len(value)) + value
    return data


class ReferenceVectors(unittest.TestCase):
    def test_identity_and_object_golden_vectors(self):
        vectors = json.loads((Path(__file__).parent / "vectors.json").read_text())
        for vector in vectors:
            with self.subTest(kind=vector["kind"], fields=vector["fields"]):
                domain = "bare-app-proxy/" + ("principal" if vector["kind"] == "principal" else "object") + "/v1"
                value = hashlib.sha256(encoded(domain, vector["fields"])).hexdigest()
                self.assertEqual(("p1_" if vector["kind"] == "principal" else "") + value, vector["expected"])

    def test_field_boundaries_are_not_ambiguous(self):
        self.assertNotEqual(encoded("d", ["ab", "c"]), encoded("d", ["a", "bc"]))
        self.assertNotEqual(encoded("d", ["a", "b"]), encoded("e", ["a", "b"]))

    def test_aws_published_get_signature(self):
        empty = hashlib.sha256(b"").hexdigest()
        headers = {"host":"examplebucket.s3.amazonaws.com", "range":"bytes=0-9", "x-amz-date":"20130524T000000Z", "x-amz-content-sha256":empty}
        names = ";".join(sorted(headers))
        lines = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
        canonical = f"GET\n/test.txt\n\n{lines}\n{names}\n{empty}"
        scope = "20130524/us-east-1/s3/aws4_request"
        signing = f"AWS4-HMAC-SHA256\n20130524T000000Z\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
        key = b"AWS4wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        for segment in ("20130524", "us-east-1", "s3", "aws4_request"):
            key = hmac.new(key, segment.encode(), hashlib.sha256).digest()
        self.assertEqual(hmac.new(key, signing.encode(), hashlib.sha256).hexdigest(),
                         "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")
