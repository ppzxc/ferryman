import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path

_EMPTY = {
    "blocked": {},
    "approved": "",
    "held": "",
    "pending": None,
    "previous": "",
    "images": [],
    "problem": None,
    "waiting": None,
    "proceed": "",
    "ahead": "",
}


class State:
    def __init__(self, directory, app_name):
        self.path = Path(directory) / f"{app_name}.json"
        self.data = dict(_EMPTY)
        if self.path.exists():
            self.data |= json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = json.loads(json.dumps(_EMPTY))

    def __getitem__(self, key):
        return self.data[key]

    def update(self, **changes):
        self.data |= changes
        write_atomic(self.path, json.dumps(self.data, indent=2) + "\n", mode=0o600)


def write_atomic(path, text, mode):
    temporary = path.with_name(f".{path.name}.ferryman")
    with open(temporary, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    if path.exists():
        original = path.stat()
        os.chown(temporary, original.st_uid, original.st_gid)
        mode = original.st_mode & 0o777
    os.chmod(temporary, mode)
    os.replace(temporary, path)


@contextmanager
def lock(directory):
    Path(directory).mkdir(parents=True, exist_ok=True)
    with open(Path(directory) / "lock", "w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield
