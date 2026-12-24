# Reveal on the Lake: availability alerts

Watches https://revealonthelake.com/floorplans/ and sends a push notification through
[ntfy](https://ntfy.sh) when an apartment or layout is listed.

**Current availability: [AVAILABILITY.md](AVAILABILITY.md).** Every layout and each of its
apartments: unit number, building, rent, move-in date, move-in special, and when it was
listed. New listings are marked 🆕. The page only changes when the listings do.

## Alerts

| Alert | When |
|---|---|
| **New apartment in A3: #1201** | An apartment is listed that wasn't there before, including one that was gone and is listed again. Several in the same layout at once are grouped ("3 new apartments in A2"). |
| **New layout: C2T** | A floor plan that has never been listed before appears, with its apartments. |
| **Layout back: C2T** | A floor plan that had nothing available is listed again, with its apartments. |

Each alert lists apartment numbers, buildings, rents, move-in dates and the current special,
plus how many apartments that layout has now. It has three buttons: **Open apartment** (or
**Open layout**), **Apply** (the leasing portal) and **All availability** (this repo's page).

You may also rarely get: *watcher can't read the site* (checks failing for 2+ hours),
*working again* when it recovers, and *site data changed* (see below).

## Avoiding false and missed alerts

- **Brief blips are ignored.** An apartment or layout only counts as gone after it is missing
  for 3 checks in a row, so a one-off hiccup in the site's data can't cause a "listed again"
  alert.
- **Partial data is ignored.** If more than half the listings vanish at once, it's treated as a
  site glitch and nothing is marked gone (unless it lasts 12 checks in a row).
- **No floods.** If the site renumbers its apartments, or a large batch reappears after a long
  glitch, you get one "site data changed" note instead of an alert per apartment. A real
  release of many new apartments still alerts normally.
- **Bad fetches change nothing.** Blocked pages, errors and malformed data never touch the
  saved state.
- **Alerts aren't lost.** Alerts wait in the state file until ntfy accepts them, so an ntfy
  outage delays them instead of dropping them.
- Leaving apartments never alert. Rent changes update the availability page without alerting.

## Setup

1. Pick a long random ntfy topic name and subscribe to it in the ntfy app (default server
   `ntfy.sh`). Anyone who knows the name can read and send to it, so keep it secret.
2. In this repo: **Settings → Secrets and variables → Actions → New repository secret**,
   name `NTFY_TOPIC`, value = the topic name.
3. **Actions** tab → *Watch floor plans* → **Run workflow** to run it once now. The first run
   records what's listed without alerting. Tick **Also send a test alert to your phone** to
   check that alerts arrive.

It checks about every 10 minutes. The main trigger is an external cron-job.org job that starts
the workflow every 10 minutes; GitHub's own schedule is a backup (GitHub often delays it to about
hourly). Public repositories get GitHub Actions minutes free.

## Settings

In `.github/workflows/watch.yml`:

- `cron`: how often to check. GitHub's minimum is every 5 minutes (`*/5 * * * *`), and
  scheduled runs can start a few minutes late.
- `ALERT_BEDROOMS`: only alert for these bedroom counts. Set to `"1,2"`: 1- and 2-bedroom
  apartments, including in layouts that have never been listed before. `""` means all.
- `ALERT_LAYOUTS`: only alert for these layouts, e.g. `"B1,B5,C2T"`. Empty means all.
  AVAILABILITY.md always lists everything.
- `URGENT_BEDROOMS`: alerts for these bedroom counts are sent as urgent (priority 5, with a 🚨).
  Set to `"2"`.
- `REMIND_AFTER_MINUTES`: each new-apartment alert is sent once more, marked "Reminder:", on the
  check after this many minutes, in case a phone push was missed. Skipped if the apartment is
  already gone. `"0"` turns reminders off.
- `ALERT_PRIORITY`: `4` (high, the default) or `5` (urgent: on Android, a longer vibration
  and a pop-over).

## Files

- `watch.py`: reads the floor plan data the page embeds, compares it with the saved state,
  queues and sends alerts, and rewrites `AVAILABILITY.md`.
- `notify.py`: publishes a message to ntfy, with retries.
- `state/floorplans.json`: every layout and apartment seen so far, plus undelivered alerts.
  The workflow commits it back when it changes, so the repo history is also a log.
- `tests/`: end-to-end tests against a snapshot of the real site data. They run on every
  code change (the *Tests* workflow), or locally with `python -m unittest discover -s tests -v`.
