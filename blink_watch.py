#!/usr/bin/env python3
"""
blink_watch.py: poll a Blink charger's status and push a phone alert when it frees up.

How it works:
  1. You capture ONE request the Blink app makes for your charger (as a cURL command)
     and save it to request.curl.
  2. `python3 blink_watch.py inspect` replays it once and prints every field in the
     JSON response, so you can pick the field holding the charger status.
  3. Put that field path in config.json, then `python3 blink_watch.py run`.

Standard library only. Python 3.9+.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import json
import os
import random
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"
DEFAULT_CURL = HERE / "request.curl"
DEFAULT_TOKEN = HERE / "token.json"

# Blink's Keycloak login. token.json holds the app's offline refresh token.
TOKEN_URL = "https://account.blinknetwork.com/auth/realms/blinkcharging/protocol/openid-connect/token"
CLIENT_ID = "mobile-app"
REFRESH_MARGIN = 3600  # refresh when the access token has under an hour left

# Headers the replay must not copy: urllib sets these itself.
DROP_HEADERS = {"content-length", "host", "connection"}


# ---------------------------------------------------------------- cURL parsing

def parse_curl(text: str) -> dict[str, Any]:
    """Turn a 'Copy as cURL' command into method, url, headers, body."""
    text = text.replace("\\\r\n", " ").replace("\\\n", " ").strip()
    tokens = shlex.split(text)
    if not tokens or tokens[0] != "curl":
        raise ValueError("request.curl must start with 'curl'")

    method = None
    url = None
    headers: dict[str, str] = {}
    body = None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if tok in ("-H", "--header"):
            name, _, value = nxt.partition(":")
            headers[name.strip()] = value.strip()
            i += 2
        elif tok in ("-X", "--request"):
            method = nxt.upper()
            i += 2
        elif tok in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii"):
            body = nxt
            i += 2
        elif tok in ("-b", "--cookie"):
            headers["Cookie"] = nxt
            i += 2
        elif tok in ("-A", "--user-agent"):
            headers["User-Agent"] = nxt
            i += 2
        elif tok in ("-x", "--proxy", "--proxy-user", "--cacert", "--cert", "--key"):
            # Flags that take a value we don't use (e.g. Proxyman's --proxy).
            i += 2
        elif tok in ("--url",):
            url = nxt
            i += 2
        elif tok.startswith("-"):
            # Flags without values we can ignore (--compressed, -k, -L, -s, -i, -v).
            i += 1
        else:
            url = tok
            i += 1

    if not url:
        raise ValueError("No URL found in request.curl")
    headers = {k: v for k, v in headers.items() if k.lower() not in DROP_HEADERS}
    return {
        "method": method or ("POST" if body is not None else "GET"),
        "url": url,
        "headers": headers,
        "body": body,
    }


# ---------------------------------------------------------------- HTTP

class AuthExpired(Exception):
    pass


def send(req_spec: dict[str, Any], timeout: float = 20) -> Any:
    data = req_spec["body"].encode() if req_spec["body"] is not None else None
    req = urllib.request.Request(
        req_spec["url"], data=data, headers=req_spec["headers"], method=req_spec["method"]
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            enc = (resp.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AuthExpired(f"HTTP {e.code}") from e
        raise

    if enc == "gzip":
        raw = gzip.decompress(raw)
    elif enc == "deflate":
        raw = zlib.decompress(raw)
    elif enc == "br":
        raise RuntimeError("Response is brotli-compressed. Delete the Accept-Encoding header from request.curl.")
    return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------- auto re-login

def _jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None


def _save_tokens(path: Path, tokens: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(tokens, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)  # atomic, so a crash never leaves a half-written token file


def refresh_tokens(path: Path, user_agent: str | None = None) -> str:
    """Trade the refresh token for a new access token. Saves both; returns the access token."""
    tokens = json.loads(path.read_text())
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": tokens["refresh_token"],
    }).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "Accept": "*/*"}
    if user_agent:
        headers["User-Agent"] = user_agent
    req = urllib.request.Request(TOKEN_URL, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            new = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):  # invalid_grant: refresh token revoked or expired
            raise AuthExpired(f"refresh rejected (HTTP {e.code})") from e
        raise
    tokens["access_token"] = new["access_token"]
    if new.get("refresh_token"):  # Keycloak may rotate it; always keep the newest
        tokens["refresh_token"] = new["refresh_token"]
    _save_tokens(path, tokens)
    return tokens["access_token"]


def apply_token(spec: dict[str, Any], path: Path, force: bool = False) -> bool:
    """Put a valid access token from token.json into spec. False if there is no token.json."""
    if not path.exists():
        return False
    access = json.loads(path.read_text()).get("access_token", "")
    exp = _jwt_exp(access) if access else None
    if force or exp is None or exp - time.time() < REFRESH_MARGIN:
        ua = next((v for k, v in spec["headers"].items() if k.lower() == "user-agent"), None)
        access = refresh_tokens(path, ua)
    for k in [k for k in spec["headers"] if k.lower() == "authorization"]:
        del spec["headers"][k]
    spec["headers"]["Authorization"] = f"Bearer {access}"
    return True


# ---------------------------------------------------------------- JSON paths

def flatten(obj: Any, prefix: str = "") -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            out += flatten(v, f"{prefix}[{idx}]")
    else:
        out.append((prefix, obj))
    return out


def _split_path(path: str) -> list[str]:
    parts: list[str] = []
    for chunk in path.split("."):
        while "[" in chunk:
            head, _, rest = chunk.partition("[")
            if head:
                parts.append(head)
            idx, _, chunk = rest.partition("]")
            parts.append(f"[{idx}]")
        if chunk:
            parts.append(chunk)
    return parts


def resolve(obj: Any, path: str) -> list[Any]:
    """Resolve 'a.b[0].c' or 'a.items[*].status'. Returns all matching values."""
    nodes = [obj]
    for part in _split_path(path):
        nxt: list[Any] = []
        for node in nodes:
            if part == "[*]":
                if isinstance(node, list):
                    nxt.extend(node)
            elif part.startswith("["):
                i = int(part[1:-1])
                if isinstance(node, list) and -len(node) <= i < len(node):
                    nxt.append(node[i])
            elif isinstance(node, dict) and part in node:
                nxt.append(node[part])
        nodes = nxt
    return nodes


# ---------------------------------------------------------------- ports

def parse_ports(data: Any, labels: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Per-port view of a linked-locations response (list or its first dict)."""
    labels = labels or {}
    loc = data[0] if isinstance(data, list) and data else data
    chargers = loc.get("chargers") if isinstance(loc, dict) else None
    ports: list[dict[str, Any]] = []
    for i, c in enumerate(chargers or []):
        if not isinstance(c, dict):
            continue
        try:
            kw = float(c.get("maxPower") or 0) / 1000
        except (TypeError, ValueError):
            kw = 0.0
        name = str(c.get("portName") or "")
        serial = str(c.get("serialNumber") or "")
        pid = str(c.get("portId") or "") or (f"{serial}:{name}" if serial or name else "") or f"idx{i}"
        m = re.search(r"Port - (\d+)", name)
        if m:
            default = f"{kw:g} kW Port {m.group(1)}"
        else:
            default = f"{kw:g} kW #{serial[-3:]}"
        ports.append({"id": pid, "label": labels.get(pid, default),
                      "status": str(c.get("status") or ""), "kw": kw})
    return ports


