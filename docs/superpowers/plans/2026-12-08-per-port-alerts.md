# Per-port charger alerts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Alert (Teams claim card + phone) once per port that opens, and post per-port "taken"/"unavailable" updates with the free count.

**Architecture:** Two pure functions in `blink_watch.py` (`parse_ports`, `port_events`) plus one text builder (`event_text`), unit-tested; `cmd_run` swaps its single free/busy flag for a per-port status dict. `request.curl` points at the per-port endpoint.

**Tech Stack:** Python 3.9+ stdlib only; `unittest`; systemd service on the GCP VM.

**Spec:** `docs/superpowers/specs/2026-12-08-per-port-alerts-design.md`

## Global Constraints
- Stdlib only. Poll no faster than every 60 s.
- Endpoint: `https://apigw.blinknetwork.com/v1/locations/d0e864cf-fb2a-3dbf-1307-c00000001012?isPrivateStationReq=true`; no `x-firebase-appcheck` header.
- Free means `status == "AVAILABLE"` exactly. Ignore `isRestricted`.
- Exact copy: open card title `⚡ {label} is open`, body `{n} of {total} free. Go plug in.`; phone title `{label} is open`, same body; taken title `{label} taken`, body `{n} of {total} free.`; unavailable title `{label} is unavailable (status: {STATUS})`, body `{n} of {total} free.`
- Occupied statuses: CHARGING, PREPARING, FINISHING, OCCUPIED, any starting with SUSPENDED. Any other non-AVAILABLE status = unavailable.
- Default labels: 7.2 kW ports `7.2 kW #<last 3 of serial>`; ports whose portName contains "Port - N" → `{kW} kW Port N`. Config `port_labels` {portId: name} overrides.
- Teams flow is not changed. Open cards are claimable (bare card); taken/unavailable are plain (wrapped).
- No git repo here: "commit" steps are skipped; deploy with `deploy/deploy.sh omprajapati@136.108.100.181`.

## Review Focus
- A port missing from one response (Blink hiccup) then back: must not post "taken"/"open" spam. → test in Task 2.
- First poll (prev is None) with ports already open: one open event per open port, no taken events. → Task 2.
- Two ports opening in the same poll: two open events, each with the same post-poll free count. → Task 2.
- Response shape as dict instead of list: parse_ports handles both. → Task 1.
- A status never seen before (e.g. "FAULTED"): classified unavailable and printed once to the log. → Tasks 2 and 3.

---

### Task 1: Parse ports and label them

**Files:**
- Modify: `blink_watch.py` (new section "ports", after JSON paths)
- Test: `test_blink_watch.py`

**Interfaces:**
- Produces: `parse_ports(data: Any, labels: dict[str, str] | None = None) -> list[dict]` where each dict is `{"id": str, "label": str, "status": str, "kw": float}`, in response order.

- [ ] **Step 1: Write failing tests** `PortParseTests`, using the four chargers from the spec's sample response as a fixture `SAMPLE`:
  - `test_labels`: labels == `["7.2 kW #063", "7.2 kW #064", "10.4 kW Port 1", "10.4 kW Port 2"]`; statuses == `["CHARGING","CHARGING","CHARGING","AVAILABLE"]`.
  - `test_label_override`: `parse_ports(SAMPLE, {"f198cff2-5916-4b5d-1307-1ea239ed53ab": "Back wall"})[3]["label"] == "Back wall"`.
  - `test_dict_response`: `parse_ports(SAMPLE[0])` equals `parse_ports(SAMPLE)`.
- [ ] **Step 2:** Run `python3 -m unittest test_blink_watch.PortParseTests -v` → FAIL (no `parse_ports`).
- [ ] **Step 3:** Implement `parse_ports`; kW = `maxPower/1000`, formatted with `:g`.
- [ ] **Step 4:** Run the same command → PASS.

### Task 2: Diff ports into events and texts

