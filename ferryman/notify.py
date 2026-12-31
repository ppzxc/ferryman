import json
import logging
import urllib.request
from pathlib import Path

log = logging.getLogger("ferryman")


def notifier(webhook_url_file):
    def send(message):
        log.info("%s", message)
        if not webhook_url_file:
            return
        try:
            request = urllib.request.Request(
                Path(webhook_url_file).read_text(encoding="utf-8").strip(),
                data=json.dumps({"text": message}).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(request, timeout=10).close()
        except (OSError, ValueError) as error:
            # The URL is a secret, so only the kind of failure is logged.
            log.error("notification failed: %s", type(error).__name__)

    return send
