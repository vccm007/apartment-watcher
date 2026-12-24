"""Watch an apartment floor plans page and push notifications about new availability.

The Reveal on the Lake site (Jonah Digital floor plan widget) embeds every listed
floor plan and every available apartment as JSON in
<script id="jd-fp-data-script-app">. The page only lists layouts that currently
have apartments available, so layouts and apartments come and go. We alert on:
  * an apartment never seen before, or one listed again after it was gone
  * a layout never seen before, or one listed again after it was gone

Guards against false alerts:
  * something only counts as gone after it is missing for GONE_AFTER_CHECKS
    checks in a row, so a one-off blip in the site's data can't cause a
    "listed again" alert
  * a sudden drop of more than half the listings is treated as a data glitch
  * if most apartments suddenly look brand new (the site renumbered them), we
    re-sync quietly and send one note instead of a flood of alerts
  * a failed or malformed fetch never changes the saved state

Alerts are queued in the state file and only removed once ntfy accepts them, so a
brief ntfy outage delays an alert instead of losing it.

Every run also refreshes AVAILABILITY.md (all listed layouts and apartments).
State lives in state/floorplans.json. The workflow commits both files back when
they change.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import notify

# ------------------------------------------------------------------ settings

PAGE_URL = os.environ.get("PAGE_URL", "https://revealonthelake.com/floorplans/")
SITE_ROOT = re.match(r"https?://[^/]+", PAGE_URL).group(0)
PROPERTY_NAME = os.environ.get("PROPERTY_NAME", "Reveal on the Lake")
LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ", "America/Chicago"))
# Only alert for these layouts (comma-separated titles, e.g. "B1,B5,C2T"). Empty = all.
ALERT_LAYOUTS = {s.strip().upper() for s in os.environ.get("ALERT_LAYOUTS", "").split(",") if s.strip()}
# Only alert for these bedroom counts (comma-separated, 0 = studio, e.g. "1,2"). Empty = all.
# A layout whose bedroom count is unknown always alerts, so nothing is missed.
ALERT_BEDROOMS = {int(s) for s in os.environ.get("ALERT_BEDROOMS", "").split(",") if s.strip().isdigit()}
ALERT_PRIORITY = int(os.environ.get("ALERT_PRIORITY") or 4)  # ntfy: 3 default, 4 high, 5 urgent
# Bedroom counts whose alerts are sent as urgent (priority 5), e.g. "2". Empty = none.
URGENT_BEDROOMS = {int(s) for s in os.environ.get("URGENT_BEDROOMS", "").split(",") if s.strip().isdigit()}
GONE_AFTER_CHECKS = int(os.environ.get("GONE_AFTER_CHECKS") or 3)
# Re-send each new-apartment alert once, this many minutes later (on the next check), in case a
# phone push was missed. Skipped if the apartments are gone by then. 0 = no reminders.
REMIND_AFTER = timedelta(minutes=float(os.environ.get("REMIND_AFTER_MINUTES") or 9))
FAIL_ALERT_AFTER = timedelta(hours=float(os.environ.get("FAIL_ALERT_AFTER_HOURS") or 2))
REPO = os.environ.get("GITHUB_REPOSITORY", "")  # set by GitHub Actions, e.g. "owner/repo"

NEW_BADGE_DAYS = 3        # how long an apartment shows 🆕 in AVAILABILITY.md
MAX_UNITS_IN_ALERT = 8    # apartments listed in one alert before "+N more"
MAX_PENDING = 50          # undelivered alerts kept for retry
GLITCH_DROP_RATIO = 0.5   # a drop below half the listed apartments is treated as a glitch...
GLITCH_MIN_LISTED = 6     # ...when at least this many were listed
GLITCH_ACCEPT_AFTER = 12  # ...unless it persists this many checks in a row
RESYNC_NEW_RATIO = 0.8    # if this share of listed apartments is brand new, re-sync quietly
RESYNC_MIN_KNOWN = 10

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state" / "floorplans.json"
REPORT_FILE = ROOT / "AVAILABILITY.md"
DATA_RE = re.compile(r'<script[^>]*id="jd-fp-data-script-app"[^>]*>(.*?)</script>', re.S)
USER_AGENT = "Mozilla/5.0 (compatible; apartment-watcher/2.0)"


class DataError(RuntimeError):
    """The page loaded but its data can't be trusted."""


