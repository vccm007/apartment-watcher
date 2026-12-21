# Reveal on the Lake: new layout alerts

Checks https://revealonthelake.com/floorplans/ every hour and sends a push
notification through [ntfy](https://ntfy.sh) when a floor plan shows up:

- **New layout**: a floor plan that has never been listed before.
- **Layout back**: a known floor plan that had dropped off the page and is listed again.

The site only lists layouts that currently have units available. About 9 are listed
today, and its IDs go up to 16, so some layouts are hidden until a unit opens up.
That's why the second kind of alert exists.

Each alert names the layout, its beds/baths, square footage, rent range and number of
available units. Tapping it opens that layout's page.

## Setup

1. In the ntfy app, subscribe to the topic in `.github/workflows/watch.yml`
   (`NTFY_TOPIC`), on the default server `ntfy.sh`.
2. Push this folder to a **private** GitHub repository.
3. In the repository's **Actions** tab, enable workflows if asked, then open
   *Watch floor plans* → **Run workflow** to run it once by hand.

It then runs on its own every hour, at 17 minutes past. GitHub can start scheduled runs
a few minutes late.

## Files

- `watch.py`: reads the page's built-in floor plan data, compares it with the saved
  list and sends any alerts.
- `notify.py`: sends a message through ntfy.
- `state/floorplans.json`: every layout seen so far. The workflow commits it back after
  each run, so the repository holds the history.

## Notes

- If the site can't be read, the saved list is left alone, so you won't get false
  alerts. After 6 failed checks in a row (about 6 hours) you get a single
  "watcher can't read the site" alert.
- To check more or less often, change the `cron` line in the workflow file.
  For example, `*/30 * * * *` checks every 30 minutes.
- Run locally with: `NTFY_TOPIC=your-topic python watch.py`
