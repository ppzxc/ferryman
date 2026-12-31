import contextlib
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from ferryman import config, registry, rollout, tools
from ferryman.deployer import Deployer, Refused, read_variable, write_variable

IMAGE = "registry.example.com/web"


class Server:
    """One host: its app answers over HTTP, and Docker is replaced by a few attributes."""

    def __init__(self, test, name):
        self.name = name
        self.version = "1.0.0"
        self.up = True
        self.broken = set()  # versions that never become healthy here
        self.backups = []
        self.messages = []
        self.headers = {}
        self.root = Path(test.root) / name
        self.root.mkdir()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                outer.headers = dict(self.headers)
                self.send_response(200 if outer.up else 503)
                self.end_headers()
                body = {"status": "UP" if outer.up else "DOWN", "version": outer.version}
                self.wfile.write(json.dumps(body).encode())

        http_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=http_server.serve_forever, args=(0.01,), daemon=True).start()
        test.addCleanup(http_server.server_close)
        test.addCleanup(http_server.shutdown)
        self.url = f"http://127.0.0.1:{http_server.server_port}/ready"

    def configure(self, after, peers, backup=False):
        self.app = config.App(
            name="web",
            image=IMAGE,
            compose_file=str(self.root / "compose.yml"),
            project="web",
            service="app",
            image_variable="WEB_IMAGE",
            schema_path="/schema",
            signature=config.Signature(key="/k", annotations={"version": "{tag}"}),
            backup=mock.Mock() if backup else None,
            rollout=config.Rollout(self.url, after, peers, stable_seconds=120)
            if after or peers
            else None,
        )
        write_variable(self.app, reference("1.0.0"))


def reference(tag):
    return f"{IMAGE}:{tag}@sha256:{tag}"


class RolloutTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = temporary.name
        self.now = 1000.0
        self.backup_seconds = 1
        self.tags = ["1.0.0"]
        self.changed_schema = set()
        self.first, self.second, self.third = (Server(self, n) for n in ("a", "b", "c"))
        self.servers = [self.first, self.second, self.third]
        a, b, c = (server.url for server in self.servers)
        self.first.configure([], [b, c], backup=True)
        self.second.configure([a], [c])
        self.third.configure([a, b], [])

    def back_up(self, server, tag):
        server.backups.append(tag)
        self.now += self.backup_seconds

    @contextlib.contextmanager
    def docker_of(self, server):
        def up(app):
            tag = read_variable(app).split("@")[0].rsplit(":", 1)[1]
            server.version = tag
            server.up = tag not in server.broken
            if not server.up:
                raise tools.ToolError("unhealthy")

        def fingerprint(image, _):
            return any(f":{tag}@" in image for tag in self.changed_schema)

        with (
            mock.patch.object(registry, "tags", lambda _: self.tags),
            mock.patch.object(registry, "digest", lambda _, tag: f"sha256:{tag}"),
            mock.patch.multiple(
                tools,
                verify_signature=mock.DEFAULT,
                pull=mock.DEFAULT,
                remove_image=mock.DEFAULT,
                up=up,
                directory_fingerprint=fingerprint,
                service_config=lambda app: {"image": read_variable(app)},
                has_health_check=lambda *_: True,
                back_up=lambda _, tag: self.back_up(server, tag),
            ),
        ):
            settings = config.Settings(alert_after_seconds=0)
            yield Deployer(
                server.app, settings, server.root, server.messages.append, lambda: self.now
            )

    def check(self, *servers, seconds=60):
        self.now += seconds
        for server in servers or self.servers:
            with self.docker_of(server) as deployer:
                deployer.check()

    def versions(self):
        return [server.version for server in self.servers]

    def test_servers_change_one_at_a_time_and_only_the_first_makes_a_backup(self):
        self.tags.append("1.1.0")
        seen = []
        for _ in range(12):
            self.check()
            if self.versions() not in seen:
                seen.append(self.versions())
        self.assertEqual(
            seen,
            [
                ["1.1.0", "1.0.0", "1.0.0"],
                ["1.1.0", "1.1.0", "1.0.0"],
                ["1.1.0", "1.1.0", "1.1.0"],
            ],
        )
        self.assertEqual([server.backups for server in self.servers], [["1.1.0"], [], []])

    def test_a_failure_on_the_first_server_stops_the_others(self):
        self.first.broken.add("1.1.0")
        self.tags.append("1.1.0")
        for _ in range(15):
            self.check()
        self.assertEqual(self.versions(), ["1.0.0"] * 3)
        self.assertEqual(sum("ferryman proceed web 1.1.0" in m for m in self.second.messages), 1)

    def test_a_failure_on_the_second_server_stops_the_third(self):
        self.second.broken.add("1.1.0")
        self.tags.append("1.1.0")
        for _ in range(15):
            self.check()
        self.assertEqual(self.versions(), ["1.1.0", "1.0.0", "1.0.0"])

    def test_no_server_changes_while_another_is_down(self):
        self.third.up = False
        self.tags.append("1.1.0")
        self.check(self.first)
        self.assertEqual(self.first.version, "1.0.0")
        self.assertEqual(self.first.backups, [])
        self.third.up = True
        self.check(self.first)
        self.assertEqual(self.first.version, "1.1.0")

    def test_a_server_lost_during_the_backup_stops_the_swap(self):
        self.tags.append("1.1.0")
        with self.docker_of(self.first) as deployer:
            tools.back_up = lambda *_: setattr(self.third, "up", False)
            deployer.check()
        self.assertEqual(self.first.version, "1.0.0")

    def test_a_fix_gets_through_when_every_server_is_down(self):
        for server in self.servers:
            server.up = False
        self.tags.append("1.1.0")
        for _ in range(12):
            self.check()
        self.assertEqual(self.versions(), ["1.1.0"] * 3)

    def test_a_person_can_skip_the_wait_for_one_version(self):
        self.third.up = False
        self.tags.append("1.1.0")
        with self.docker_of(self.first) as deployer, self.assertRaises(Refused):
            deployer.proceed("1.1.0")
        self.check(self.first)
        with self.docker_of(self.first) as deployer:
            deployer.proceed("1.1.0")
        self.check(self.first)
        self.assertEqual(self.first.version, "1.1.0")
        self.tags.append("1.2.0")
        self.check(self.first)
        self.assertEqual(self.first.version, "1.1.0")

    def test_the_wait_starts_again_after_any_break(self):
        self.first.version = "1.1.0"
        self.tags.append("1.1.0")
        self.check(self.second)
        self.first.up = False
        self.check(self.second)
        self.first.up = True
        self.check(self.second)
        self.check(self.second)
        self.assertEqual(self.second.version, "1.0.0")
        self.check(self.second)
        self.assertEqual(self.second.version, "1.1.0")

    def test_the_wait_starts_again_when_the_version_changes(self):
        self.first.version = "1.1.0"
        self.tags.append("1.1.0")
        self.check(self.second)
        self.check(self.second)
        self.first.version = "1.2.0"
        self.tags.append("1.2.0")
        self.check(self.second)
        self.check(self.second)
        self.assertEqual(self.second.version, "1.0.0")
        self.check(self.second)
        self.assertEqual(self.second.version, "1.2.0")

    def test_time_without_a_look_does_not_count(self):
        self.first.version = "1.1.0"
        self.tags.append("1.1.0")
        self.check(self.second)
        self.check(self.second, seconds=3600)
        self.assertEqual(self.second.version, "1.0.0")

    def test_one_approval_on_the_first_server_is_enough_for_a_changed_schema(self):
        self.changed_schema.add("1.1.0")
        self.tags.append("1.1.0")
        for _ in range(5):
            self.check()
        self.assertEqual(self.versions(), ["1.0.0"] * 3)
        with self.docker_of(self.first) as deployer:
            deployer.approve("1.1.0")
        for _ in range(12):
            self.check()
        self.assertEqual(self.versions(), ["1.1.0"] * 3)

    def test_skipping_the_wait_does_not_skip_the_schema_approval(self):
        self.changed_schema.add("1.1.0")
        self.tags.append("1.1.0")
        self.check(self.second)
        with self.docker_of(self.second) as deployer:
            deployer.proceed("1.1.0")
        self.check(self.second)
        self.assertEqual(self.second.version, "1.0.0")
        with self.docker_of(self.second) as deployer:
            deployer.approve("1.1.0")
        self.check(self.second)
        self.assertEqual(self.second.version, "1.1.0")

    def test_an_alert_follows_when_the_server_before_goes_back(self):
        self.tags.append("1.1.0")
        for _ in range(5):
            self.check(self.first, self.second)
        self.assertEqual(self.second.version, "1.1.0")
        with self.docker_of(self.first) as deployer:
            deployer.rollback()
        before = len(self.second.messages)
        self.check()
        self.check()
        self.assertEqual(self.versions(), ["1.0.0", "1.1.0", "1.0.0"])
        self.assertEqual(len(self.second.messages), before + 1)
        self.assertIn("ferryman rollback web", self.second.messages[-1])

        self.first.up = False
        self.check(self.second)
        self.first.up = True
        self.check(self.second)
        self.assertEqual(len(self.second.messages), before + 1)

    def test_an_interrupted_swap_is_kept_when_the_new_version_is_healthy(self):
        old, new = reference("1.0.0"), reference("1.1.0")
        for up, wanted in ((True, "1.1.0"), (False, "1.0.0")):
            with self.subTest(up=up), self.docker_of(self.first) as deployer:
                deployer.state.update(pending={"old": old, "new": new}, blocked={})
                write_variable(self.first.app, new)
                self.first.version, self.first.up = "1.1.0", up
                deployer.recover()
                self.assertEqual(self.first.version, wanted)
                self.assertIsNone(deployer.state["pending"])

    def test_an_interrupted_manual_rollback_is_not_taken_for_a_deployment(self):
        old, new = reference("1.1.0"), reference("1.0.0")
        with self.docker_of(self.first) as deployer:
            deployer.state.update(pending={"old": old, "new": new})
            deployer.recover()
        self.assertEqual(self.first.version, "1.1.0")
        self.assertEqual(read_variable(self.first.app), old)

    def test_a_long_backup_does_not_restart_the_wait(self):
        self.second.configure([self.first.url], [], backup=True)
        self.backup_seconds = 1000
        self.first.version = "1.1.0"
        self.tags.append("1.1.0")
        for _ in range(4):
            self.check(self.second)
        self.assertEqual((self.second.version, self.second.backups), ("1.1.0", ["1.1.0"]))

    def test_an_empty_first_server_asks_before_it_touches_a_shared_db(self):
        write_variable(self.first.app, "")
        self.first.up = False
        self.tags.append("1.1.0")
        for _ in range(8):
            self.check()
        self.assertEqual(self.versions(), ["1.0.0"] * 3)
        self.assertIn("ferryman approve web 1.1.0", self.first.messages[0])
        with self.docker_of(self.first) as deployer:
            deployer.approve("1.1.0")
        for _ in range(12):
            self.check()
        self.assertEqual(self.versions(), ["1.1.0"] * 3)

    def test_without_the_section_nothing_is_asked_of_other_servers(self):
        self.first.configure([], [])
        self.second.up = self.third.up = False
        self.tags.append("1.1.0")
        self.check(self.first)
        self.assertEqual(self.first.version, "1.1.0")