@dataclass
class Snapshot:
    plans: dict[str, dict]
    units: dict[str, dict]
    lease_url: str | None


# ------------------------------------------------------------------ fetching

def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def fetch_html() -> str:
    """Fetch the page, retrying connection problems and server errors."""
    last = None
    for attempt in range(4):
        try:
            resp = requests.get(PAGE_URL, headers={"User-Agent": USER_AGENT}, timeout=(15, 45))
            if resp.status_code < 500:
                resp.raise_for_status()
                return resp.text
            last = requests.HTTPError(f"{resp.status_code} Server Error for url: {resp.url}")
        except (requests.ConnectionError, requests.Timeout) as exc:
            last = exc
        if attempt < 3:
            print(f"  fetch attempt {attempt + 1} failed ({type(last).__name__}), retrying")
            time.sleep(10 * (attempt + 1))
    raise last


def describe_page(html: str) -> str:
    """Short description of an unexpected page, for the log."""
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", html[:3000])
    text = re.sub(r"\s+", " ", text).strip()[:160]
    return f"{len(html):,} bytes, title {_clean(title.group(1))[:80]!r}, starts {text!r}" if title else \
        f"{len(html):,} bytes, no title, starts {text!r}"


def fetch_snapshot(attempts: int = 3) -> Snapshot:
    """Fetch and parse; re-fetch if the page comes back without its data (seen from GitHub's servers)."""
    for attempt in range(attempts):
        html = fetch_html()
        try:
            return parse(html)
        except DataError as exc:
            print(f"  page attempt {attempt + 1}: {exc} ({describe_page(html)})")
            if attempt == attempts - 1:
                raise
            time.sleep(20)
    raise AssertionError("unreachable")


def short_special(specials) -> str | None:
    """'6 weeks free on 12 to 15 month leases. Terms & ...' -> '6 weeks free on 12 to 15 month leases'"""
    names = []
    for s in specials or []:
        name = _clean(s.get("name") if isinstance(s, dict) else s)
        name = re.split(r"(?<=[a-z0-9])\.\s", name, maxsplit=1)[0].rstrip(".")
        if name and name not in names:
            names.append(name)
    return "; ".join(names) or None


def parse(html: str) -> Snapshot:
    m = DATA_RE.search(html)
    if not m:
        raise DataError("floor plan data block not found: the site may have changed or blocked the request")
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        raise DataError(f"floor plan data is not valid JSON: {exc}") from exc

    plans: dict[str, dict] = {}
    for fp in data.get("floorplans") or []:
        if fp.get("id") is None:
            continue
        plans[str(fp["id"])] = {
            "title": _clean(fp.get("title") or fp.get("slug") or f"Plan {fp['id']}"),
            "slug": fp.get("slug"),
            "bedrooms": _int(fp.get("bedrooms")),
            "bathrooms": _clean(fp.get("bathrooms")),
            "square_feet": _int(fp.get("square_feet")),
            "rent_min": _int(fp.get("rent_min")),
            "rent_max": _int(fp.get("rent_max")),
            "available_units": _int(fp.get("availability_count")) or 0,
        }
    if not plans:
        raise DataError("page loaded but listed no floor plans")

    units: dict[str, dict] = {}
    for u in data.get("units") or []:
        key = _clean(u.get("apartment_number")) or (f"id-{u['id']}" if u.get("id") is not None else "")
        if not key:
            continue
        if key in units:  # never seen, but don't let a duplicate number hide an apartment
            key = f"{key}-{u.get('id')}"
        pid = str(u.get("floorplan_id"))
        units[key] = {
            "apartment": _clean(u.get("apartment_number")) or key,
            "floorplan_id": pid,
            "floorplan": _clean(u.get("floorplan_title")) or plans.get(pid, {}).get("title") or "?",
            "building": _clean(u.get("building")) or None,
            "bedrooms": _int(u.get("bedrooms")),
            "rent": _int(u.get("rent_min")),
            "available": _clean(u.get("available_display")).removeprefix("Available ") or None,
            "special": short_special(u.get("specials")),
            "url": SITE_ROOT + u["permalink"] if u.get("permalink") else None,
        }
    expected = sum(p["available_units"] for p in plans.values())
    if expected and not units:
        raise DataError(f"floor plans report {expected} available apartments but none were listed")
    if expected != len(units):
        print(f"::notice::Layouts report {expected} available apartments, {len(units)} are listed")

    lease_url = ((data.get("config") or {}).get("settings") or {}).get("lease_url") or None
    return Snapshot(plans, units, lease_url)


