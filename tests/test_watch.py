"""End-to-end tests for watch.py, run against a snapshot of the real site's data.

Run: python -m unittest discover -s tests -v
"""

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import notify  # noqa: E402
import watch  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / "fixture_data.json").read_text())
T0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def page(data: dict) -> str:
    """Wrap data the way the site does, recomputing per-layout counts like the site."""
    data = copy.deepcopy(data)
    counts = {}
    for u in data["units"]:
        counts[u["floorplan_id"]] = counts.get(u["floorplan_id"], 0) + 1
    data["floorplans"] = [dict(p, availability_count=counts[p["id"]])
                          for p in data["floorplans"] if p["id"] in counts]
    return ('<html><script type="application/json" id="jd-fp-data-script-app">'
            + json.dumps(data) + "</script></html>")


def without(apartments=(), layouts=()) -> dict:
    d = copy.deepcopy(FIXTURE)
    d["units"] = [u for u in d["units"]
                  if u["apartment_number"] not in apartments and u["floorplan_title"] not in layouts]
    return d


def apts(layout: str) -> list[str]:
    return [u["apartment_number"] for u in FIXTURE["units"] if u["floorplan_title"] == layout]


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(watch, "STATE_FILE", tmp / "state.json"),
            mock.patch.object(watch, "REPORT_FILE", tmp / "AVAILABILITY.md"),
            mock.patch.object(watch, "REPO", "owner/repo"),
            mock.patch.object(watch.notify, "send", side_effect=self._send),
            mock.patch.object(watch.time, "sleep"),  # retries don't actually wait in tests
            mock.patch.object(watch, "REMIND_AFTER", timedelta(0)),  # reminders have their own tests
        ]
        for p in self.patches:
            p.start()
        self.sent = []
        self.ntfy_down = False
        self.now = T0

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _send(self, title, message, click=None, priority=4, buttons=None, tags=None):
        if self.ntfy_down:
            raise notify.NotifyError("ntfy publish failed: HTTP 503")
        self.sent.append({"title": title, "message": message, "click": click,
                          "priority": priority, "buttons": buttons or []})
        return "id"

    def run_with(self, data=None, html=None, error=None, pages=None) -> int:
        """One check, 5 minutes after the previous one. Returns the exit code."""
        self.now += timedelta(minutes=5)
        if pages is not None:  # successive fetches within this one check
            fetch = mock.patch.object(watch, "fetch_html", side_effect=pages)
        elif error is not None:
            fetch = mock.patch.object(watch, "fetch_html", side_effect=error)
        else:
            fetch = mock.patch.object(watch, "fetch_html", return_value=html or page(data or FIXTURE))
        with fetch, mock.patch("sys.stdout"):
            return watch.main(self.now)

    def take(self):
        sent, self.sent = self.sent, []
        return sent

    def state(self):
        return json.loads(watch.STATE_FILE.read_text())

    def baseline(self, data=None):
        self.assertEqual(self.run_with(data), 0)
        self.assertEqual(self.take(), [], "first run must not alert")

    # ---------------------------------------------------------- basics

    def test_first_run_is_silent_and_marks_baseline(self):
        self.baseline()
        st = self.state()
        self.assertEqual(len(st["units"]), 41)
        self.assertEqual(len(st["plans"]), 9)
        self.assertTrue(all(u["baseline"] for u in st["units"].values()))
        report = watch.REPORT_FILE.read_text()
        self.assertIn("41 apartments in 9 layouts", report)
        self.assertNotIn("🆕 |", report)

    def test_no_change_sends_nothing_and_rewrites_nothing(self):
        self.baseline()
        state_before = watch.STATE_FILE.read_text()
        report_before = watch.REPORT_FILE.read_text()
        for _ in range(5):
            self.run_with()
        self.assertEqual(self.take(), [])
        self.assertEqual(watch.STATE_FILE.read_text(), state_before, "state must not change: no commit")
        self.assertEqual(watch.REPORT_FILE.read_text(), report_before, "report must not change: no commit")

    def test_one_new_apartment(self):
        target = apts("A3")[0]
        self.baseline(without([target]))
        self.run_with()
        [a] = self.take()
        self.assertEqual(a["title"], f"New apartment in A3: #{target}")
        unit = next(u for u in FIXTURE["units"] if u["apartment_number"] == target)
        self.assertIn(f"${int(unit['rent_min']):,}", a["message"])
        self.assertIn("Special:", a["message"])
        self.assertIn("A3 (1 bd / 1 ba · 786 sq ft) now has 5 apartments available", a["message"])
        self.assertEqual(a["click"], "https://revealonthelake.com" + unit["permalink"])
        labels = [b[0] for b in a["buttons"]]
        self.assertEqual(labels, ["Open apartment", "Apply", "All availability"])
        self.assertEqual(a["priority"], 4)
        self.assertIn("🆕", watch.REPORT_FILE.read_text())
        # and it isn't sent twice
        self.run_with()
        self.assertEqual(self.take(), [])

    def test_several_new_apartments_in_one_layout_are_grouped(self):
        three = apts("A2")[:3]
        self.baseline(without(three))
        self.run_with()
        [a] = self.take()
        self.assertEqual(a["title"], "3 new apartments in A2")
        for n in three:
            self.assertIn(f"#{n}", a["message"])
        self.assertEqual(a["buttons"][0][0], "Open layout")

    def test_new_apartments_in_two_layouts_send_two_alerts(self):
        self.baseline(without([apts("A1")[0], apts("B1")[0]]))
        self.run_with()
        titles = sorted(a["title"] for a in self.take())
        self.assertEqual(len(titles), 2)
        self.assertTrue(titles[0].startswith("New apartment in A1"))
        self.assertTrue(titles[1].startswith("New apartment in B1"))

    def test_long_list_is_truncated(self):
        self.baseline(without(apts("A2")))   # A2 has 18 apartments, whole layout new
        self.run_with()
        [a] = self.take()
        self.assertEqual(a["title"], "New layout at Reveal on the Lake: A2")
        self.assertIn("+10 more", a["message"])

    # ---------------------------------------------------------- false-alert guards

    def test_brief_disappearance_does_not_alert(self):
        target = apts("B5")[0]
        self.baseline()
        for _ in range(watch.GONE_AFTER_CHECKS - 1):
            self.run_with(without([target]))
        self.run_with()
        self.assertEqual(self.take(), [], "a blip shorter than the grace period must not alert")
        self.assertNotIn("missing_checks", self.state()["units"][target])

    def test_relisted_after_really_gone_alerts(self):
        target = apts("B5")[0]
        self.baseline()
        for _ in range(watch.GONE_AFTER_CHECKS):
            self.run_with(without([target]))
        self.assertFalse(self.state()["units"][target]["listed"])
        self.assertEqual(self.take(), [], "an apartment leaving never alerts")
        self.run_with()
        [a] = self.take()
        self.assertEqual(a["title"], f"New apartment in B5: #{target}")
        self.assertIn("listed again", a["message"])

    def test_layout_gone_and_back(self):
        self.baseline()
        for _ in range(watch.GONE_AFTER_CHECKS):
            self.run_with(without(layouts=["C2T"]))
        self.assertEqual(self.take(), [])
        self.run_with()
        [a] = self.take()  # one alert for the layout, not one more per apartment
        self.assertEqual(a["title"], "Layout back at Reveal on the Lake: C2T")
        for n in apts("C2T"):
            self.assertIn(f"#{n}", a["message"])

    def test_partial_data_glitch_does_not_alert(self):
        self.baseline()
        partial = copy.deepcopy(FIXTURE)
        partial["units"] = partial["units"][:10]
        for _ in range(8):  # well past the grace period
            self.run_with(partial)
        self.run_with()
        self.assertEqual(self.take(), [], "recovering from partial data must not alert")
        self.assertTrue(all(u["listed"] for u in self.state()["units"].values()))

    def test_lasting_big_drop_is_eventually_accepted(self):
        self.baseline()
        partial = copy.deepcopy(FIXTURE)
        partial["units"] = partial["units"][:10]
        for _ in range(watch.GLITCH_ACCEPT_AFTER + watch.GONE_AFTER_CHECKS):
            self.run_with(partial)
        listed = sum(u["listed"] for u in self.state()["units"].values())
        self.assertEqual(listed, 10)
        self.assertEqual(self.take(), [])

    def test_renumbered_apartments_resync_with_one_note(self):
        self.baseline()
        renum = copy.deepcopy(FIXTURE)
        for u in renum["units"]:
            u["apartment_number"] = "X" + u["apartment_number"]
        self.run_with(renum)
        [a] = self.take()
        self.assertIn("site data changed", a["title"])
        self.run_with(renum)
        self.assertEqual(self.take(), [])

    def test_big_real_release_still_alerts(self):
        self.baseline()
        data = copy.deepcopy(FIXTURE)
        template = next(u for u in data["units"] if u["floorplan_title"] == "B1")
        for i in range(60):  # a new building opens with 60 B1 apartments
            data["units"].append(dict(template, apartment_number=f"40{i:03d}"))
        self.run_with(data)
        [a] = self.take()
        self.assertEqual(a["title"], "60 new apartments in B1")
        self.assertIn("+52 more", a["message"])

    def test_mass_return_after_long_glitch_sends_one_note(self):
        self.baseline()
        partial = copy.deepcopy(FIXTURE)
        partial["units"] = partial["units"][:10]
        for _ in range(watch.GLITCH_ACCEPT_AFTER + watch.GONE_AFTER_CHECKS):
            self.run_with(partial)
        self.run_with()
        [a] = self.take()
        self.assertIn("site data changed", a["title"])
        self.assertIn("reappeared at once", a["message"])

    def test_bad_pages_never_touch_state(self):
        self.baseline()
        before = self.state()
        empty_units = copy.deepcopy(FIXTURE)
        empty_units["units"] = []
        bad_pages = [
            "<html>Access denied</html>",
            '<script type="application/json" id="jd-fp-data-script-app">{not json</script>',
            '<script type="application/json" id="jd-fp-data-script-app">{"floorplans": []}</script>',
            '<script type="application/json" id="jd-fp-data-script-app">'
            + json.dumps(empty_units) + "</script>",  # layouts claim availability, no apartments
        ]
        for html in bad_pages:
            self.assertEqual(self.run_with(html=html), 0)
        after = self.state()
        self.assertEqual(after["units"], before["units"])
        self.assertEqual(after["plans"], before["plans"])
        self.run_with()
        self.assertEqual(self.take(), [])

    def test_page_without_data_is_refetched_in_the_same_check(self):
        target = apts("B1")[0]
        self.baseline(without([target]))
        self.assertEqual(self.run_with(pages=["<html><title>Oops</title></html>", page(FIXTURE)]), 0)
        [a] = self.take()
        self.assertEqual(a["title"], f"New apartment in B1: #{target}")
        self.assertNotIn("failing_since", self.state())

    def test_page_without_data_three_times_counts_as_failed_check(self):
        self.baseline()
        before = self.state()["units"]
        bad = "<html><title>Oops</title></html>"
        self.assertEqual(self.run_with(pages=[bad, bad, bad]), 0)
        self.assertIn("failing_since", self.state())
        self.assertEqual(self.state()["units"], before)

    def test_network_errors_alert_once_after_two_hours_then_recover(self):
        self.baseline()
        err = watch.requests.ConnectionError("timed out")
        for _ in range(24):  # first failure + 23 more = 1h55m of failing
            self.run_with(error=err)
        self.assertEqual(self.take(), [])
        self.run_with(error=err)
        [a] = self.take()
        self.assertIn("can't read the site", a["title"])
        for _ in range(10):
            self.run_with(error=err)
        self.assertEqual(self.take(), [], "only one failure alert")
        self.run_with()
        [a] = self.take()
        self.assertIn("working again", a["title"])
        self.assertNotIn("failing_since", self.state())

    def test_short_outage_is_silent(self):
        self.baseline()
        for _ in range(3):
            self.run_with(error=watch.requests.ConnectionError("x"))
        self.run_with()
        self.assertEqual(self.take(), [])

    # ---------------------------------------------------------- delivery

    def test_alert_survives_ntfy_outage_and_is_sent_once(self):
        target = apts("C2T")[0]
        self.baseline(without([target]))
        self.ntfy_down = True
        self.assertEqual(self.run_with(), 0, "a brief ntfy hiccup shouldn't fail the run")
        self.assertEqual(len(self.state()["pending_alerts"]), 1)
        for _ in range(6):
            code = self.run_with()
        self.assertEqual(code, 1, "an alert stuck for 30+ minutes should fail the run visibly")
        self.assertEqual(len(self.state()["pending_alerts"]), 1, "queued once, not re-queued")
        self.ntfy_down = False
        self.assertEqual(self.run_with(), 0)
        [a] = self.take()
        self.assertEqual(a["title"], f"New apartment in C2T: #{target}")
        self.assertNotIn("pending_alerts", self.state())
        self.run_with()
        self.assertEqual(self.take(), [])

    def test_missing_topic_keeps_alerts_queued(self):
        target = apts("A1")[0]
        self.baseline(without([target]))
        with mock.patch.object(watch.notify, "send", side_effect=notify.NotifyError("NTFY_TOPIC is not set")):
            self.run_with()
        self.assertEqual(len(self.state()["pending_alerts"]), 1)
        self.run_with()
        self.assertEqual(len(self.take()), 1)

    # ---------------------------------------------------------- options and edge cases

    def test_alert_layouts_filter(self):
        self.baseline(without([apts("A1")[0], apts("B1")[0]]))
        with mock.patch.object(watch, "ALERT_LAYOUTS", {"B1"}):
            self.run_with()
        [a] = self.take()
        self.assertIn("B1", a["title"])

    def test_alert_bedrooms_filter(self):
        # new apartments in a 1-bed (A1), 2-bed (B1) and 3-bed (C2T) layout
        self.baseline(without([apts("A1")[0], apts("B1")[0], apts("C2T")[0]]))
        with mock.patch.object(watch, "ALERT_BEDROOMS", {1, 2}):
            self.run_with()
        titles = sorted(a["title"] for a in self.take())
        self.assertEqual(len(titles), 2)
        self.assertIn("A1", titles[0])
        self.assertIn("B1", titles[1])

    def test_alert_bedrooms_filter_covers_new_layouts(self):
        self.baseline()
        data = copy.deepcopy(FIXTURE)
        two_bed = dict(data["units"][0], apartment_number="88001", floorplan_id=77,
                       floorplan_title="B9", bedrooms="2")
        three_bed = dict(data["units"][0], apartment_number="88002", floorplan_id=78,
                         floorplan_title="C9", bedrooms="3")
        data["units"] += [two_bed, three_bed]
        data["floorplans"] += [dict(data["floorplans"][0], id=77, slug="b9", title="B9", bedrooms="2"),
                               dict(data["floorplans"][0], id=78, slug="c9", title="C9", bedrooms="3")]
        with mock.patch.object(watch, "ALERT_BEDROOMS", {1, 2}):
            self.run_with(data)
        [a] = self.take()
        self.assertEqual(a["title"], "New layout at Reveal on the Lake: B9")

    def test_urgent_bedrooms(self):
        self.baseline(without([apts("A1")[0], apts("B2T")[0]]))
        with mock.patch.object(watch, "URGENT_BEDROOMS", {2}):
            self.run_with()
        by_layout = {("B2T" if "B2T" in a["title"] else "A1"): a for a in self.take()}
        self.assertEqual(by_layout["B2T"]["priority"], 5)
        self.assertEqual(by_layout["A1"]["priority"], 4)

    def test_reminder_sent_once_on_next_check(self):
        target = apts("B1")[0]
        self.baseline(without([target]))
        with mock.patch.object(watch, "REMIND_AFTER", timedelta(minutes=9)):
            self.run_with()                       # alert
            [a] = self.take()
            self.assertEqual(a["title"], f"New apartment in B1: #{target}")
            self.run_with()                       # +5 min: not due yet
            self.assertEqual(self.take(), [])
            self.run_with()                       # +10 min: reminder
            [r] = self.take()
            self.assertEqual(r["title"], f"Reminder: New apartment in B1: #{target}")
            self.assertEqual(r["message"], a["message"])
            for _ in range(4):                    # and only once
                self.run_with()
            self.assertEqual(self.take(), [])
            self.assertNotIn("pending_alerts", self.state())

    def test_reminder_skipped_if_apartment_gone(self):
        target = apts("B1")[0]
        self.baseline(without([target]))
        with mock.patch.object(watch, "REMIND_AFTER", timedelta(minutes=9)), \
                mock.patch.object(watch, "GONE_AFTER_CHECKS", 1):
            self.run_with()
            self.take()
            self.run_with(without([target]))      # taken right away
            self.run_with(without([target]))
            self.assertEqual(self.take(), [], "no reminder for an apartment that's gone")
            self.assertNotIn("pending_alerts", self.state())

    def test_reminder_does_not_count_as_stuck(self):
        target = apts("A1")[0]
        self.baseline(without([target]))
        with mock.patch.object(watch, "REMIND_AFTER", timedelta(hours=2)):
            self.assertEqual(self.run_with(), 0)
            for _ in range(8):  # 40 minutes with a not-yet-due reminder queued
                self.assertEqual(self.run_with(), 0)

    def test_apartment_with_unknown_layout_still_alerts(self):
        self.baseline()
        data = copy.deepcopy(FIXTURE)
        extra = dict(data["units"][0], apartment_number="99999", floorplan_id=99, floorplan_title="Z9")
        data["units"].append(extra)
        self.run_with(data)
        [a] = self.take()
        self.assertEqual(a["title"], "New apartment in Z9: #99999")

    def test_rent_change_updates_report_without_alert(self):
        self.baseline()
        data = copy.deepcopy(FIXTURE)
        data["units"][0]["rent_min"] = "999"
        self.run_with(data)
        self.assertEqual(self.take(), [])
        self.assertIn("$999", watch.REPORT_FILE.read_text())

    def test_upgrade_from_previous_state_format(self):
        """State written by the previous version must not trigger alerts."""
        old_state = {"consecutive_failures": 0, "plans": {}, "units": {}}
        for p in FIXTURE["floorplans"]:
            old_state["plans"][str(p["id"])] = {"title": p["title"], "slug": p["slug"], "bedrooms": p["bedrooms"],
                                                "first_seen": "2026-12-21T07:09:27+00:00", "listed": True}
        for u in FIXTURE["units"]:
            old_state["units"][u["apartment_number"]] = {
                "apartment": u["apartment_number"], "floorplan_id": str(u["floorplan_id"]),
                "floorplan": u["floorplan_title"], "rent": int(u["rent_min"]), "baseline": True,
                "first_seen": "2026-12-21T07:24:30+00:00", "listed_since": "2026-12-21T07:24:30+00:00",
                "listed": True}
        watch.STATE_FILE.write_text(json.dumps(old_state))
        self.run_with()
        self.assertEqual(self.take(), [])
        self.assertNotIn("consecutive_failures", self.state())


class ParseTest(unittest.TestCase):
    def test_parse_real_fixture(self):
        snap = watch.parse(page(FIXTURE))
        self.assertEqual(len(snap.units), 41)
        self.assertEqual(len(snap.plans), 9)
        self.assertTrue(snap.lease_url.startswith("https://revealonthelake.securecafe.com/"))
        u = snap.units[apts("A3")[0]]
        self.assertEqual(u["floorplan"], "A3")
        self.assertTrue(u["url"].startswith("https://revealonthelake.com/floorplans/unit-"))
        self.assertNotIn("Available", u["available"])
        self.assertNotIn("Terms", u["special"])

    def test_short_special(self):
        self.assertEqual(
            watch.short_special([{"name": "6 weeks free on 12 to 15 month leases. Terms & Restrictions apply."}]),
            "6 weeks free on 12 to 15 month leases")
        self.assertIsNone(watch.short_special([]))
        self.assertIsNone(watch.short_special(None))


if __name__ == "__main__":
    unittest.main()
