import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path

from ferryman import config, tools
from ferryman.deployer import Deployer, Refused, read_variable
from ferryman.notify import notifier
from ferryman.state import State, lock

log = logging.getLogger("ferryman")


def _arguments():
    parser = argparse.ArgumentParser(prog="ferryman")
    parser.add_argument("--config", default="/etc/ferryman")
    parser.add_argument("--state", default="/var/lib/ferryman")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="check every app on a schedule")
    commands.add_parser("once", help="check every app one time")
    commands.add_parser("status", help="show what is deployed, held and blocked")
    commands.add_parser("config", help="check the configuration files")
    commands.add_parser("alive", help="fail when the schedule has stopped")
    for name, text in (
        ("retry", "try blocked versions again"),
        ("rollback", "return to the previous version"),
    ):
        commands.add_parser(name, help=text).add_argument("app")
    for name, text in (
        ("approve", "allow a version with a changed DB schema"),
        ("proceed", "deploy a version here without waiting for the other servers"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("app")
        command.add_argument("tag")
    return parser.parse_args()


def _check_all(settings, apps, state_directory):
    notify = notifier(settings.webhook_url_file)
    for app in apps:
        with lock(state_directory):
            try:
                Deployer(app, settings, state_directory, notify).check()
            except Exception:
                log.exception("%s: unexpected error", app.name)


def _run(settings, apps, state_directory):
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    log.info("watching %s", ", ".join(app.name for app in apps))
    while not stop.is_set():
        _check_all(settings, apps, state_directory)
        (Path(state_directory) / "heartbeat").touch()
        stop.wait(settings.interval_seconds)
    return 0


def _alive(settings, apps, state_directory):
    longest = sum(2 * app.health_timeout_seconds + 3600 for app in apps)
    heartbeat = Path(state_directory) / "heartbeat"
    age = time.time() - heartbeat.stat().st_mtime if heartbeat.exists() else 0
    return int(age > settings.interval_seconds + longest)


def _status(apps, state_directory):
    for app in apps:
        state = State(state_directory, app.name)
        print(f"{app.name}: {read_variable(app) or '(not deployed)'}")
        if state["held"]:
            print(f"  on hold: {state['held']}")
        if (state["waiting"] or {}).get("reason"):
            print(f"  waiting: {state['waiting']['new']} ({state['waiting']['reason']})")
        for tag, reason in state["blocked"].items():
            print(f"  blocked: {tag} ({reason})")
        if state["problem"]:
            print("  problem: see the log")


def main():
    options = _arguments()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout
    )
    try:
        settings, apps = config.load(options.config)
    except config.ConfigError as error:
        print(f"ferryman: {error}", file=sys.stderr)
        return 2
    if options.command == "run":
        return _run(settings, apps, options.state)
    if options.command == "alive":
        return _alive(settings, apps, options.state)
    if options.command == "once":
        _check_all(settings, apps, options.state)
        return 0
    if options.command == "status":
        _status(apps, options.state)
        return 0
    if options.command == "config":
        print(f"ok: {', '.join(app.name for app in apps)}")
        return 0
    app = next((app for app in apps if app.name == options.app), None)
    if not app:
        print(f"ferryman: no app named '{options.app}'", file=sys.stderr)
        return 2
    with lock(options.state):
        deployer = Deployer(app, settings, options.state, notifier(settings.webhook_url_file))
        try:
            if options.command == "approve":
                deployer.approve(options.tag)
            elif options.command == "proceed":
                deployer.proceed(options.tag)
            elif options.command == "retry":
                deployer.retry()
            elif not deployer.rollback():
                return 1
        except (Refused, tools.ToolError) as error:
            print(f"ferryman: {error}", file=sys.stderr)
            return 1
    return 0