# ------------------------------------------------------------------ formatting

def plan_summary(p: dict) -> str:
    beds = p.get("bedrooms")
    parts = ["Studio" if beds == 0 else f"{beds} bd" if beds is not None else "? bd"]
    parts[0] += f" / {p.get('bathrooms') or '?'} ba"
    if p.get("square_feet"):
        parts.append(f"{p['square_feet']:,} sq ft")
    return " · ".join(parts)


def rent_range(p: dict) -> str:
    lo, hi = p.get("rent_min"), p.get("rent_max")
    if not lo:
        return ""
    return f"${lo:,}" if not hi or hi == lo else f"${lo:,}-${hi:,}"


def unit_line(u: dict, relisted: bool = False) -> str:
    parts = [f"#{u['apartment']}"]
    if u.get("building"):
        parts.append(f"Bldg {u['building']}")
    if u.get("rent"):
        parts.append(f"${u['rent']:,}")
    if u.get("available"):
        parts.append(u["available"])
    if relisted:
        parts.append("listed again")
    return " · ".join(parts)


def plan_url(p: dict) -> str:
    return f"{SITE_ROOT}/floorplans/{p['slug']}/" if p.get("slug") else PAGE_URL


def count_txt(n: int) -> str:
    return f"{n} apartment{'s' if n != 1 else ''}"


def anchor(title: str) -> str:
    return re.sub(r"[^a-z0-9 _-]", "", title.lower()).replace(" ", "-")


def report_url() -> str | None:
    return f"https://github.com/{REPO}/blob/main/AVAILABILITY.md" if REPO else None


def fmt_local(iso: str, fmt: str) -> str:
    return datetime.fromisoformat(iso).astimezone(LOCAL_TZ).strftime(fmt)


# ------------------------------------------------------------------ state

def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if not STATE_FILE.exists() or STATE_FILE.read_text() != text:
        STATE_FILE.write_text(text)


def merge(known: dict, current: dict, now: str, count_misses: bool = True) -> tuple[list[str], list[str]]:
    """Fold the current listings into `known` (in place).

    Returns (new keys, keys listed again after being gone). Something missing from
    the page is only marked gone after GONE_AFTER_CHECKS checks in a row, and misses
    are not counted at all when count_misses is False (suspected glitch).
    """
    new, back = [], []
    for key, info in current.items():
        prev = known.get(key)
        if prev is None:
            new.append(key)
            known[key] = {**info, "first_seen": now, "listed_since": now, "listed": True}
            continue
        if not prev.get("listed", True):
            back.append(key)
            prev["listed_since"] = now
            for k in ("last_listed", "baseline"):
                prev.pop(k, None)
        for k in ("missing_checks", "missing_since"):
            prev.pop(k, None)
        prev.setdefault("listed_since", prev.get("first_seen", now))
        prev.update(info)
        prev["listed"] = True
    if count_misses:
        for key, prev in known.items():
            if key in current or not prev.get("listed", True):
                continue
            prev["missing_checks"] = prev.get("missing_checks", 0) + 1
            prev.setdefault("missing_since", now)
            if prev["missing_checks"] >= GONE_AFTER_CHECKS:
                prev["listed"] = False
                prev["last_listed"] = prev.pop("missing_since")
                prev.pop("missing_checks")
    return new, back


# ------------------------------------------------------------------ report

