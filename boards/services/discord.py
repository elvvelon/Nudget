"""Low-level Discord webhook delivery and user mention formatting."""

import json
import logging
from urllib import error, request

logger = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_SECONDS = 5


def format_mention(user) -> str:
    """Return a Discord mention (<@id>) when linked, otherwise a readable name."""
    if user.discord_id:
        return f"<@{user.discord_id}>"
    return user.display_name or user.username


def format_mentions(users) -> str:
    """Format a sequence of users into a comma-separated mention list."""
    return ", ".join(format_mention(user) for user in users)


def send_discord_webhook(webhook_url: str, *, content: str, embeds: list | None = None) -> bool:
    """POST a message payload to a Discord webhook URL.

    Never raises on network/HTTP failures: logs a warning and returns False so
    calling endpoints can decide whether to fail gracefully or report an error.
    """
    if not webhook_url:
        return False

    payload = {
        "content": content,
        "username": "Nudget"
    }
    if embeds:
        payload["embeds"] = embeds

    body = json.dumps(payload).encode("utf-8")
    req = request.Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Nudget/1.0",
        },
        method="POST",
    )

    try:
        with request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as response:
            return 200 <= response.status < 300
    except (error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Discord webhook delivery failed: %s", exc)
        return False
