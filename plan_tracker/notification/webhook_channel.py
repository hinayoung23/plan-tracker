"""An authenticated, body-free wake-up to the localhost delivery worker."""

import logging
import secrets
import time
import urllib.request
from urllib.parse import urlsplit

from plan_tracker.routes import wake_key, wake_signature
from plan_tracker.storage import DATA_DIR
from .base import NotificationChannel

logger = logging.getLogger(__name__)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class WebhookChannel(NotificationChannel):
    def __init__(self, config: dict | None = None):
        self.config = config or {}

    def send(self, message="", plan_name="", milestone_title="", milestone_id="") -> bool:
        """Signal the worker. Notification content stays in the private outbox."""
        try:
            parsed = urlsplit(self.config.get("url", ""))
            if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1")
                    or parsed.username or parsed.password or parsed.query or parsed.fragment):
                return False
            port = parsed.port or 9876
            key = wake_key(DATA_DIR)
            if not key:
                return False
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
            req = urllib.request.Request(
                f"http://{host}:{port}/wake", data=b"", method="POST",
                headers={"X-Plan-Tracker-Time": timestamp, "X-Plan-Tracker-Nonce": nonce,
                         "X-Plan-Tracker-Signature": wake_signature(key, timestamp, nonce)},
            )
            with _DIRECT_OPENER.open(req, timeout=2) as response:
                return response.status == 202
        except (OSError, TypeError, ValueError):
            logger.debug("Delivery wake-up unavailable")
            return False

    def is_available(self) -> bool:
        return bool(self.config.get("url"))