def render_report(snap: Snapshot, known_units: dict, now: datetime) -> str:
    """Markdown body of AVAILABILITY.md, without the 'updated' line."""
    by_plan: dict[str, list[dict]] = {}
    for key, u in snap.units.items():
        by_plan.setdefault(u["floorplan_id"], []).append({**known_units.get(key, {}), **u})
    plans = dict(snap.plans)
    for pid, us in by_plan.items():  # apartments whose layout isn't in the layout list
        plans.setdefault(pid, {"title": us[0]["floorplan"], "slug": None})

    def order(item):
        p = item[1]
        return (p.get("bedrooms") or 0, p.get("square_feet") or 0, p["title"])

    lines = [
        f"🆕 = listed in the last {NEW_BADGE_DAYS} days. "
        "≤ = was already listed when tracking began on that date.",
        "",
        "| Layout | Beds / baths | Sq ft | Rent | Available |",
        "|---|---|---|---|---|",
    ]
    for pid, p in sorted(plans.items(), key=order):
        sqft = f"{p['square_feet']:,}" if p.get("square_feet") else ""
        beds_baths = plan_summary(p).split(" · ")[0]
        lines.append(f"| [{p['title']}](#{anchor(p['title'])}) | {beds_baths} | {sqft} | "
                     f"{rent_range(p)} | {len(by_plan.get(pid, []))} |")
    for pid, p in sorted(plans.items(), key=order):
        units = sorted(by_plan.get(pid, []), key=lambda u: (u.get("rent") or 0, u["apartment"]))
        lines += [
            "",
            f"## {p['title']}",
            "",
            " · ".join(x for x in (plan_summary(p), rent_range(p), count_txt(len(units)),
                                    f"[layout page]({plan_url(p)})") if x),
            "",
            "| Apartment | Building | Rent | Move-in | Special | Listed since |",
            "|---|---|---|---|---|---|",
        ]
        for u in units:
            since = u.get("listed_since") or u.get("first_seen") or now.isoformat()
            age = now - datetime.fromisoformat(since)
            badge = " 🆕" if not u.get("baseline") and age < timedelta(days=NEW_BADGE_DAYS) else ""
            since_txt = ("≤ " if u.get("baseline") else "") + fmt_local(since, "%b %-d")
            apt = f"[#{u['apartment']}]({u['url']})" if u.get("url") else f"#{u['apartment']}"
            rent = f"${u['rent']:,}" if u.get("rent") else ""
            lines.append(
                f"| {apt}{badge} | {u.get('building') or ''} | {rent} | {u.get('available') or ''} | "
                f"{(u.get('special') or '').replace('|', '/')} | {since_txt} |"
            )
    return "\n".join(lines) + "\n"


def write_report(state: dict, snap: Snapshot, now: datetime) -> None:
    body = render_report(snap, state["units"], now)
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    if state.get("report_hash") == digest and REPORT_FILE.exists():
        return  # nothing changed: don't touch the file, so nothing gets committed
    state["report_hash"] = digest
    state["report_updated"] = now.isoformat(timespec="seconds")
    n_units, n_plans = len(snap.units), len({u["floorplan_id"] for u in snap.units.values()} | set(snap.plans))
    header = (
        f"# {PROPERTY_NAME}: available apartments\n\n"
        f"Last change {fmt_local(state['report_updated'], '%a %b %-d, %-I:%M %p %Z')} · "
        f"{n_units} apartments in {n_plans} layouts · [floor plans page]({PAGE_URL})\n\n"
        "Checked about every 10 minutes; this page only changes when the listings do.\n\n"
    )
    REPORT_FILE.write_text(header + body)


# ------------------------------------------------------------------ alerts

def build_alerts(snap: Snapshot, fresh: list[str], relisted: set[str],
                 new_plans: list[str], back_plans: list[str], now: str) -> list[dict]:
    by_plan: dict[str, list[str]] = {}
    for key in fresh:
        by_plan.setdefault(snap.units[key]["floorplan_id"], []).append(key)
    alerts = []
    for pid in sorted(set(by_plan) | set(new_plans) | set(back_plans), key=lambda x: (len(x), x)):
        keys = sorted(by_plan.get(pid, []), key=lambda k: (snap.units[k].get("rent") or 0, k))
        p = snap.plans.get(pid) or {"title": snap.units[keys[0]]["floorplan"], "slug": None}
        if ALERT_LAYOUTS and p["title"].upper() not in ALERT_LAYOUTS:
            print(f"  skipped (not in ALERT_LAYOUTS): {p['title']}")
            continue
        beds = p.get("bedrooms")
        if beds is None and keys:
            beds = snap.units[keys[0]].get("bedrooms")
        if ALERT_BEDROOMS and beds is not None and beds not in ALERT_BEDROOMS:
            print(f"  skipped ({beds} bedrooms, not in ALERT_BEDROOMS): {p['title']}")
            continue
        units = [snap.units[k] for k in keys]
        total = sum(1 for u in snap.units.values() if u["floorplan_id"] == pid)
        if pid in new_plans:
            title = f"New layout at {PROPERTY_NAME}: {p['title']}"
        elif pid in back_plans:
            title = f"Layout back at {PROPERTY_NAME}: {p['title']}"
        elif len(units) == 1:
            title = f"New apartment in {p['title']}: #{units[0]['apartment']}"
        else:
            title = f"{len(units)} new apartments in {p['title']}"
        body = [unit_line(u, k in relisted) for k, u in zip(keys, units)][:MAX_UNITS_IN_ALERT]
        if len(units) > MAX_UNITS_IN_ALERT:
            body.append(f"+{len(units) - MAX_UNITS_IN_ALERT} more")
        specials = sorted({u["special"] for u in units if u.get("special")})
        if specials:
            body.append("Special: " + "; ".join(specials))
        body.append(f"{p['title']} ({plan_summary(p)}) now has {count_txt(total)} available")
        one = units[0] if len(units) == 1 and units[0].get("url") else None
        buttons = [
            ("Open apartment" if one else "Open layout", one["url"] if one else plan_url(p)),
            ("Apply", snap.lease_url),
            ("All availability", report_url()),
        ]
        alerts.append({
            "title": title,
            "message": "\n".join(body),
            "click": one["url"] if one else plan_url(p),
            "buttons": [b for b in buttons if b[1]],
            "priority": 5 if beds in URGENT_BEDROOMS else ALERT_PRIORITY,
            "tags": ["rotating_light", "house"] if beds in URGENT_BEDROOMS else ["house"],
            "queued": now,
            "keys": keys,
        })
    return alerts