**Files:** Modify `blink_watch.py`; Test `test_blink_watch.py`

**Interfaces:**
- Consumes: `parse_ports` output.
- Produces:
  - `port_events(prev: dict[str, str] | None, ports: list[dict]) -> list[tuple[str, dict]]` — kinds `"open"`, `"taken"`, `"unavailable"`; ports absent from `ports` are ignored (no event), and a port missing from `prev` counts as "not available before".
  - `event_text(kind: str, port: dict, free: int, total: int) -> tuple[str, str]` returning the exact copy from Global Constraints (`open` returns the Teams title; the phone title is built in Task 3 by stripping `"⚡ "`).
  - `OCCUPIED` set and `is_occupied(status: str) -> bool`.

- [ ] **Step 1: Write failing tests** `PortEventTests`:
  - first poll: `port_events(None, ports)` with port 4 AVAILABLE → `[("open", port4)]`.
  - CHARGING→AVAILABLE → open; AVAILABLE→CHARGING → taken; AVAILABLE→"SUSPENDED_EV" → taken; AVAILABLE→"FAULTED" → unavailable; CHARGING→FAULTED → no event.
  - two ports turn AVAILABLE in one poll → two open events.
  - port present in prev but missing in ports → no event.
  - `event_text("open", p, 2, 4) == ("⚡ 10.4 kW Port 2 is open", "2 of 4 free. Go plug in.")`; taken → `("10.4 kW Port 2 taken", "1 of 4 free.")`; unavailable with status FAULTED → `("10.4 kW Port 2 is unavailable (status: FAULTED)", "0 of 4 free.")`.
- [ ] **Step 2:** Run `python3 -m unittest test_blink_watch.PortEventTests -v` → FAIL.
- [ ] **Step 3:** Implement the three functions.
- [ ] **Step 4:** Run → PASS; run the full suite `python3 -m unittest test_blink_watch` → all PASS.

### Task 3: Wire into the watcher and deploy

**Files:** Modify `blink_watch.py` (`cmd_run`, `cmd_inspect` unchanged), `request.curl` (URL line only), `config.json` (add `"mode": "ports"`), `CLAUDE.md` (status section).

**Interfaces:**
- Consumes: `parse_ports`, `port_events`, `event_text`, existing `notify(..., teams=, claimable=, phone=)`, `append_history`.

- [ ] **Step 1:** In `cmd_run`, when `cfg.get("mode") == "ports"`: replace the `values/free/last_free` logic with `prev: dict[str,str] | None`; per poll `ports = parse_ports(data, cfg.get("port_labels"))`, `free = count AVAILABLE`, `total = len(ports)`; log line `HH:MM:SS  free/total  label=STATUS ...`; `append_history(..., free)`; print `new status seen: X` the first time each status value appears; for each event: open → `notify(cfg, phone_title, body, priority="urgent", teams=False)` then `notify_teams(cfg, teams_title, body, claimable=True)`; taken/unavailable → `notify(cfg, title, body, priority="low", teams=teams_when_taken, phone=notify_when_taken)`. Then `prev = {p["id"]: p["status"] for p in ports}`. Outside the active window set `prev = None` (so the morning poll re-announces open ports). Old `status_path` mode stays as the fallback.
- [ ] **Step 2:** Point `request.curl` at the per-port URL; set `"mode": "ports"` in `config.json`.
- [ ] **Step 3: Local dry run** (no posting): run one poll through `parse_ports`/`port_events(None, ...)` against the live endpoint with `notify` patched to print → prints current free/total and one open event per AVAILABLE port.
- [ ] **Step 4:** Full suite → all PASS.
- [ ] **Step 5: Deploy** `deploy/deploy.sh omprajapati@136.108.100.181`, then `sudo systemctl restart blinkwatch`; `journalctl -u blinkwatch -n 5` shows a `free/total` line and no traceback.
- [ ] **Step 6:** Update CLAUDE.md (endpoint, mode, labels, events).
