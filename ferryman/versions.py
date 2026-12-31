import re

_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def parse(tag):
    match = _VERSION.fullmatch(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def newest(tags):
    releases = [tag for tag in tags if parse(tag)]
    return max(releases, key=parse, default=None)


def tag_of(image, reference):
    name = reference.split("@", 1)[0]
    if not name.startswith(f"{image}:"):
        return None
    return name[len(image) + 1 :]
