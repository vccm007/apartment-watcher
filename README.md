# Reveal on the Lake: availability alerts

Checks https://revealonthelake.com/floorplans/ every hour and sends push
notifications through [ntfy](https://ntfy.sh) when something new shows up.

**Current availability: [AVAILABILITY.md](AVAILABILITY.md).** It lists every layout
and each of its apartments (unit number, building, rent, move-in date, when it was
listed), refreshed every hour. New listings are marked 🆕.

## Alerts

| Alert | When |
|---|---|
| **New apartment in A3: #1201** | An apartment is listed that wasn't there before, including one that was taken off and listed again. Several at once in the same layout are grouped into one alert ("3 new apartments in A2"). |
| **New layout: C2T** | A floor plan that has never been listed before appears, with its apartments. |
| **Layout back: C2T** | A known floor plan that had no availability is listed again, with its apartments. |

Each alert lists the apartment numbers, buildings, rents and move-in dates, plus how
many that layout has available now. Tapping it opens the apartment's page, or the
layout's page if several apartments are listed.

The site only shows layouts that have something available. About 9 are listed today,
and its IDs go up to 16, so some layouts are hidden until a unit opens up.

## Setup

1. In the ntfy app, subscribe to the topic in `.github/workflows/watch.yml`
   (`NTFY_TOPIC`), on the default server `ntfy.sh`.
2. The workflow runs every hour, at 17 minutes past. To run it now: **Actions** tab →
   *Watch floor plans* → **Run workflow**. GitHub can start scheduled runs a few
   minutes late.

## Files

- `watch.py`: reads the page's built-in floor plan data, compares it with the saved
  state, sends alerts and rewrites `AVAILABILITY.md`.
- `notify.py`: sends a message through ntfy.
- `state/floorplans.json`: every layout and apartment seen so far. The workflow commits
  it back after each run, so the repository's history doubles as a log.

## Notes

- The first run with apartment tracking records what's listed without alerting.
  Alerts start on the next change.
- If the site can't be read, the saved state is left alone, so you won't get false
  alerts. After 6 failed checks in a row (about 6 hours) you get a single
  "watcher can't read the site" alert.
- To check more or less often, change the `cron` line in the workflow file.
  For example, `*/30 * * * *` checks every 30 minutes.
- Run locally with: `NTFY_TOPIC=your-topic python watch.py`
