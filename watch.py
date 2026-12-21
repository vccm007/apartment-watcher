"""Watch an apartment floor plans page and push notifications about new availability.

The Reveal on the Lake site (Jonah Digital floor plan widget) embeds every listed
floor plan and every available apartment as JSON in
<script id="jd-fp-data-script-app">. The page only lists layouts that currently
have apartments available, so layouts and apartments come and go. We alert on:
  * a layout never seen before, or one that comes back after dropping off
  * an apartment never seen before, or one that is listed again after dropping off

Every run also rewrites AVAILABILITY.md: all listed layouts and their apartments.
State lives in state/floorplans.json. The workflow commits both files back.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import notify

PAGE_URL = os.environ.get("PAGE_URL", "https://revealonthelake.com/floorplans/")
SITE_ROOT = re.match(r"https?://[^/]+", PAGE_URL).group(0)
PROPERTY_NAME = os.environ.get("PROPERTY_NAME", "Reveal on the Lake")
LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ", "America/Chicago"))
ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state" / "floorplans.json"
REPORT_FILE = ROOT / "AVAILABILITY.md"
NEW_BADGE_DAYS = 3  # how long an apartment counts as "new" in AVAILABILITY.md
MAX_UNITS_IN_ALERT = 8
DATA_RE = re.compile(r'<script[^>]*id="jd-fp-data-script-app"[^>]*>(.*?)</script>', re.S)


# ---------------------------------------------------------------- fetching

def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def fetch() -> tuple[dict[str, dict], dict[str, dict]]:
    # A few quick retries: the site sometimes doesn't answer a single connection attempt.
    for attempt in range(4):
        try:
            resp = requests.get(
                PAGE_URL,
                headers={"User-Agent": "Mozilla/5.0 (compatible; apartment-watcher/1.0)"},
                timeout=(15, 60),
            )
            resp.raise_for_status()
            break
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == 3:
                raise
            print(f"  attempt {attempt + 1} failed ({type(exc).__name__}), retrying")
            time.sleep(10 * (attempt + 1))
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

    units = {}
    for u in data.get("units") or []:
        key = str(u.get("apartment_number") or u["id"])
        units[key] = {
            "apartment": key,
            "floorplan_id": str(u.get("floorplan_id")),
            "floorplan": u.get("floorplan_title"),
            "building": u.get("building"),
            "rent": _int(u.get("rent_min")),
            "available": (u.get("available_display") or "").replace("Available ", "") or None,
            "url": SITE_ROOT + u["permalink"] if u.get("permalink") else None,
        }
    return plans, units


# ---------------------------------------------------------------- formatting

def plan_summary(p: dict) -> str:
    beds = p.get("bedrooms")
    bed_txt = "Studio" if beds in ("0", 0) else f"{beds} bd"
    parts = [f"{bed_txt} / {p.get('bathrooms')} ba"]
    if _int(p.get("square_feet")):
        parts.append(f"{_int(p['square_feet']):,} sq ft")
    return " · ".join(parts)


def rent_range(p: dict) -> str:
    lo, hi = _int(p.get("rent_min")), _int(p.get("rent_max"))
    if lo is None:
        return ""
    return f"${lo:,}" if not hi or hi == lo else f"${lo:,}-${hi:,}"


def unit_line(u: dict) -> str:
    parts = [f"#{u['apartment']}"]
    if u.get("building"):
        parts.append(f"Bldg {u['building']}")
    if u.get("rent"):
        parts.append(f"${u['rent']:,}")
    if u.get("available"):
        parts.append(u["available"])
    return " · ".join(parts)


def plan_url(p: dict) -> str:
    return f"{SITE_ROOT}/floorplans/{p['slug']}/" if p.get("slug") else PAGE_URL


def count_txt(n: int) -> str:
    return f"{n} apartment{'s' if n != 1 else ''}"


# ---------------------------------------------------------------- state

def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def merge(known: dict, current: dict, now: str) -> tuple[list[str], list[str]]:
    """Update `known` in place. Return (new keys, returning keys)."""
    new, back = [], []
    for key, info in current.items():
        prev = known.get(key)
        if prev is None:
            new.append(key)
            known[key] = {**info, "first_seen": now, "listed_since": now, "listed": True}
        else:
            if not prev.get("listed", True):
                back.append(key)
                prev["listed_since"] = now
                prev.pop("last_listed", None)
                prev.pop("baseline", None)
            prev.setdefault("listed_since", prev.get("first_seen", now))
            known[key] = {**prev, **info, "listed": True}
    for key, prev in known.items():
        if key not in current and prev.get("listed", True):
            prev["listed"] = False
            prev["last_listed"] = now
    return new, back


# ---------------------------------------------------------------- report

def write_report(plans: dict, units: dict, known_units: dict, now: datetime) -> None:
    by_plan: dict[str, list[dict]] = {}
    for key, u in units.items():
        by_plan.setdefault(u["floorplan_id"], []).append({**u, **known_units.get(key, {})})

    def sort_key(item):
        pid, p = item
        return (_int(p.get("bedrooms")) or 0, _int(p.get("square_feet")) or 0, p["title"])

    local_now = now.astimezone(LOCAL_TZ)
    lines = [
        f"# {PROPERTY_NAME}: available apartments",
        "",
        f"Updated {local_now:%a %b %-d, %-I:%M %p %Z} · "
        f"{len(units)} apartments in {len(plans)} layouts · [floor plans page]({PAGE_URL})",
        "",
        f"🆕 = listed in the last {NEW_BADGE_DAYS} days. "
        "≤ = was already listed when tracking began on that date.",
        "",
        "| Layout | Beds / baths | Sq ft | Rent | Available |",
        "|---|---|---|---|---|",
    ]
    for pid, p in sorted(plans.items(), key=sort_key):
        lines.append(
            f"| [{p['title']}](#{(p.get('slug') or p['title']).lower()}) | "
            f"{p.get('bedrooms')} bd / {p.get('bathrooms')} ba | "
            f"{(_int(p.get('square_feet')) or 0):,} | {rent_range(p)} | {p.get('available_units')} |"
        )
    for pid, p in sorted(plans.items(), key=sort_key):
        lines += [
            "",
            f"## {p['title']}",
            "",
            f"{plan_summary(p)} · {rent_range(p)} · "
            f"{count_txt(p.get('available_units') or 0)} · [layout page]({plan_url(p)})",
            "",
            "| Apartment | Building | Rent | Move-in | Listed since |",
            "|---|---|---|---|---|",
        ]
        for u in sorted(by_plan.get(pid, []), key=lambda u: (u.get("rent") or 0, u["apartment"])):
            since = datetime.fromisoformat(u.get("listed_since") or u.get("first_seen"))
            badge = " 🆕" if not u.get("baseline") and (now - since).days < NEW_BADGE_DAYS else ""
            since_txt = ("≤ " if u.get("baseline") else "") + f"{since.astimezone(LOCAL_TZ):%b %-d}"
            apt = f"[#{u['apartment']}]({u['url']})" if u.get("url") else f"#{u['apartment']}"
            rent = f"${u['rent']:,}" if u.get("rent") else ""
            lines.append(
                f"| {apt}{badge} | {u.get('building') or ''} | {rent} | "
                f"{u.get('available') or ''} | {since_txt} |"
            )
    REPORT_FILE.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------- main

def main() -> int:
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    state = load_state()
    known_plans: dict = state.setdefault("plans", {})
    first_plans_run = not known_plans
    first_units_run = "units" not in state
    known_units: dict = state.setdefault("units", {})

    try:
        plans, units = fetch()
    except Exception as exc:  # don't touch layout or apartment state on a bad fetch
        print(f"Check failed: {exc}", file=sys.stderr)
        fails = state.get("consecutive_failures", 0) + 1
        state["consecutive_failures"] = fails
        if first_units_run:
            del state["units"]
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

    new_plans, back_plans = merge(known_plans, plans, now)
    new_units, back_units = merge(known_units, units, now)
    if first_units_run:  # apartments already listed when tracking began are not "new"
        for u in known_units.values():
            u["baseline"] = True
    state["consecutive_failures"] = 0
    save_state(state)
    write_report(plans, units, known_units, now_dt)

    if first_plans_run or first_units_run:
        print(f"Baseline saved: {len(plans)} layouts, {len(units)} apartments. No alerts on the first run.")
        return 0

    # Group fresh apartments by layout so a layout gets one alert, not one per apartment.
    fresh_by_plan: dict[str, list[dict]] = {}
    for key in new_units + back_units:
        u = units[key]
        fresh_by_plan.setdefault(u["floorplan_id"], []).append(u)

    sent = 0
    for pid, p in plans.items():
        fresh = sorted(fresh_by_plan.get(pid, []), key=lambda u: (u.get("rent") or 0))
        layout_event = "New layout" if pid in new_plans else "Layout back" if pid in back_plans else None
        if not layout_event and not fresh:
            continue
        total = p.get("available_units") or 0
        if layout_event:
            title = f"{layout_event} at {PROPERTY_NAME}: {p['title']}"
        elif len(fresh) == 1:
            title = f"New apartment in {p['title']}: #{fresh[0]['apartment']}"
        else:
            title = f"{len(fresh)} new apartments in {p['title']}"
        body = [unit_line(u) for u in fresh[:MAX_UNITS_IN_ALERT]]
        if len(fresh) > MAX_UNITS_IN_ALERT:
            body.append(f"+{len(fresh) - MAX_UNITS_IN_ALERT} more")
        body.append(f"{p['title']} ({plan_summary(p)}) now has {count_txt(total)} available")
        click = fresh[0]["url"] if len(fresh) == 1 and fresh[0].get("url") else plan_url(p)
        print(f"ALERT: {title} | " + " / ".join(body))
        notify.send(title, "\n".join(body), click)
        sent += 1

    if not sent:
        print(f"No new layouts or apartments. {len(units)} apartments in {len(plans)} layouts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
