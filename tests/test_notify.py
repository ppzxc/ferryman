import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

from ferryman import config
from ferryman.notify import notifier

MESSAGE = "[web] 1.2.3 배포를 마쳤습니다."


class NotifyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.received = received = []
        self.reply = reply = {"status": 200, "location": ""}

        class Webhook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                received.append((self.path, self.headers, body))
                self.send_response(reply["status"])
                if reply["location"]:
                    self.send_header("Location", reply["location"])
                self.end_headers()

            def do_GET(self):
                received.append((self.path, self.headers, ""))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Webhook)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{server.server_port}"

    def secret(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")
        return str(self.root / name)

    def send(self, **settings):
        url = self.secret("url", f"{self.address}/hook-secret\n")
        notifier(config.Settings(webhook_url_file=url, **settings))(MESSAGE)

    def test_json_is_the_default(self):
        self.send()
        [(path, headers, body)] = self.received
        self.assertEqual(path, "/hook-secret")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body), {"text": MESSAGE})

    def test_text_sends_the_bare_message_with_the_header(self):
        header = self.secret("header", "X-Token: abc:def\n")
        self.send(webhook_format="text", webhook_header_file=header)
        [(_, headers, body)] = self.received
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(headers["X-Token"], "abc:def")
        self.assertEqual(body, MESSAGE)

    def test_a_redirect_is_not_followed(self):
        self.reply.update(status=302, location=f"{self.address}/elsewhere")
        with self.assertLogs("ferryman", "ERROR"):
            self.send(webhook_header_file=self.secret("header", "X-Token: abc"))
        self.assertEqual([path for path, _, _ in self.received], ["/hook-secret"])

    def test_a_failure_is_logged_without_secrets(self):
        self.reply.update(status=500)
        bad_headers = ("no-colon-secret", ": secret", "X-Token:", "X-Token: secret\nX-Other: b")
        for text in ("X-Token: secret", *bad_headers):
            with self.subTest(text=text), self.assertLogs("ferryman", "ERROR") as logs:
                self.send(webhook_header_file=self.secret("header", text))
            self.assertIn("notification failed", logs.output[0])
            self.assertNotIn("secret", "".join(logs.output))
        self.assertEqual(len(self.received), 1)

    def test_a_bad_address_does_not_stop_a_deployment(self):
        for address in ("http://bad host/secret", "not-an-address", "http://127.0.0.1:x/"):
            url = self.secret("url", address)
            with self.subTest(address=address), self.assertLogs("ferryman", "ERROR"):
                notifier(config.Settings(webhook_url_file=url))(MESSAGE)

    def test_wrong_settings_are_refused(self):
        with self.assertRaisesRegex(config.ConfigError, "webhook_format"):
            config.Settings(webhook_format="xml")
        with self.assertRaisesRegex(config.ConfigError, "webhook_url_file"):
            config.Settings(webhook_header_file="/header")


if __name__ == "__main__":
    unittest.main()
