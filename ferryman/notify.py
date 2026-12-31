import http.client
import json
import logging
import urllib.request
from pathlib import Path

log = logging.getLogger("ferryman")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


# A redirect would carry the secret header to another address.
_opener = urllib.request.build_opener(_NoRedirect)


def _secret(path):
    return Path(path).read_text(encoding="utf-8").strip()


def _request(settings, message):
    if settings.webhook_format == "text":
        body, content_type = message, "text/plain; charset=utf-8"
    else:
        body, content_type = json.dumps({"text": message}), "application/json"
    headers = {"Content-Type": content_type}
    if settings.webhook_header_file:
        name, colon, value = _secret(settings.webhook_header_file).partition(":")
        if not colon or not name.strip() or not value.strip():
            raise ValueError("the header file must hold one 'Name: value' line")
        headers[name.strip()] = value.strip()
    return urllib.request.Request(
        _secret(settings.webhook_url_file), data=body.encode(), headers=headers
    )


def notifier(settings):
    def send(message):
        log.info("%s", message)
        if not settings.webhook_url_file:
            return
        try:
            _opener.open(_request(settings, message), timeout=10).close()
        except (OSError, ValueError, http.client.HTTPException) as error:
            # The URL and the header are secrets, so only the kind of failure is logged.
            log.error("notification failed: %s", type(error).__name__)

    return send