def _due(a: dict, now_dt: datetime) -> bool:
    return not a.get("not_before") or datetime.fromisoformat(a["not_before"]) <= now_dt


def deliver(state: dict, now_dt: datetime) -> bool:
    """Send queued alerts that are due, in order.

    After a new-apartment alert is sent, a one-time reminder copy is queued for the next
    check. Returns False if a due alert has been stuck for 30+ minutes.
    """
    now = now_dt.isoformat(timespec="seconds")
    todo = list(state.get("pending_alerts") or [])
    kept: list[dict] = []
    stuck = False
    while todo:
        a = todo.pop(0)
        if stuck or not _due(a, now_dt):
            kept.append(a)
            continue
        if a.get("reminder") and a.get("keys") and not any(
                state.get("units", {}).get(k, {}).get("listed") for k in a["keys"]):
            print(f"  reminder dropped (apartments no longer listed): {a['title']}")
            state["pending_alerts"] = kept + todo
            save_state(state)
            continue
        try:
            notify.send(a["title"], a["message"], a.get("click"), a.get("priority", ALERT_PRIORITY),
                        [tuple(b) for b in a.get("buttons", [])], a.get("tags"))
        except notify.NotifyError as exc:
            print(f"::error::Could not deliver alert(s), will retry next check: {exc}")
            stuck = True
            kept.append(a)
            continue
        if a.get("keys") and not a.get("reminder") and REMIND_AFTER > timedelta(0):
            kept.append({**a, "title": f"Reminder: {a['title']}", "reminder": True, "queued": now,
                         "not_before": (now_dt + REMIND_AFTER).isoformat(timespec="seconds")})
        state["pending_alerts"] = kept + todo
        save_state(state)  # so a crash right after can't re-send what was already sent
    if kept:
        state["pending_alerts"] = kept[-MAX_PENDING:]
    else:
        state.pop("pending_alerts", None)
    save_state(state)
    overdue = [datetime.fromisoformat(a["queued"]) for a in kept if _due(a, now_dt)]
    return now_dt - min(overdue, default=now_dt) < timedelta(minutes=30)


def queue(state: dict, alerts: list[dict]) -> None:
    if alerts:
        state["pending_alerts"] = (state.get("pending_alerts") or []) + alerts
        save_state(state)


# ------------------------------------------------------------------ main

