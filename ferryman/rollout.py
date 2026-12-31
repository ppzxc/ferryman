import http.client
import json
import urllib.request

from ferryman import versions

# An app may refuse requests that came through a proxy, so none is ever used.
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def version_at(rule, url):
    """Returns the version a server reports while it is healthy, otherwise None."""
    try:
        with _direct.open(url, timeout=rule.timeout_seconds) as response:
            body = json.loads(response.read(65536))
        healthy = not rule.status_field or body[rule.status_field] == rule.healthy_status
        version = body[rule.version_field]
        return version if healthy and versions.parse(version) else None
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return None


def runs(rule, url, tag):
    version = version_at(rule, url)
    return bool(version) and versions.parse(version) == versions.parse(tag)


def obstacle(rule, tag):
    """Says why this server must not swap to the tag yet. Empty when it may."""
    for url in rule.after:
        version = version_at(rule, url)
        if not version:
            return f"앞 서버가 정상이 아닙니다({url})"
        if versions.parse(version) != versions.parse(tag):
            return f"앞 서버가 아직 {version}입니다({url})"
    down = next((url for url in rule.peers if not version_at(rule, url)), None)
    # Swapping an app that is already down takes nothing away, and a fix must get through.
    if down and version_at(rule, rule.own):
        return f"다른 서버가 정상이 아닙니다({down})"
    return ""
