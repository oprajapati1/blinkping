"""Tests for the Teams card, history log and weekly summary. Run: python3 -m unittest -v"""
import contextlib
import datetime as dt
import io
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

    def test_missing_port_id_gets_distinct_ids(self):
        data = [{"chargers": [
            {"serialNumber": "S1", "portName": "Port - 1", "maxPower": 7200, "status": "AVAILABLE"},
            {"serialNumber": "S2", "portName": "Port - 2", "maxPower": 7200, "status": "CHARGING"},
            {"maxPower": 7200, "status": "CHARGING"},
            {"maxPower": 7200, "status": "CHARGING", "portId": ""},
        ]}]
        ids = [p["id"] for p in b.parse_ports(data)]
        self.assertEqual(ids[:2], ["S1:Port - 1", "S2:Port - 2"])
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(ids[2:], ["idx2", "idx3"])

    def test_non_numeric_max_power_gives_zero_kw(self):
        data = [{"chargers": [{"portId": "x", "maxPower": "n/a", "status": "AVAILABLE"}]}]
        self.assertEqual(b.parse_ports(data)[0]["kw"], 0.0)


class PortEventTests(unittest.TestCase):
    P1, P2, P4 = ("d9ac0aa1-4972-3e61-1307-300000208801", "d9ac0aa1-4972-3e61-1307-300000208861",
                  "f198cff2-5916-4b5d-1307-1ea239ed53ab")

    def ports(self, **over):
        ports = b.parse_ports(SAMPLE)
        for p in ports:
            if p["id"] in over:
                p["status"] = over[p["id"]]
        return ports

    def prev(self, **over):
        return {p["id"]: p["status"] for p in self.ports(**over)}

    def kinds(self, prev, ports):
        return [(k, p["id"]) for k, p in b.port_events(prev, ports)]

    def test_first_poll_opens_available(self):
        ports = self.ports()
        self.assertEqual(b.port_events(None, ports), [("open", ports[3])])

    def test_charging_to_available_is_open(self):
        self.assertEqual(self.kinds(self.prev(**{self.P1: "CHARGING"}), self.ports(**{self.P1: "AVAILABLE"})),
                         [("open", self.P1)])

    def test_available_to_charging_is_taken(self):
        self.assertEqual(self.kinds(self.prev(), self.ports(**{self.P4: "CHARGING"})), [("taken", self.P4)])

    def test_available_to_suspended_is_taken(self):
        self.assertEqual(self.kinds(self.prev(), self.ports(**{self.P4: "SUSPENDED_EV"})), [("taken", self.P4)])

    def test_available_to_faulted_is_unavailable(self):
        self.assertEqual(self.kinds(self.prev(), self.ports(**{self.P4: "FAULTED"})), [("unavailable", self.P4)])

    def test_charging_to_faulted_no_event(self):
        self.assertEqual(self.kinds(self.prev(), self.ports(**{self.P1: "FAULTED"})), [])

    def test_faulted_to_charging_no_event(self):
        self.assertEqual(self.kinds(self.prev(**{self.P1: "FAULTED"}), self.ports()), [])

    def test_two_open_in_one_poll(self):
        got = self.kinds(self.prev(), self.ports(**{self.P1: "AVAILABLE", self.P2: "AVAILABLE"}))
        self.assertEqual(got, [("open", self.P1), ("open", self.P2)])

    def test_port_missing_from_ports_no_event(self):
        prev = self.prev()
        prev["gone"] = "AVAILABLE"
        self.assertEqual(self.kinds(prev, self.ports()), [])

    def test_port_absent_from_prev_counts_as_open(self):
        prev = self.prev()
        del prev[self.P4]
        self.assertEqual(self.kinds(prev, self.ports()), [("open", self.P4)])

    def test_is_occupied(self):
        for s in ("CHARGING", "PREPARING", "FINISHING", "OCCUPIED", "SUSPENDED_EVSE"):
            self.assertTrue(b.is_occupied(s), s)
        for s in ("AVAILABLE", "FAULTED", "UNAVAILABLE", ""):
            self.assertFalse(b.is_occupied(s), s)

    def test_event_text(self):
        p = dict(self.ports()[3])
        self.assertEqual(b.event_text("open", p, 2, 4), ("\u26a1 10.4 kW Port 2 is open", "2 of 4 free. Go plug in."))
        self.assertEqual(b.event_text("taken", p, 1, 4), ("10.4 kW Port 2 taken", "1 of 4 free."))
        p["status"] = "FAULTED"
        self.assertEqual(b.event_text("unavailable", p, 0, 4),
                         ("10.4 kW Port 2 is unavailable (status: FAULTED)", "0 of 4 free."))


