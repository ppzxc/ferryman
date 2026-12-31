import logging
import re
import time

from ferryman import registry, rollout, tools, versions
from ferryman.state import State, write_atomic

log = logging.getLogger("ferryman")


class Refused(Exception):
    pass


def read_variable(app):
    if not app.env_file.exists():
        return ""
    pattern = re.compile(rf"\s*(?:export\s+)?{app.image_variable}\s*=(.*)")
    value = ""
    for line in app.env_file.read_text(encoding="utf-8").splitlines():
        if match := pattern.fullmatch(line):
            value = match.group(1).strip().strip("\"'")
    return value


def write_variable(app, value):
    pattern = re.compile(rf"\s*(?:export\s+)?{app.image_variable}\s*=")
    text = app.env_file.read_text(encoding="utf-8") if app.env_file.exists() else ""
    lines = [line for line in text.splitlines() if not pattern.match(line)]
    if value:
        lines.append(f"{app.image_variable}={value}")
    write_atomic(app.env_file, "".join(f"{line}\n" for line in lines), mode=0o640)


class Deployer:
    def __init__(self, app, settings, state_directory, notify, clock=time.time):
        self.app = app
        self.settings = settings
        self.state = State(state_directory, app.name)
        self.notify = notify
        self.clock = clock

    def current_tag(self):
        reference = read_variable(self.app)
        if not reference:
            return None
        tag = versions.tag_of(self.app.image, reference)
        if not tag or not versions.parse(tag):
            raise Refused(f"{self.app.env_file}: {self.app.image_variable} is not a release image")
        return tag

    def check(self):
        """Runs one cycle. Problems found before the swap leave the running app untouched."""
        try:
            self.recover()
            self._check()
        except (registry.RegistryError, tools.ToolError, Refused, OSError) as error:
            self._report_problem(str(error))
        else:
            if (self.state["problem"] or {}).get("sent"):
                self._tell("정상으로 돌아왔습니다.")
            if self.state["problem"]:
                self.state.update(problem=None)

    def _check(self):
        current = self.current_tag()
        self._compare_with_earlier_servers(current)
        tag = versions.newest(registry.tags(self.app.image))
        if not tag or tag in self.state["blocked"]:
            return
        if current and versions.parse(tag) <= versions.parse(current):
            return
        self._deploy(tag)

    def _deploy(self, tag):
        app = self.app
        digest = registry.digest(app.image, tag)
        tools.verify_signature(app, tag, digest)
        new = f"{app.image}:{tag}@{digest}"
        old = read_variable(app)
        # The earlier servers held this version until its DB schema was approved.
        follows = app.rollout and app.rollout.after and self.state["proceed"] != new
        if follows and self._must_wait(new):
            return
        if not follows and self.state["held"] == new and self.state["approved"] != new:
            return
        tools.pull(new)
        if not follows and self._schema_changed(old, new) and self.state["approved"] != new:
            self.state.update(held=new)
            reason = "DB 구조가 바뀐 버전입니다" if old else "DB 구조를 비교할 이전 버전이 없습니다"
            self._tell(
                f"{tag} 배포를 멈췄습니다. {reason}. "
                f"DB를 먼저 변경한 뒤 `ferryman approve {app.name} {tag}`를 실행하세요."
            )
            return
        self._require_usable_compose(old, new)
        if self._must_wait(new):
            return
        if app.backup:
            log.info("%s: backup %s", app.name, tools.back_up(app, tag))
            # A backup can take long enough for another server to go down.
            if self._must_wait(new, after_backup=True):
                return
        if self._swap(old, new):
            self._accept(old, new)

    def _accept(self, old, new):
        images = [image for image in self.state["images"] if image != new] + [new]
        self.state.update(previous=old, held="", approved="", images=images)
        self.state.update(waiting=None, proceed="", pending=None)
        self._tell(f"{versions.tag_of(self.app.image, new)} 배포를 마쳤습니다.")
        self._remove_old_images()

    def _must_wait(self, new, after_backup=False):
        rule = self.app.rollout
        if not rule or self.state["proceed"] == new:
            return False
        tag = versions.tag_of(self.app.image, new)
        now = self.clock()
        waiting = self.state["waiting"]
        if not waiting or waiting["new"] != new:
            waiting = {"new": new, "since": now, "sent": False, "good": None, "seen": now}
        reason = rollout.obstacle(rule, tag)
        # A gap between two looks, such as a restart of ferryman, is not proof of health.
        gap = now - waiting["seen"] > max(180, 3 * self.settings.interval_seconds)
        if reason or (gap and not after_backup):
            waiting = waiting | {"good": None}
        if not reason:
            if waiting["good"] is None:
                waiting = waiting | {"good": now}
            if not rule.after or now - waiting["good"] >= rule.stable_seconds:
                self.state.update(waiting=waiting | {"seen": now, "reason": ""})
                return False
            reason = f"앞 서버가 {rule.stable_seconds}초 동안 정상인지 지켜보고 있습니다"
        if reason != waiting.get("reason"):
            log.info("%s: %s waits: %s", self.app.name, tag, reason)
        if not waiting["sent"] and now - waiting["since"] >= rule.alert_after_seconds:
            self._tell(
                f"{tag} 배포를 기다리고 있습니다. {reason}. 기다리지 않고 이 서버에 배포하려면 "
                f"`ferryman proceed {self.app.name} {tag}`를 실행하세요."
            )
            waiting = waiting | {"sent": True}
        self.state.update(waiting=waiting | {"seen": now, "reason": reason})
        return True

    def _compare_with_earlier_servers(self, current):
        if not current or not self.app.rollout:
            return
        rule = self.app.rollout
        answers = {url: rollout.version_at(rule, url) for url in rule.after}
        older = [
            (url, version)
            for url, version in answers.items()
            if version and versions.parse(version) < versions.parse(current)
        ]
        if older and self.state["ahead"] != current:
            url, version = older[0]
            self._tell(
                f"앞 서버는 {version}인데 이 서버는 {current}입니다({url}). 앞 서버를 되돌렸다면 "
                f"이 서버에서도 `ferryman rollback {self.app.name}`을 실행하세요."
            )
            self.state.update(ahead=current)
        elif not older and self.state["ahead"] and all(answers.values()):
            self.state.update(ahead="")

    def _schema_changed(self, old, new):
        path = self.app.schema_path
        if not path:
            return False
        if not old:
            # Alone, this is a first installation. With other servers the shared DB is in use.
            return bool(self.app.rollout)
        fingerprint = tools.directory_fingerprint
        return fingerprint(old, path) != fingerprint(new, path)

    def _require_usable_compose(self, old, new):
        write_variable(self.app, new)
        try:
            service = tools.service_config(self.app)
        finally:
            write_variable(self.app, old)
        if service.get("image") != new:
            raise Refused(
                f"{self.app.compose_file}: service '{self.app.service}' must use "
                f"image: ${{{self.app.image_variable}}}"
            )
        if not tools.has_health_check(service, new):
            raise Refused(f"service '{self.app.service}' has no health check")

    def _swap(self, old, new):
        tag = versions.tag_of(self.app.image, new)
        log.info("%s: swap %s -> %s", self.app.name, old or "(none)", new)
        self.state.update(pending={"old": old, "new": new})
        try:
            write_variable(self.app, new)
            tools.up(self.app)
        except (tools.ToolError, OSError) as error:
            log.error("%s: %s", self.app.name, error)
            self._restore(f"{tag} 배포에 실패했습니다")
            return False
        self.state.update(pending=None)
        return True

    def _restore(self, reason):
        old, new = self.state["pending"]["old"], self.state["pending"]["new"]
        tag = versions.tag_of(self.app.image, new)
        retry = f"다시 시도하려면 `ferryman retry {self.app.name}`를 실행하세요."
        self.state.update(blocked=self.state["blocked"] | {tag: reason})
        write_variable(self.app, old)
        if not old:
            self.state.update(pending=None)
            self._tell(f"{reason}. 되돌릴 이전 버전이 없습니다. {retry}")
            return
        old_tag = versions.tag_of(self.app.image, old)
        try:
            tools.up(self.app)
        except (tools.ToolError, OSError) as error:
            log.error("%s: %s", self.app.name, error)
            self.state.update(pending=None)
            self._tell(f"긴급: {reason}. {old_tag}(으)로 되돌리는 데도 실패했습니다. 직접 확인하세요.")
            return
        self.state.update(pending=None)
        self._tell(f"{reason}. {old_tag}(으)로 되돌렸습니다. {retry}")

    def recover(self):
        """Finishes a swap that a crash or reboot interrupted."""
        if self.state["pending"]:
            old, new = self.state["pending"]["old"], self.state["pending"]["new"]
            tag = versions.tag_of(self.app.image, new)
            # Later servers may already follow a version that is healthy here.
            rule = self.app.rollout
            old_tag = versions.tag_of(self.app.image, old) if old else None
            upgrade = not old_tag or versions.parse(tag) > versions.parse(old_tag)
            started = rule and upgrade and read_variable(self.app) == new
            if started and rollout.runs(rule, rule.own, tag):
                self._accept(old, new)
                return
            self._restore(f"{tag} 배포가 중간에 끊겼습니다")

    def approve(self, tag):
        held = self.state["held"]
        if not held or versions.tag_of(self.app.image, held) != tag:
            raise Refused(f"{tag} is not on hold")
        self.state.update(approved=held)

    def proceed(self, tag):
        waiting = self.state["waiting"]
        if not waiting or versions.tag_of(self.app.image, waiting["new"]) != tag:
            raise Refused(f"{tag} is not waiting for another server")
        self.state.update(proceed=waiting["new"])

    def retry(self):
        self.state.update(blocked={}, held="", approved="", waiting=None, proceed="")

    def rollback(self):
        old, new = read_variable(self.app), self.state["previous"]
        if not new or new == old:
            raise Refused("there is no previous version to return to")
        if self._schema_changed(old, new):
            raise Refused("the DB schema differs between the two versions, restore it by hand")
        tag = self.current_tag()
        if self._swap(old, new):
            blocked = self.state["blocked"] | {tag: "rolled back by hand"}
            self.state.update(previous="", blocked=blocked)
            self._tell(f"{tag}에서 {versions.tag_of(self.app.image, new)}(으)로 되돌렸습니다.")
            return True
        return False

    def _remove_old_images(self):
        images = self.state["images"]
        kept = images[-self.app.keep_images :]
        for reference in images[: -self.app.keep_images]:
            try:
                tools.remove_image(reference)
            except tools.ToolError as error:
                log.warning("%s: %s", self.app.name, error)
        self.state.update(images=kept)

    def _report_problem(self, message):
        log.warning("%s: %s", self.app.name, message)
        problem = self.state["problem"] or {"since": self.clock(), "sent": False}
        if not problem["sent"] and self.clock() - problem["since"] >= self.settings.alert_after_seconds:
            self._tell(f"배포를 확인할 수 없습니다. 실행 중인 앱은 그대로입니다. {message}")
            problem = problem | {"sent": True}
        self.state.update(problem=problem)

    def _tell(self, message):
        self.notify(f"[{self.app.name}] {message}")
