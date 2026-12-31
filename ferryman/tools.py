import gzip
import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path


class ToolError(Exception):
    pass


def _environment():
    # A variable from ferryman's own environment would override the app's .env file.
    kept = ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "SSL_CERT_FILE")
    return {name: os.environ[name] for name in kept if name in os.environ}


def _run(arguments, timeout=600):
    try:
        result = subprocess.run(
            arguments, capture_output=True, timeout=timeout, env=_environment(), check=False
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"{' '.join(arguments[:2])} did not finish in {timeout}s") from None
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[-600:]
        raise ToolError(f"{' '.join(arguments[:2])} failed: {detail}")
    return result.stdout


def verify_signature(app, tag, digest):
    rule = app.signature
    command = ["cosign", "verify", "--output", "json"]
    if rule.key:
        command += ["--key", rule.key]
    else:
        command += [
            "--certificate-identity",
            rule.identity.replace("{tag}", tag),
            "--certificate-oidc-issuer",
            rule.issuer,
        ]
    if rule.ignore_tlog:
        command.append("--rekor-threshold=0")
    for name, value in rule.annotations.items():
        command += ["--annotations", f"{name}={value.replace('{tag}', tag)}"]
    _run([*command, f"{app.image}@{digest}"], timeout=120)


def pull(reference):
    _run(["docker", "pull", "--quiet", reference], timeout=1800)


def remove_image(reference):
    _run(["docker", "image", "rm", reference])


def _compose(app, *arguments, timeout=600):
    command = ["docker", "compose", "--project-name", app.project, "--file", app.compose_file]
    return _run([*command, *arguments], timeout=timeout)


def up(app):
    wait = str(app.health_timeout_seconds)
    _compose(
        app,
        *("up", "--detach", "--no-deps", "--pull", "never"),
        *("--wait", "--wait-timeout", wait, app.service),
        timeout=app.health_timeout_seconds + 300,
    )


def service_config(app):
    services = json.loads(_compose(app, "config", "--format", "json"))["services"]
    if app.service not in services:
        raise ToolError(f"{app.compose_file} has no service '{app.service}'")
    return services[app.service]


def has_health_check(service, reference):
    own = service.get("healthcheck")
    if own:
        return not own.get("disable") and own.get("test") != ["NONE"]
    image = json.loads(_run(["docker", "image", "inspect", reference]))[0]
    test = (image["Config"].get("Healthcheck") or {}).get("Test")
    return bool(test) and test != ["NONE"]


def directory_fingerprint(reference, path):
    container = _run(["docker", "create", reference, "ferryman-never-started"]).decode().strip()
    try:
        archive = _run(["docker", "cp", f"{container}:{path}", "-"])
    finally:
        _run(["docker", "rm", "--volumes", container])
    result = hashlib.sha256()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in sorted(tar.getmembers(), key=lambda item: item.name):
            if member.isfile():
                content = hashlib.sha256(tar.extractfile(member).read()).hexdigest()
                result.update(f"{member.name}\0{content}\n".encode())
    return result.hexdigest()


def _options(rule):
    password = Path(rule.password_file).read_text(encoding="utf-8").rstrip("\r\n")
    escaped = password.replace("\\", "\\\\").replace('"', '\\"')
    file = tempfile.TemporaryFile()
    file.write(f'[client]\npassword="{escaped}"\n'.encode())
    file.seek(0)
    return file


def back_up(app, label):
    rule = app.backup
    directory = Path(rule.directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    target = directory / f"{app.name}-{stamp}-before-{label}.sql.gz"
    partial = target.with_suffix(".partial")
    # The dump tool comes from the server's own image, because newer tools fail on old servers.
    tool = 'exec "$(command -v mariadb-dump || command -v mysqldump)" "$@"'
    with _options(rule) as options, tempfile.TemporaryFile() as errors:
        command = [
            *("docker", "run", "--rm", "--interactive", "--network", "host"),
            *("--entrypoint", "sh", rule.image, "-c", tool, "dump"),
            "--defaults-extra-file=/dev/stdin",
            *(f"--host={rule.host}", f"--port={rule.port}", f"--user={rule.user}"),
            *("--single-transaction", "--default-character-set=utf8mb4", "--hex-blob"),
            *("--routines", "--triggers"),
            *([] if rule.tls else ["--skip-ssl"]),
            rule.database,
        ]
        tail = b""
        try:
            with (
                open(partial, "wb", opener=lambda p, f: os.open(p, f, 0o600)) as raw,
                gzip.GzipFile(fileobj=raw, mode="wb") as packed,
                subprocess.Popen(
                    command,
                    stdin=options,
                    stdout=subprocess.PIPE,
                    stderr=errors,
                    env=_environment(),
                ) as dump,
            ):
                while chunk := dump.stdout.read(1 << 20):
                    packed.write(chunk)
                    tail = (tail + chunk)[-200:]
            if dump.returncode or b"-- Dump completed" not in tail:
                errors.seek(0)
                detail = errors.read().decode(errors="replace").strip()[-600:]
                raise ToolError(f"database backup failed: {detail or 'the dump is incomplete'}")
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    for old in sorted(directory.glob(f"{app.name}-*-before-*.sql.gz"))[: -rule.keep]:
        old.unlink()
    return target
