import logging
import re
import time

from ferryman import registry, tools, versions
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
        if self.state["held"] == new and self.state["approved"] != new:
            return
        tools.pull(new)
        if self._schema_changed(old, new) and self.state["approved"] != new:
            self.state.update(held=new)
            self._tell(
                f"{tag} 배포를 멈췄습니다. DB 구조가 바뀐 버전입니다. "
                f"DB를 먼저 변경한 뒤 `ferryman approve {app.name} {tag}`를 실행하세요."
            )
            return
        self._require_usable_compose(old, new)
        if app.backup:
            log.info("%s: backup %s", app.name, tools.back_up(app, tag))
        if self._swap(old, new):
            images = [image for image in self.state["images"] if image != new] + [new]
            self.state.update(previous=old, held="", approved="", images=images)
            self._tell(f"{tag} 배포를 마쳤습니다.")
            self._remove_old_images()

    def _schema_changed(self, old, new):
        path = self.app.schema_path
        if not path or not old:
            return False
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
            tag = versions.tag_of(self.app.image, self.state["pending"]["new"])
            self._restore(f"{tag} 배포가 중간에 끊겼습니다")

    def approve(self, tag):
        held = self.state["held"]
        if not held or versions.tag_of(self.app.image, held) != tag:
            raise Refused(f"{tag} is not on hold")
        self.state.update(approved=held)

    def retry(self):
        self.state.update(blocked={}, held="", approved="")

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