OCCUPIED = {"CHARGING", "PREPARING", "FINISHING", "OCCUPIED"}


def is_occupied(status: str) -> bool:
    return status in OCCUPIED or status.startswith("SUSPENDED")


def port_events(prev: dict[str, str] | None,
                ports: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Per-port transitions since the last poll, in `ports` order."""
    events: list[tuple[str, dict[str, Any]]] = []
    for p in ports:
        now = p["status"]
        before = None if prev is None else prev.get(p["id"])
        if now == "AVAILABLE":
            if before != "AVAILABLE":
                events.append(("open", p))
        elif before == "AVAILABLE":
            events.append(("taken" if is_occupied(now) else "unavailable", p))
    return events


def event_text(kind: str, port: dict[str, Any], free: int, total: int) -> tuple[str, str]:
    label = port["label"]
    count = f"{free} of {total} free."
    if kind == "open":
        return f"\u26a1 {label} is open", f"{count} Go plug in."
    if kind == "taken":
        return f"{label} taken", count
    return f"{label} is unavailable (status: {port['status']})", count


def merge_prev(prev: dict[str, str] | None, ports: list[dict[str, Any]]) -> dict[str, str]:
    """Carry old statuses forward so a port missing from one response is not forgotten."""
    return {**(prev or {}), **{p["id"]: p["status"] for p in ports}}


def handle_ports_poll(cfg: dict[str, Any], prev: dict[str, str] | None, data: Any,
                      seen_statuses: set[str]) -> tuple[dict[str, str], int, int]:
    """One ports-mode poll: log, notify per event, return (new_prev, free, total)."""
    notify_when_taken = bool(cfg.get("notify_when_taken", False))
    teams_when_taken = bool(cfg.get("teams_when_taken", True))
    ports = parse_ports(data, cfg.get("port_labels"))
    if not ports:
        raise KeyError("no chargers in response")
    free = sum(1 for p in ports if p["status"] == "AVAILABLE")
    total = len(ports)
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    print(f"{stamp}  {free}/{total}  " + " ".join(f"{p['label']}={p['status']}" for p in ports))
    for p in ports:
        if p["status"] not in seen_statuses:
            seen_statuses.add(p["status"])
            print(f"new status seen: {p['status']}")
    for kind, port in port_events(prev, ports):
        title, body = event_text(kind, port, free, total)
        if kind == "open":
            notify(cfg, title.removeprefix("\u26a1 "), body, priority="urgent", teams=False)
            notify_teams(cfg, title, body, claimable=True)
        else:
            notify(cfg, title, body, priority="low", teams=teams_when_taken, phone=notify_when_taken)
    return merge_prev(prev, ports), free, total


# ---------------------------------------------------------------- notifications

CLAIM_BUTTON = "🏃 I'm going (claim it)"


def teams_card(title: str, message: str, claimable: bool = False,
               posted: dt.datetime | None = None) -> dict[str, Any]:
    """Body for the Teams Workflows webhook ("Blink Charging Webhook" flow).

    The flow branches on whether the body has "attachments":
      - wrapped {"type": "message", "attachments": [...]}  -> plain "Post card" (no button)
      - a bare AdaptiveCard (attachments null)              -> "Post adaptive card and wait
        for a response" (2h timeout), then "<name> claimed the charger spot..."
    So claimable cards are sent bare with an Action.Submit button; everything else wrapped.
    """
    body: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
        {"type": "TextBlock", "text": message, "wrap": True},
    ]
    if posted:
        body.append({"type": "TextBlock", "text": f"Posted {posted.strftime('%-I:%M %p')}",
                     "isSubtle": True, "size": "Small", "spacing": "Small"})
    content: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if claimable:
        content["actions"] = [{"type": "Action.Submit", "title": CLAIM_BUTTON, "data": {"action": "claim"}}]
        return content  # bare card: routes to the flow's wait-for-response branch
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": content,
        }],
    }


def notify_teams(cfg: dict[str, Any], title: str, message: str, claimable: bool = False) -> None:
    url = cfg.get("teams_webhook_url")
    if not url:
        return
    try:
        card = teams_card(title, message, claimable=claimable, posted=dt.datetime.now())
        req = urllib.request.Request(
            url,
            data=json.dumps(card).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # a Teams outage must never stop the phone alerts
        print(f"[teams] post failed: {e}", file=sys.stderr)


def notify(cfg: dict[str, Any], title: str, message: str, priority: str = "high",
           teams: bool = False, claimable: bool = False, phone: bool = True) -> None:
    """Phone push via ntfy; with teams=True also post to the Teams chat (charger news only)."""
    if teams:
        notify_teams(cfg, title, message, claimable=claimable)
    if not phone:
        return
    topic = cfg.get("ntfy_topic")
    if not topic:
        print(f"[notify] {title}: {message}")
        return
    server = cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{server}/{topic}",
        data=message.encode(),
        headers={"Title": title, "Priority": priority, "Tags": "electric_plug"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # never let a failed push kill the watcher
        print(f"[notify] push failed: {e}", file=sys.stderr)


# ---------------------------------------------------------------- history + weekly summary

DEFAULT_HISTORY = HERE / "history.csv"
SUMMARY_STATE = HERE / "summary_state.json"
GAP = dt.timedelta(minutes=10)  # polls further apart than this break a streak (night, outage)
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def append_history(path: Path, when: dt.datetime, available: int) -> None:
    """One line per poll: local ISO time, number of free connectors."""
    new = not path.exists()
    with path.open("a") as f:
        if new:
            f.write("time,available\n")
        f.write(f"{when.isoformat(timespec='seconds')},{available}\n")


def read_history(path: Path, since: dt.datetime) -> list[tuple[dt.datetime, int]]:
    rows: list[tuple[dt.datetime, int]] = []
    if not path.exists():
        return rows
    with path.open() as f:
        next(f, None)
        for line in f:
            try:
                t, n = line.strip().split(",")
                when = dt.datetime.fromisoformat(t)
            except ValueError:
                continue
            if when >= since:
                rows.append((when, int(n)))
    return rows


def _hour_label(h: int) -> str:
    return dt.time(h).strftime("%-I%p").lower()


def summarize(rows: list[tuple[dt.datetime, int]]) -> str | None:
    """Plain-text weekly report from poll rows, or None when there is too little data."""
    if len(rows) < 60:
        return None
    free_polls = sum(1 for _, n in rows if n > 0)

    # Share of polls with a free spot, per weekday+hour slot (needs 10+ polls to count).
    slots: dict[tuple[int, int], list[int]] = {}
    for when, n in rows:
        s = slots.setdefault((when.weekday(), when.hour), [0, 0])
        s[0] += 1
        s[1] += n > 0
    ranked = sorted(((f / t, k) for k, (t, f) in slots.items() if t >= 10 and f > 0), reverse=True)

    # Free-ups (busy -> free) and busy stretches, broken by gaps such as nights.
    free_ups = 0
    busy: list[dt.timedelta] = []
    start: dt.datetime | None = None
    prev: tuple[dt.datetime, int] | None = None
    for when, n in rows:
        if prev is None or when - prev[0] > GAP:
            start = None  # unknown what happened before/in the gap; don't count partial stretches
        elif prev[1] == 0 and n > 0:
            free_ups += 1
            if start:
                busy.append(when - start)
            start = None
        elif prev[1] > 0 and n == 0:
            start = when  # a spot just got taken: a full busy stretch begins
        prev = (when, n)

    lines = [f"A spot was free {round(100 * free_polls / len(rows))}% of watched hours "
             f"({free_ups} time{'s' if free_ups != 1 else ''} a spot opened up)."]
    if ranked:
        best = ", ".join(f"{DAYS[d]} {_hour_label(h)}–{_hour_label((h + 1) % 24)} "
                         f"({round(100 * share)}%)" for share, (d, h) in ranked[:3])
        lines.append(f"Best bets: {best}.")
    else:
        lines.append("No hour had a free spot often enough to call it a good bet.")
    if busy:
        avg = sum(busy, dt.timedelta()) / len(busy)
        h, m = divmod(round(avg.total_seconds() / 60), 60)
        lines.append(f"Once full, it stayed full about {f'{h}h ' if h else ''}{m}m on average.")
    return "\n\n".join(lines)


def maybe_send_summary(cfg: dict[str, Any], now: dt.datetime, history: Path, state: Path) -> bool:
    """Post the weekly summary to Teams once, on summary_weekday at/after summary_time."""
    if not cfg.get("teams_webhook_url"):
        return False
    if now.weekday() != int(cfg.get("summary_weekday", 0)):
        return False
    if now.time() < dt.time.fromisoformat(cfg.get("summary_time", "08:00")):
        return False
    today = now.date().isoformat()
    try:
        if json.loads(state.read_text()).get("last_sent") == today:
            return False
    except (OSError, ValueError):
        pass
    text = summarize(read_history(history, now - dt.timedelta(days=7)))
    if text:  # with too little data, skip quietly and try again next week
        notify_teams(cfg, f"{cfg.get('charger_name', 'Charger')}: last 7 days", text)
    state.write_text(json.dumps({"last_sent": today}) + "\n")
    return bool(text)


# ---------------------------------------------------------------- schedule

def in_active_window(cfg: dict[str, Any], now: dt.datetime) -> bool:
    days = cfg.get("active_days", [0, 1, 2, 3, 4])  # Mon=0
    start = dt.time.fromisoformat(cfg.get("active_start", "07:30"))
    end = dt.time.fromisoformat(cfg.get("active_end", "18:30"))
    return now.weekday() in days and start <= now.time() <= end


# ---------------------------------------------------------------- commands

def load(config_path: Path, curl_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = json.loads(config_path.read_text()) if config_path.exists() else {}
    spec = parse_curl(curl_path.read_text())
    return cfg, spec


def cmd_inspect(args: argparse.Namespace) -> int:
    _, spec = load(args.config, args.curl)
    apply_token(spec, args.token)
    print(f"{spec['method']} {spec['url']}\n")
    data = send(spec)
    hints = ("status", "state", "avail", "busy", "occup", "connector", "evse", "port")
    for path, value in flatten(data):
        mark = "  <--" if any(h in path.lower() for h in hints) else ""
        print(f"{path} = {value!r}{mark}")
    print("\nPick the path holding your charger's status, then set status_path in config.json.")
    print("Tip: run inspect once while the charger is busy and once while it is free, and compare.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg, spec = load(args.config, args.curl)
    ports_mode = cfg.get("mode") == "ports"
    path = cfg.get("status_path")
    if not path and not ports_mode:
        print("Set status_path in config.json first (use the inspect command).", file=sys.stderr)
        return 2
    available = {str(v).lower() for v in cfg.get("available_values", ["available"])}
    interval = float(cfg.get("poll_seconds", 60))
    name = cfg.get("charger_name", "Office charger")
    notify_when_taken = bool(cfg.get("notify_when_taken", False))  # phone push when taken
    teams_when_taken = bool(cfg.get("teams_when_taken", True))     # Teams post when taken

    last_free: bool | None = None
    prev: dict[str, str] | None = None
    seen_statuses: set[str] = set()
    auth_alerted = False
    forced_refresh = False
    errors = 0
    print(f"Watching {name} every ~{interval:.0f}s. Ctrl+C to stop.")

    while True:
        now = dt.datetime.now()
        try:
            maybe_send_summary(cfg, now, DEFAULT_HISTORY, SUMMARY_STATE)
        except Exception as e:  # a broken summary must never stop the watcher
            print(f"summary failed: {e}", file=sys.stderr)
        if not args.ignore_schedule and not in_active_window(cfg, now):
            prev = None
            last_free = None  # reset so the first check tomorrow alerts if it is free
            time.sleep(300)
            continue

        try:
            apply_token(spec, args.token)  # no-op without token.json; refreshes when near expiry
            data = send(spec)
            forced_refresh = False
            if ports_mode:
                prev, free_n, _total = handle_ports_poll(cfg, prev, data, seen_statuses)
                errors = 0
                auth_alerted = False
                try:
                    append_history(DEFAULT_HISTORY, now, free_n)
                except OSError as e:
                    print(f"history write failed: {e}", file=sys.stderr)
                time.sleep(interval * random.uniform(1.0, 1.1))
                continue
            values = [str(v).lower() for v in resolve(data, path)]
            if not values:
                raise KeyError(f"status_path '{path}' matched nothing in the response")
            free = any(v in available for v in values)
            errors = 0
            auth_alerted = False

            stamp = now.strftime("%H:%M:%S")
            print(f"{stamp}  {values}  {'FREE' if free else 'busy'}")
            n = sum(int(v) for v in values if v.isdigit())
            try:
                append_history(DEFAULT_HISTORY, now, n if n else int(free))
            except OSError as e:
                print(f"history write failed: {e}", file=sys.stderr)

            if free and last_free is not True:
                detail = f"{n} connector{'s' if n != 1 else ''} free. " if n else ""
                notify(cfg, f"{name} is FREE", f"{detail}Go plug in now.", priority="urgent",
                       teams=True, claimable=True)
            elif not free and last_free is True and (notify_when_taken or teams_when_taken):
                notify(cfg, f"{name}: spot taken", "All connectors are in use again.", priority="low",
                       teams=teams_when_taken, phone=notify_when_taken)
            last_free = free

        except AuthExpired as e:
            # A 401 with a token that looked valid: force one refresh before giving up.
            if args.token.exists() and not forced_refresh:
                forced_refresh = True
                try:
                    apply_token(spec, args.token, force=True)
                    print(f"auth expired ({e}); refreshed token", file=sys.stderr)
                    continue
                except Exception as err:
                    e = err
            if not auth_alerted:
                notify(cfg, "Blink watcher: login expired",
                       f"{e}. Auto re-login failed. Log in to the Blink app with Proxyman "
                       "running and save the new token response to token.json.")
                auth_alerted = True
            print(f"auth expired ({e}); waiting for a fresh request.curl", file=sys.stderr)
            time.sleep(120)
            try:  # pick up a recaptured request without a restart
                spec = parse_curl(args.curl.read_text())
            except Exception:
                pass
            continue
        except Exception as e:
            errors += 1
            print(f"error #{errors}: {e}", file=sys.stderr)
            if errors == 5:
                notify(cfg, "Blink watcher failing", f"5 errors in a row. Last: {e}")

        backoff = min(interval * (2 ** min(errors, 4)), 900) if errors else interval
        time.sleep(backoff * random.uniform(1.0, 1.1))


def cmd_test_notify(args: argparse.Namespace) -> int:
    cfg = json.loads(args.config.read_text()) if args.config.exists() else {}
    notify(cfg, "Blink watcher test", "If you see this on your phone, alerts work.")
    if cfg.get("teams_webhook_url"):
        notify_teams(cfg, "Blink watcher test",
                     "If you see this in Teams, the workflow works. Click the button to test claiming.",
                     claimable=True)
        print("sent test to ntfy and Teams")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p.add_argument("--curl", type=Path, default=DEFAULT_CURL)
    p.add_argument("--token", type=Path, default=DEFAULT_TOKEN,
                   help="token.json with the app's refresh token (enables auto re-login)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inspect", help="replay the request once and list every JSON field")
    r = sub.add_parser("run", help="poll and alert")
    r.add_argument("--ignore-schedule", action="store_true", help="poll outside active hours too")
    sub.add_parser("test-notify", help="send a test push")
    args = p.parse_args()
    return {"inspect": cmd_inspect, "run": cmd_run, "test-notify": cmd_test_notify}[args.cmd](args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
