import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Signature:
    key: str = ""
    identity: str = ""
    issuer: str = ""
    ignore_tlog: bool = False
    annotations: dict = field(default_factory=dict)

    def __post_init__(self):
        if bool(self.key) == bool(self.identity):
            raise ConfigError("signature: set exactly one of 'key' and 'identity'")
        if self.identity and not self.issuer:
            raise ConfigError("signature: 'identity' needs 'issuer'")
        if "{tag}" not in self.identity + "".join(self.annotations.values()):
            raise ConfigError(
                "signature: put {tag} in 'identity' or in an annotation, "
                "otherwise an old signed image can be published under a new tag"
            )


@dataclass(frozen=True)
class Backup:
    image: str
    host: str
    database: str
    user: str
    password_file: str
    directory: str
    port: int = 3306
    keep: int = 10
    tls: bool = True

    def __post_init__(self):
        if self.keep < 1:
            raise ConfigError("backup: 'keep' must be at least 1")


@dataclass(frozen=True)
class Rollout:
    own: str
    after: list = field(default_factory=list)
    peers: list = field(default_factory=list)
    stable_seconds: int = 120
    timeout_seconds: int = 3
    version_field: str = "version"
    status_field: str = "status"
    healthy_status: str = "UP"
    alert_after_seconds: int = 600

    def __post_init__(self):
        if not isinstance(self.after, list) or not isinstance(self.peers, list):
            raise ConfigError("rollout: 'after' and 'peers' must be lists of addresses")
        addresses = [self.own, *self.after, *self.peers]
        if len(addresses) == 1:
            raise ConfigError("rollout: name the other servers in 'after' or 'peers'")
        if len(set(addresses)) != len(addresses):
            raise ConfigError("rollout: an address is listed twice")
        for address in addresses:
            if not re.match(r"https?://[^/]", str(address)):
                raise ConfigError(f"rollout: '{address}' is not an http address")


@dataclass(frozen=True)
class App:
    name: str
    image: str
    compose_file: str
    project: str
    service: str
    image_variable: str
    signature: Signature
    backup: Backup | None = None
    rollout: Rollout | None = None
    schema_path: str = ""
    health_timeout_seconds: int = 180
    keep_images: int = 3

    def __post_init__(self):
        if "@" in self.image or ":" in self.image.rsplit("/", 1)[-1]:
            raise ConfigError("'image' must not contain a tag or digest")
        if "/" not in self.image:
            raise ConfigError("'image' must include the registry host")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.image_variable):
            raise ConfigError("'image_variable' is not a valid variable name")
        if self.keep_images < 2:
            raise ConfigError("'keep_images' must be at least 2, so rollback stays possible")

    @property
    def env_file(self):
        return Path(self.compose_file).parent / ".env"


@dataclass(frozen=True)
class Settings:
    interval_seconds: int = 60
    alert_after_seconds: int = 300
    webhook_url_file: str = ""
    webhook_format: str = "json"
    webhook_header_file: str = ""

    def __post_init__(self):
        if self.webhook_format not in ("json", "text"):
            raise ConfigError("'webhook_format' must be \"json\" or \"text\"")
        if self.webhook_header_file and not self.webhook_url_file:
            raise ConfigError("'webhook_header_file' needs 'webhook_url_file'")


def _build(cls, table, where):
    try:
        return cls(**table)
    except TypeError as error:
        raise ConfigError(f"{where}: {str(error).split('__init__() ')[-1]}") from None
    except ConfigError as error:
        raise ConfigError(f"{where}: {error}") from None


def _read(path):
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from None


def load_app(path):
    table = _read(path)
    if "signature" not in table:
        raise ConfigError(f"{path}: [signature] is required")
    table["signature"] = _build(Signature, table["signature"], path)
    if "backup" in table:
        table["backup"] = _build(Backup, table["backup"], path)
    if "rollout" in table:
        table["rollout"] = _build(Rollout, table["rollout"], path)
    return _build(App, {"name": path.stem, **table}, path)


def load(directory):
    root = Path(directory)
    main = root / "ferryman.toml"
    settings = _build(Settings, _read(main), main) if main.exists() else Settings()
    apps = [load_app(path) for path in sorted((root / "apps.d").glob("*.toml"))]
    if not apps:
        raise ConfigError(f"{root / 'apps.d'}: no app is configured")
    return settings, apps
