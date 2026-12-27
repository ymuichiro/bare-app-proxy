import io
import json
from pathlib import Path
import runpy
import tarfile
from tempfile import TemporaryDirectory
import unittest


script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/image-acceptance.py"))
inspect_saved_image = script["inspect_saved_image"]
KEY_MARKER = b"-----BEGIN " + b"PRIVATE KEY-----\n"


def add_file(archive, name, content):
    entry = tarfile.TarInfo(name)
    entry.size = len(content)
    archive.addfile(entry, io.BytesIO(content))


def layer_blob(files, mode):
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode=mode) as archive:
        for name, content in files.items():
            add_file(archive, name, content)
    return layer.getvalue()


class ImageAcceptanceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.image = Path(temp.name) / "image.tar"

    def write_image(self, layers, *, env=None, labels=None, history=(), manifest_count=1):
        names = [f"layer-{index}.tar" for index in range(len(layers))]
        manifest = [{"Config": "config.json", "Layers": names}]
        with tarfile.open(self.image, "w") as archive:
            add_file(archive, "manifest.json", json.dumps(manifest * manifest_count).encode())
            settings = {"Env": env, "Labels": labels}
            add_file(archive, "config.json", json.dumps({"config": settings, "history": history}).encode())
            for index, (name, layer) in enumerate(zip(names, layers)):
                mode = "w" if index == 0 else "w:gz"
                add_file(archive, name, layer_blob(layer, mode))

    def test_clean_layers_allow_system_certificates_and_binary_format_strings(self):
        self.write_image([
            {"etc/ssl/certs/fixture.pem": b"public certificate",
             "usr/lib/fixture.so": b"\0" + KEY_MARKER.rstrip() + b"\0"},
            {"app/public/index.html": b"fixture"},
        ], env=["PATH=/usr/bin", "AWS_SECRET_ACCESS_KEY="])
        self.assertEqual(inspect_saved_image(self.image), 2)

    def test_rejects_local_state_even_if_later_layer_removes_it(self):
        self.write_image([{"app/.local/fixture": b"synthetic"}, {"app/.wh..local": b""}])
        with self.assertRaisesRegex(ValueError, "local state or build output in layer 1"):
            inspect_saved_image(self.image)

    def test_rejects_pebble_even_if_later_layer_removes_it(self):
        self.write_image([{"usr/bin/pebble": b"synthetic"}, {"usr/bin/.wh.pebble": b""}])
        with self.assertRaisesRegex(ValueError, "unused Pebble supervisor in layer 1"):
            inspect_saved_image(self.image)

    def test_rejects_local_tls_path_and_credential_directory(self):
        for name in ("run/bap/tls/cert.pem", "root/.aws/credentials", "workspace/.env.production",
                     "app/node_modules/generated.js", "app/test.sqlite"):
            with self.subTest(name=name):
                self.write_image([{name: b"synthetic placeholder"}])
                with self.assertRaisesRegex(ValueError, "local state or build output"):
                    inspect_saved_image(self.image)

    def test_rejects_key_header_split_between_read_buffers(self):
        prefix = b"x" * (script["READ_SIZE"] - 6) + b"\n"
        self.write_image([{}, {"app/public/ordinary.txt": prefix + KEY_MARKER + b"synthetic"}])
        with self.assertRaisesRegex(ValueError, "private key header in layer 2"):
            inspect_saved_image(self.image)

    def test_rejects_deployment_credentials_in_metadata_without_printing_values(self):
        self.write_image([{}], env=["AWS_SECRET_ACCESS_KEY=synthetic-fixture-value"])
        with self.assertRaisesRegex(ValueError, "embedded deployment credential") as error:
            inspect_saved_image(self.image)
        self.assertNotIn("synthetic-fixture-value", str(error.exception))

    def test_rejects_key_header_in_build_history(self):
        self.write_image([{}], history=[{"created_by": KEY_MARKER.decode()}])
        with self.assertRaisesRegex(ValueError, "private key header in image metadata"):
            inspect_saved_image(self.image)

    def test_rejects_credential_assignments_in_build_history_without_printing_values(self):
        marker = "synthetic-history-value"
        for command in (f"ARG AWS_SECRET_ACCESS_KEY={marker}",
                        f'RUN |1 AWS_SECRET_ACCESS_KEY="{marker}" /bin/true # buildkit'):
            with self.subTest(command=command):
                self.write_image([{}], env=["AWS_SECRET_ACCESS_KEY="],
                                 history=[{"created_by": command}])
                with self.assertRaisesRegex(ValueError, "deployment credential in image history .*AWS_SECRET_ACCESS_KEY") as error:
                    inspect_saved_image(self.image)
                self.assertNotIn(marker, str(error.exception))

    def test_allows_empty_history_assignments_and_ordinary_references(self):
        self.write_image([{}], history=[
            {"created_by": "ARG AWS_SECRET_ACCESS_KEY"},
            {"created_by": 'ENV AWS_SECRET_ACCESS_KEY="" # buildkit'},
            {"created_by": "ENV OIDC_CLIENT_SECRET= # buildkit"},
            {"created_by": "RUN echo $AWS_SECRET_ACCESS_KEY"},
            {"created_by": "ARG NOT_AWS_SECRET_ACCESS_KEY=fixture"},
            {"empty_layer": True},
        ])
        self.assertEqual(inspect_saved_image(self.image), 1)

    def test_rejects_credential_label_without_printing_value(self):
        self.write_image([{}], labels={"AWS_SESSION_TOKEN": "synthetic-label-value"})
        with self.assertRaisesRegex(ValueError, "deployment credential in image label .*AWS_SESSION_TOKEN") as error:
            inspect_saved_image(self.image)
        self.assertNotIn("synthetic-label-value", str(error.exception))

    def test_rejects_malformed_metadata_and_empty_layer_list(self):
        self.write_image([{}], env="AWS_SECRET_ACCESS_KEY=synthetic")
        with self.assertRaisesRegex(ValueError, "malformed image environment"):
            inspect_saved_image(self.image)
        self.write_image([{}], labels=["not-a-label-map"])
        with self.assertRaisesRegex(ValueError, "malformed image labels"):
            inspect_saved_image(self.image)
        self.write_image([{}], history=[{"created_by": ["not-a-string"]}])
        with self.assertRaisesRegex(ValueError, "malformed image history"):
            inspect_saved_image(self.image)
        self.write_image([])
        with self.assertRaisesRegex(ValueError, "no filesystem layers"):
            inspect_saved_image(self.image)

    def test_rejects_empty_or_multi_image_manifests(self):
        for count in (0, 2):
            with self.subTest(count=count):
                self.write_image([{}], manifest_count=count)
                with self.assertRaisesRegex(ValueError, "must describe one image"):
                    inspect_saved_image(self.image)


if __name__ == "__main__":
    unittest.main()
