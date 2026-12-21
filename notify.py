"""Send push notifications through ntfy (https://ntfy.sh).

Messages are published as JSON, so titles and bodies can hold any character,
and can carry action buttons (e.g. "Open apartment", "Apply").
"""

import os
import time

import requests

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")


class NotifyError(RuntimeError):
    pass


def topic() -> str:
    t = os.environ.get("NTFY_TOPIC", "").strip()
    if not t:
        raise NotifyError("NTFY_TOPIC is not set: add it as a repository secret.")
    return t


def send(
    title: str,
    message: str,
    click_url: str | None = None,
    priority: int = 4,
    buttons: list[tuple[str, str]] | None = None,
    tags: list[str] | None = None,
    attempts: int = 3,
) -> str:
    """Publish one message. Returns ntfy's message id. Raises NotifyError on failure."""
    payload = {
        "topic": topic(),
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags or ["house"],
    }
    if click_url:
        payload["click"] = click_url
    if buttons:
        payload["actions"] = [
            {"action": "view", "label": label, "url": url, "clear": True}
            for label, url in buttons[:3]  # ntfy allows at most 3 buttons
            if url
        ]
    last_error = None
    for attempt in range(attempts):
        try:
            resp = requests.post(NTFY_SERVER, json=payload, timeout=20)
            if resp.status_code < 300:
                msg_id = resp.json().get("id", "?")
                print(f"  sent to ntfy (id {msg_id}): {title}")
                return msg_id
            last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                break  # a bad request won't succeed on retry
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < attempts - 1:
            time.sleep(3 * (attempt + 1))
    raise NotifyError(f"ntfy publish failed: {last_error}")