class HealthAnswerTest(unittest.TestCase):
    def ask(self, code, body, **settings):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body.encode())

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/ready"
        # A proxy from the environment must not be used.
        with mock.patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
            return rollout.version_at(config.Rollout("http://own/", [url], **settings), url)

    def test_only_a_healthy_answer_with_a_version_counts(self):
        self.assertEqual(self.ask(200, '{"status":"UP","version":"0.2.0"}'), "0.2.0")
        for code, body in (
            (503, '{"status":"DOWN","version":"0.2.0"}'),
            (200, '{"status":"DOWN","version":"0.2.0"}'),
            (200, '{"status":"UP"}'),
            (200, '{"status":"UP","version":3}'),
            (200, '{"status":"UP","version":"latest"}'),
            (200, "[]"),
            (200, "<html>"),
            (401, ""),
        ):
            with self.subTest(code=code, body=body):
                self.assertIsNone(self.ask(code, body))

    def test_the_fields_can_be_named(self):
        answer = '{"state":"ok","build":"1.2.3"}'
        names = {"status_field": "state", "healthy_status": "ok", "version_field": "build"}
        self.assertEqual(self.ask(200, answer, **names), "1.2.3")
        names["status_field"] = ""
        self.assertEqual(self.ask(200, '{"build":"1.2.3"}', **names), "1.2.3")

    def test_a_closed_port_is_not_healthy(self):
        rule = config.Rollout("http://own/", ["http://127.0.0.1:1/"])
        self.assertIsNone(rollout.version_at(rule, rule.after[0]))

    def test_wrong_settings_are_refused(self):
        for table in (
            {},
            {"after": ["http://a/"]},
            {"own": "http://a/"},
            {"own": "http://a/", "after": "http://b/"},
            {"own": "http://a/", "after": ["b:80"]},
            {"own": "http://a/", "peers": ["http://a/"]},
        ):
            with self.subTest(table=table), self.assertRaises(config.ConfigError):
                config._build(config.Rollout, table, "web.toml")


if __name__ == "__main__":
    unittest.main()