class PortsPollTests(unittest.TestCase):
    P4 = "f198cff2-5916-4b5d-1307-1ea239ed53ab"

    def data(self, p4=None):
        chargers = [dict(c) for c in SAMPLE[0]["chargers"]]
        if p4 is None:
            chargers = [c for c in chargers if c["portId"] != self.P4]
        else:
            for c in chargers:
                if c["portId"] == self.P4:
                    c["status"] = p4
        return [{"chargers": chargers}]

    def poll(self, prev, data, seen=None, cfg=None):
        with mock.patch.object(b, "notify") as n, mock.patch.object(b, "notify_teams") as nt:
            out = b.handle_ports_poll(cfg or {}, prev, data, set() if seen is None else seen)
        return out, n, nt

    def test_first_poll_open(self):
        (prev, free, total), n, nt = self.poll(None, SAMPLE)
        self.assertEqual((free, total), (1, 4))
        n.assert_called_once_with({}, "10.4 kW Port 2 is open", "1 of 4 free. Go plug in.",
                                  priority="urgent", teams=False)
        nt.assert_called_once_with({}, "\u26a1 10.4 kW Port 2 is open", "1 of 4 free. Go plug in.",
                                   claimable=True)
        self.assertEqual(prev[self.P4], "AVAILABLE")

    def test_missing_port_does_not_reopen(self):
        calls = 0
        prev = None
        for d in (SAMPLE, self.data(None), SAMPLE):
            (prev, _, _), n, nt = self.poll(prev, d)
            calls += nt.call_count
        self.assertEqual(calls, 1)

    def test_taken_is_low_priority(self):
        prev = b.merge_prev(None, b.parse_ports(SAMPLE))
        _, n, nt = self.poll(prev, self.data("CHARGING"))
        self.assertEqual(n.call_args.args[1], "10.4 kW Port 2 taken")
        self.assertEqual(n.call_args.kwargs["priority"], "low")

    def test_taken_routing_follows_config(self):
        prev = b.merge_prev(None, b.parse_ports(SAMPLE))
        for cfg, teams, phone in (({}, True, False),
                                  ({"teams_when_taken": False, "notify_when_taken": True}, False, True)):
            _, n, _ = self.poll(prev, self.data("CHARGING"), cfg=cfg)
            self.assertEqual(n.call_args.kwargs["teams"], teams)
            self.assertEqual(n.call_args.kwargs["phone"], phone)

    def test_unavailable_route(self):
        prev = b.merge_prev(None, b.parse_ports(SAMPLE))
        _, n, _ = self.poll(prev, self.data("FAULTED"))
        self.assertEqual(n.call_args.args[1], "10.4 kW Port 2 is unavailable (status: FAULTED)")
        self.assertEqual(n.call_args.kwargs["priority"], "low")

    def test_empty_response_raises_without_notify(self):
        for bad in ({"foo": 1}, []):
            with mock.patch.object(b, "notify") as n, mock.patch.object(b, "notify_teams") as nt:
                with self.assertRaises(KeyError):
                    b.handle_ports_poll({}, None, bad, set())
            n.assert_not_called()
            nt.assert_not_called()

    def test_missing_port_ids_open_once(self):
        data = [{"chargers": [
            {"serialNumber": "A", "portName": "p", "maxPower": 7200, "status": "AVAILABLE"},
            {"serialNumber": "B", "portName": "p", "maxPower": 7200, "status": "CHARGING"},
        ]}]
        prev, opens = None, 0
        for _ in range(2):
            (prev, _, _), _, nt = self.poll(prev, data)
            opens += nt.call_count
        self.assertEqual(opens, 1)

    def test_new_status_printed_once(self):
        seen = set()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            prev = None
            for _ in range(2):
                (prev, _, _), _, _ = self.poll(prev, self.data("FAULTED"), seen)
        self.assertEqual(buf.getvalue().count("new status seen: FAULTED"), 1)


if __name__ == "__main__":
    unittest.main()
