"""Watch an apartment floor plans page and push a notification when a layout appears.

The Reveal on the Lake site (Jonah Digital floor plan widget) embeds every listed
floor plan as JSON in <script id="jd-fp-data-script-app">. The page only lists
layouts that currently have units available, so a layout can disappear and come
back later. We alert on both:
  * NEW      - a layout id never seen before
  * BACK     - a known layout that had dropped off the page and is listed again

State lives in state/floorplans.json and is committed back by the workflow.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

import notify

PAGE_URL = os.environ.get("PAGE_URL", "https://revealonthelake.com/floorplans/")
SITE_ROOT = re.match(r"https?://[^/]+", PAGE_URL).group(0)
PROPERTY_NAME = os.environ.get("PROPERTY_NAME", "Reveal on the Lake")
STATE_FILE = Path(__file__).parent / "state" / "floorplans.json"
DATA_RE = re.compile(
    r'<script[^>]*id="jd-fp-data-script-app"[^>]*>(.*?)</script>', re.S
)


def fetch_floorplans() -> dict[str, dict]:
    resp = requests.get(
        PAGE_URL,
        headers={"User-Agent": "Mozilla/5.0 (compatible; apartment-watcher/1.0)"},
        timeout=60,
    )
    resp.raise_for_status()
    m = DATA_RE.search(resp.text)
    if not m:
        raise RuntimeError("floor plan data block not found: the site layout may have changed")
    data = json.loads(m.group(1))
    plans = {}
    for fp in data.get("floorplans") or []:
        plans[str(fp["id"])] = {
            "title": fp.get("title") or fp.get("slug") or f"Plan {fp['id']}",
            "slug": fp.get("slug"),
            "bedrooms": fp.get("bedrooms"),
            "bathrooms": fp.get("bathrooms"),
            "square_feet": fp.get("square_feet"),
            "rent_min": fp.get("rent_min"),
            "rent_max": fp.get("rent_max"),
            "available_units": fp.get("availability_count"),
        }
    if not plans:
        raise RuntimeError("page loaded but listed no floor plans")
    return plans


def describe(p: dict) -> str:
    beds = p.get("bedrooms")
    bed_txt = "Studio" if beds in ("0", 0) else f"{beds} bd"
    parts = [p["title"], f"{bed_txt} / {p.get('bathrooms')} ba"]
    if p.get("square_feet"):
        parts.append(f"{int(float(p['square_feet'])):,} sq ft")
    lo, hi = p.get("rent_min"), p.get("rent_max")
    if lo:
        lo_i, hi_i = int(float(lo)), int(float(hi or lo))
        parts.append(f"${lo_i:,}" if lo_i == hi_i else f"${lo_i:,}-${hi_i:,}")
    if p.get("available_units") is not None:
        n = p["available_units"]
        parts.append(f"{n} unit{'s' if n != 1 else ''} available")
    return " · ".join(parts)


def plan_url(p: dict) -> str:
    return f"{SITE_ROOT}/floorplans/{p['slug']}/" if p.get("slug") else PAGE_URL


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def main() -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state = load_state()
    known: dict = state.get("plans", {})
    first_run = not known

    try:
        current = fetch_floorplans()
    except Exception as exc:  # don't touch state on a bad fetch
        print(f"Check failed: {exc}", file=sys.stderr)
        fails = state.get("consecutive_failures", 0) + 1
        state["consecutive_failures"] = fails
        save_state(state)
        # Alert once after ~6 failed checks so a broken watcher doesn't go unnoticed.
        if fails == 6:
            notify.send(
                f"{PROPERTY_NAME} watcher can't read the site",
                f"The last {fails} checks failed. Latest error: {exc}",
                click_url=PAGE_URL,
                priority="default",
            )
        # Exit cleanly so GitHub doesn't email a failure every hour during a short outage;
        # the ntfy alert above covers a lasting problem.
        print(f"::warning::Check failed ({fails} in a row): {exc}")
        return 0

    new, back = [], []
    for pid, info in current.items():
        prev = known.get(pid)
        if prev is None:
            new.append(info)
            known[pid] = {**info, "first_seen": now, "listed": True}
        else:
            if not prev.get("listed", True):
                back.append(info)
            known[pid] = {**prev, **info, "listed": True}
    for pid, prev in known.items():
        if pid not in current and prev.get("listed", True):
            prev["listed"] = False
            prev["last_listed"] = now

    state.update(plans=known, consecutive_failures=0)
    save_state(state)

    if first_run:
        titles = ", ".join(sorted(p["title"] for p in current.values()))
        print(f"First run: saved {len(current)} layouts as the baseline ({titles}).")
        if os.environ.get("NOTIFY_ON_FIRST_RUN") == "1":
            notify.send(
                f"Watching {PROPERTY_NAME}",
                f"Tracking {len(current)} listed layouts: {titles}. "
                "You'll get an alert when a new one appears.",
                click_url=PAGE_URL,
                priority="default",
            )
        return 0

    for p in new:
        print("NEW:", describe(p))
        notify.send(f"New layout at {PROPERTY_NAME}: {p['title']}", describe(p), plan_url(p))
    for p in back:
        print("BACK:", describe(p))
        notify.send(f"Layout back at {PROPERTY_NAME}: {p['title']}", describe(p), plan_url(p))
    if not new and not back:
        print(f"No new layouts. {len(current)} listed: {', '.join(sorted(p['title'] for p in current.values()))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
