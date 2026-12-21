"""Send push notifications through ntfy (https://ntfy.sh)."""

import os

import requests

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")


def send(title: str, message: str, click_url: str | None = None, priority: str = "high") -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        raise SystemExit("NTFY_TOPIC is not set: add it as a repository secret.")
    headers = {
        "Title": title.encode("utf-8"),
        "Priority": priority,
        "Tags": "house",
    }
    if click_url:
        headers["Click"] = click_url
    resp = requests.post(
        f"{NTFY_SERVER}/{topic}",
        data=message.encode("utf-8"),
        headers=headers,
        timeout=30,
    )
    resp.raise_for_status()
    print(f"  sent to ntfy (id {resp.json().get('id')}): {title}")
