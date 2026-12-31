import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

from ferryman import config, registry, versions
from ferryman.deployer import read_variable, write_variable

APP = """
image = "registry.example.com/team/web"
compose_file = "{root}/web/compose.yml"
project = "web"
service = "app"
image_variable = "WEB_IMAGE"
"""
SIGNATURE = """
[signature]
key = "/keys/web.pub"
annotations = { version = "{tag}" }
"""


class VersionTest(unittest.TestCase):
    def test_newest_compares_numbers_and_ignores_other_tags(self):
        self.assertEqual(versions.newest(["v1.9.0", "v1.10.0", "latest", "2.0.0-rc.1"]), "v1.10.0")
        self.assertIsNone(versions.newest(["latest", "sha256-abc.sig"]))

    def test_tag_of_needs_the_same_image(self):
        image = "localhost:5000/web"
        self.assertEqual(versions.tag_of(image, f"{image}:1.2.3@sha256:00"), "1.2.3")
        self.assertIsNone(versions.tag_of(image, "localhost:5000/webs:1.2.3"))


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "apps.d").mkdir()
        (self.root / "web").mkdir()

    def load(self, text):
        (self.root / "apps.d" / "web.toml").write_text(text.replace("{root}", str(self.root)))
        return config.load(self.root)[1][0]

    def test_a_signature_rule_is_required(self):
        with self.assertRaisesRegex(config.ConfigError, "signature"):
            self.load(APP)

    def test_the_signature_must_be_tied_to_the_tag(self):
        with self.assertRaisesRegex(config.ConfigError, "tag"):
            self.load(APP + '[signature]\nkey = "/keys/web.pub"\n')

    def test_unknown_settings_are_refused(self):
        with self.assertRaisesRegex(config.ConfigError, "helth"):
            self.load("helth = 1\n" + APP + SIGNATURE)

    def test_changing_the_variable_keeps_the_rest_of_the_file(self):
        app = self.load(APP + SIGNATURE)
        app.env_file.write_text("# note\nWEB_IMAGE_OLD=x\nWEB_IMAGE='a'\nPORT=80\n")
        app.env_file.chmod(0o600)
        write_variable(app, "b")
        self.assertEqual(read_variable(app), "b")
        self.assertEqual(
            app.env_file.read_text(), "# note\nWEB_IMAGE_OLD=x\nPORT=80\nWEB_IMAGE=b\n"
        )
        self.assertEqual(app.env_file.stat().st_mode & 0o777, 0o600)
        write_variable(app, "")
        self.assertEqual(read_variable(app), "")


class ExampleTest(unittest.TestCase):
    def test_the_example_configuration_is_valid(self):
        settings, apps = config.load(Path(__file__).parent.parent / "examples")
        self.assertEqual(settings.interval_seconds, 60)
        self.assertEqual(apps[0].name, "web")


class RegistryTest(unittest.TestCase):
    def test_tags_are_read_from_every_page(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                second = "last=1.0.0" in self.path
                self.send_response(200)
                if not second:
                    self.send_header("Link", '</v2/web/tags/list?n=1&last=1.0.0>; rel="next"')
                self.end_headers()
                self.wfile.write(json.dumps({"tags": ["1.1.0" if second else "1.0.0"]}).encode())

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(registry.tags(f"127.0.0.1:{server.server_port}/web"), ["1.0.0", "1.1.0"])


if __name__ == "__main__":
    unittest.main()
