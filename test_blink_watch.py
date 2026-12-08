"""Tests for the Teams card, history log and weekly summary. Run: python3 -m unittest -v"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import blink_watch as b

MON = dt.datetime(2026, 12, 7, 8, 0)  # a Monday


def polls(start, pattern, step=dt.timedelta(minutes=1)):
    """[(time, n), ...] one poll per minute from a list of free-connector counts."""
    return [(start + i * step, n) for i, n in enumerate(pattern)]


class CardTests(unittest.TestCase):
    def test_claimable_card_is_bare_with_button(self):
        # bare AdaptiveCard (no attachments) -> the flow's wait-for-response branch
        card = b.teams_card("Free", "Go", claimable=True, posted=dt.datetime(2026, 12, 8, 15, 4))
        self.assertEqual(card["type"], "AdaptiveCard")
        self.assertNotIn("attachments", card)
        self.assertEqual(card["actions"][0]["type"], "Action.Submit")
        self.assertEqual(card["actions"][0]["title"], b.CLAIM_BUTTON)
        self.assertIn("Posted 3:04 PM", [t["text"] for t in card["body"]])

    def test_plain_card_is_wrapped_without_button(self):
        card = b.teams_card("Taken", "Busy")
        self.assertEqual(card["type"], "message")
        self.assertNotIn("actions", card["attachments"][0]["content"])


class HistoryTests(unittest.TestCase):
    def test_append_and_read_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "history.csv"
            b.append_history(p, MON, 0)
            b.append_history(p, MON + dt.timedelta(minutes=1), 2)
            self.assertEqual(p.read_text().splitlines()[0], "time,available")
            self.assertEqual(b.read_history(p, MON), [(MON, 0), (MON + dt.timedelta(minutes=1), 2)])
            self.assertEqual(b.read_history(p, MON + dt.timedelta(seconds=30)),
                             [(MON + dt.timedelta(minutes=1), 2)])

    def test_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "history.csv"
            p.write_text("time,available\ngarbage\n2026-12-07T08:00:00,1\n")
            self.assertEqual(b.read_history(p, MON - dt.timedelta(days=1)), [(MON, 1)])


class SummaryTests(unittest.TestCase):
    def test_too_little_data(self):
        self.assertIsNone(b.summarize(polls(MON, [0] * 10)))

    def test_counts_free_ups_and_busy_stretch(self):
        # free 10 min, busy 30 min, free 20 min (60 polls)
        rows = polls(MON, [1] * 10 + [0] * 30 + [1] * 20)
        text = b.summarize(rows)
        self.assertIn("50% of watched hours", text)  # 30 free polls of 60
        self.assertIn("1 time a spot opened up", text)
        self.assertIn("about 30m on average", text)

    def test_gap_breaks_stretch(self):
        # busy before an overnight gap must not count as a stretch or a free-up
        day1 = polls(MON, [1] * 30 + [0] * 30)
        day2 = polls(MON + dt.timedelta(days=1), [1] * 30)
        text = b.summarize(day1 + day2)
        self.assertIn("0 times a spot opened up", text)
        self.assertNotIn("stayed full", text)

    def test_best_slot(self):
        rows = polls(MON, [0] * 60) + polls(MON + dt.timedelta(hours=1), [1] * 60)
        self.assertIn("Best bets: Mon 9am–10am (100%)", b.summarize(rows))


class WeeklySendTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hist = Path(self.dir.name) / "history.csv"
        self.state = Path(self.dir.name) / "state.json"
        for when, n in polls(MON - dt.timedelta(days=3), [1] * 30 + [0] * 40):
            b.append_history(self.hist, when, n)
        self.cfg = {"teams_webhook_url": "https://example.invalid/hook", "charger_name": "X"}

    def tearDown(self):
        self.dir.cleanup()

    def test_sends_once_on_monday_morning(self):
        with mock.patch.object(b, "notify_teams") as nt:
            self.assertFalse(b.maybe_send_summary(self.cfg, MON - dt.timedelta(minutes=1), self.hist, self.state))
            self.assertTrue(b.maybe_send_summary(self.cfg, MON, self.hist, self.state))
            self.assertFalse(b.maybe_send_summary(self.cfg, MON + dt.timedelta(hours=1), self.hist, self.state))
        self.assertEqual(nt.call_count, 1)
        self.assertEqual(nt.call_args.args[1], "X: last 7 days")
        self.assertEqual(json.loads(self.state.read_text())["last_sent"], "2026-12-07")

    def test_not_on_other_days_or_without_teams(self):
        with mock.patch.object(b, "notify_teams") as nt:
            self.assertFalse(b.maybe_send_summary(self.cfg, MON + dt.timedelta(days=1), self.hist, self.state))
            self.assertFalse(b.maybe_send_summary({}, MON, self.hist, self.state))
        nt.assert_not_called()


if __name__ == "__main__":
    unittest.main()


def _charger(serial, name, watts, port_id, status):
    return {"serialNumber": serial, "portName": name, "maxPower": watts,
            "portId": port_id, "status": status}


SAMPLE = [{"chargers": [
    _charger("BAE607063", "PORT-1", 7200, "d9ac0aa1-4972-3e61-1307-300000208801", "CHARGING"),
    _charger("BAE607064", "PORT-1", 7200, "d9ac0aa1-4972-3e61-1307-300000208861", "CHARGING"),
    _charger("BAE700869", "Series 7 Port - 1", 10400, "89639c33-ef53-44eb-1307-cb0f0c96114a", "CHARGING"),
    _charger("BAE700869", "Series 7 Port - 2", 10400, "f198cff2-5916-4b5d-1307-1ea239ed53ab", "AVAILABLE"),
]}]


class PortParseTests(unittest.TestCase):
    def test_labels(self):
        ports = b.parse_ports(SAMPLE)
        self.assertEqual([p["label"] for p in ports],
                         ["7.2 kW #063", "7.2 kW #064", "10.4 kW Port 1", "10.4 kW Port 2"])
        self.assertEqual([p["status"] for p in ports],
                         ["CHARGING", "CHARGING", "CHARGING", "AVAILABLE"])

    def test_label_override(self):
        ports = b.parse_ports(SAMPLE, {"f198cff2-5916-4b5d-1307-1ea239ed53ab": "Back wall"})
        self.assertEqual(ports[3]["label"], "Back wall")

    def test_dict_response(self):
        self.assertEqual(b.parse_ports(SAMPLE[0]), b.parse_ports(SAMPLE))
