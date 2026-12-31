import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_MANIFESTS = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


class RegistryError(Exception):
    pass


def _split(image):
    host, repository = image.split("/", 1)
    name = host.split(":")[0]
    scheme = "http" if name in ("localhost", "127.0.0.1") else "https"
    return host, f"{scheme}://{host}", repository


def _basic(host):
    path = Path(os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))) / "config.json"
    try:
        auths = json.loads(path.read_text(encoding="utf-8")).get("auths", {})
    except FileNotFoundError:
        return None
    token = auths.get(host, {}).get("auth")
    return f"Basic {token}" if token else None


def _open(url, method="GET", authorization=None):
    request = urllib.request.Request(url, method=method, headers={"Accept": _MANIFESTS})
    if authorization:
        # Unredirected, so credentials never follow a redirect to another host.
        request.add_unredirected_header("Authorization", authorization)
    return urllib.request.urlopen(request, timeout=20)


def _bearer(challenge, repository, basic):
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = fields.get("realm", "")
    if urllib.parse.urlsplit(realm).scheme != "https" and not re.match(
        r"http://(localhost|127\.0\.0\.1)[:/]", realm
    ):
        raise RegistryError("registry asked for a token over an unsafe address")
    query = {"scope": f"repository:{repository}:pull"}
    if fields.get("service"):
        query["service"] = fields["service"]
    with _open(f"{realm}?{urllib.parse.urlencode(query)}", authorization=basic) as response:
        body = json.load(response)
    return f"Bearer {body.get('token') or body['access_token']}"


def _request(image, path, method="GET"):
    host, base, repository = _split(image)
    url = f"{base}/v2/{repository}/{path}"
    basic = _basic(host)
    try:
        try:
            return _open(url, method)
        except urllib.error.HTTPError as error:
            if error.code != 401:
                raise
            challenge = error.headers.get("WWW-Authenticate", "")
        if challenge.lower().startswith("bearer"):
            return _open(url, method, _bearer(challenge, repository, basic))
        return _open(url, method, basic)
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as error:
        raise RegistryError(f"{host}: {method} {repository}/{path}: {error}") from None


def tags(image):
    found = []
    path = "tags/list?n=1000"
    while path:
        with _request(image, path) as response:
            page = json.load(response).get("tags") or []
            link = re.search(r'<([^>]+)>;\s*rel="?next', response.headers.get("Link", ""))
        found += page
        query = urllib.parse.urlsplit(link.group(1)).query if link and page else ""
        path = f"tags/list?{query}" if query else ""
    return found


def digest(image, tag):
    with _request(image, f"manifests/{tag}", "HEAD") as response:
        value = response.headers.get("Docker-Content-Digest", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise RegistryError(f"{image}:{tag}: registry returned no digest")
    return value