def check(state: dict, snap: Snapshot, now_dt: datetime) -> list[dict]:
    """Update state from a good snapshot. Returns alerts to send."""
    now = now_dt.isoformat(timespec="seconds")
    alerts: list[dict] = []

    if state.get("failure_alerted"):
        alerts.append({"title": f"{PROPERTY_NAME} watcher is working again",
                       "message": "Checks are succeeding again. Nothing was missed: anything listed "
                                  "while it was down is reported now.",
                       "click": PAGE_URL, "priority": 3, "tags": ["white_check_mark"], "queued": now})
    for k in ("failing_since", "failure_alerted", "consecutive_failures"):
        state.pop(k, None)

    first_run = not state.get("units") or not state.get("plans")
    known_plans: dict = state.setdefault("plans", {})
    known_units: dict = state.setdefault("units", {})

    listed_keys = {k for k, u in known_units.items() if u.get("listed", True)}
    listed_before = len(listed_keys)
    glitch = listed_before >= GLITCH_MIN_LISTED and len(snap.units) < listed_before * GLITCH_DROP_RATIO
    if glitch:
        state["glitch_streak"] = state.get("glitch_streak", 0) + 1
        print(f"::warning::Only {len(snap.units)} of {listed_before} apartments listed; "
              f"treating as a site glitch ({state['glitch_streak']} check(s) in a row)")
    else:
        state.pop("glitch_streak", None)
    count_misses = not glitch or state.get("glitch_streak", 0) >= GLITCH_ACCEPT_AFTER

    new_plans, back_plans = merge(known_plans, snap.plans, now, count_misses)
    new_units, back_units = merge(known_units, snap.units, now, count_misses)

    # Renumbering: nearly everything is "new" AND the old apartment numbers all vanished at once.
    # (A real big release keeps the old numbers listed, so it still alerts normally.)
    renumbered = (listed_before >= RESYNC_MIN_KNOWN
                  and len(new_units) >= RESYNC_NEW_RATIO * len(snap.units)
                  and len(listed_keys & snap.units.keys()) < (1 - RESYNC_NEW_RATIO) * listed_before)
    # Mass return: a big share of the listings reappears at once, e.g. after a long data glitch.
    mass_return = len(back_units) >= RESYNC_MIN_KNOWN and len(back_units) >= 0.5 * len(snap.units)
    if first_run or renumbered or mass_return:
        for key in new_units + back_units:
            known_units[key]["baseline"] = True
        for key in new_plans + back_plans:
            known_plans[key]["baseline"] = True
        reason = "Baseline saved" if first_run else "Re-synced"
        print(f"{reason}: {len(snap.plans)} layouts, {len(snap.units)} apartments. "
              "No per-apartment alerts this run.")
        if not first_run:
            what = (f"{len(new_units)} of {len(snap.units)} apartments came back with new numbers"
                    if renumbered else
                    f"{len(back_units)} apartments reappeared at once, likely the site recovering from a glitch")
            alerts.append({"title": f"{PROPERTY_NAME}: site data changed",
                           "message": f"{what}, so the watcher re-synced instead of sending an alert for each. "
                                      "Check the availability page for anything you want.",
                           "click": report_url() or PAGE_URL, "priority": 3, "tags": ["warning"],
                           "queued": now})
        return alerts

    fresh = new_units + back_units
    alerts += build_alerts(snap, fresh, set(back_units), new_plans, back_plans, now)
    if not fresh and not new_plans and not back_plans:
        print(f"No new layouts or apartments. {len(snap.units)} apartments in {len(snap.plans)} layouts.")
    return alerts


def main(now_dt: datetime | None = None) -> int:
    now_dt = now_dt or datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    state = load_state()

    try:
        snap = fetch_snapshot()
    except Exception as exc:  # never touch listings on a bad fetch
        state.setdefault("failing_since", now)
        failing_for = now_dt - datetime.fromisoformat(state["failing_since"])
        print(f"::warning::Check failed (failing for {int(failing_for.total_seconds() // 60)} min): "
              f"{type(exc).__name__}: {exc}")
        if failing_for >= FAIL_ALERT_AFTER and not state.get("failure_alerted"):
            state["failure_alerted"] = True
            queue(state, [{"title": f"{PROPERTY_NAME} watcher can't read the site",
                           "message": f"Checks have failed for {int(failing_for.total_seconds() // 3600)}+ hours. "
                                      f"Latest error: {type(exc).__name__}: {str(exc)[:300]}\n"
                                      "You'll get a note when it recovers.",
                           "click": PAGE_URL, "priority": 3, "tags": ["warning"], "queued": now}])
        # Exit 0 so GitHub doesn't email about every short outage; the alert above covers long ones.
        # Exit 1 only if alerts are stuck undelivered.
        return 0 if deliver(state, now_dt) else 1

    alerts = check(state, snap, now_dt)
    write_report(state, snap, now_dt)
    save_state(state)
    queue(state, alerts)
    return 0 if deliver(state, now_dt) else 1


if __name__ == "__main__":
    sys.exit(main())
