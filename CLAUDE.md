# blink-watch

Goal: alert Om's phone the moment his office's private-access Blink EV charger frees up, so he stops refreshing the Blink app and racing coworkers.

## Files
- `blink_watch.py`: stdlib-only watcher. Commands: `inspect`, `run`, `test-notify`.
- `request.curl`: a request Om captured from the Blink iOS app with Proxyman ("Copy as cURL"). Holds his auth token. Never print the token in full, never commit it.
- `config.json`: `status_path`, `available_values`, `ntfy_topic` (om-blink-7f3k29xq), active hours.
- `README.md`: setup guide.

## Background
- Blink has no public driver API; this replays the app's own request.
- The charger is private-access, so it only shows up in the app when Om is logged in. No waitlist on it.
- Alerts go to the ntfy app via https://ntfy.sh/<topic>.

## Open items
Status (2026-12-08): items 1, 2 and 4 done. Endpoint is linked-locations; `status_path` = `[0].levels[0].availableConnectors` (0 confirmed while all 4 busy; free reading not yet seen). App Check header not required, so it was removed. Bearer token lasts 7 days; item 3 done 2026-12-08: `token.json` (gitignored, 600) holds the app's Keycloak offline refresh token (`refresh_expires_in: 0`, rotates on every refresh), and the script refreshes the access token when it has under an hour left or on a 401. The Authorization header in request.curl is overridden whenever token.json exists. Since 2026-12-08 the watcher runs on a Google Cloud VM, NOT the Mac (Mac launchd agent removed). VM: `blinkwatch`, project `blinkwatch-517120`, us-east1-c, e2-micro free tier, Debian 13, IP 136.108.100.181, SSH `omprajapati@136.108.100.181`. Installed at /opt/blinkwatch as systemd service `blinkwatch` (user `blinkwatch`, TZ=America/New_York); logs: `sudo journalctl -u blinkwatch -f`. Deploy updates with `deploy/deploy.sh omprajapati@136.108.100.181` (keeps the server's token.json). The server's token.json is the live one; the Mac copy is stale once the server refreshes, so never run `blink_watch.py run` locally at the same time. Teams: `teams_webhook_url` in config.json (treat as secret) points at the Power Automate flow "Blink Charging Webhook" (posts as Flow bot to the "Office Power Rangers" group chat). The flow branches on "Attachments is null": a bare AdaptiveCard goes to "Post adaptive card and wait for a response" (PT2H timeout; card is replaced with "Spot claimed...") then "<responder name> claimed the charger spot and is heading over."; a wrapped {"type":"message","attachments":[...]} card is posted plainly. So FREE alerts are sent bare with an "I'm going (claim it)" button; "spot taken" (Teams only, `teams_when_taken`) and the weekly summary are sent wrapped. Login/error alerts stay ntfy-only. History: every poll is appended to /opt/blinkwatch/history.csv; the weekly "last 7 days" summary posts Mondays at/after 08:00 (`summary_weekday`, `summary_time`; state in summary_state.json). Per-port alerts (2026-12-08): request.curl must now be the Blink app's `/v1/locations/<location id>?isPrivateStationReq=true` request (location id d0e864cf-fb2a-3dbf-1307-c00000001012; not linked-locations), whose response lists each charger (each charger has portId, portName, maxPower, status), and config.json has `"mode": "ports"` (status_path is not needed in that mode; the old status_path count mode remains the fallback when mode is not "ports"). Default labels look like `10.4 kW Port 2` (or `7.2 kW #063` from the serial); override per portId with `port_labels` in config.json. Events per port: open (any status to AVAILABLE; phone urgent + claimable Teams card), taken (AVAILABLE to occupied; low priority, Teams if `teams_when_taken`, phone if `notify_when_taken`), unavailable (AVAILABLE to a non-occupied status such as FAULTED; same routing as taken). Previous statuses merge forward, so a port missing from one response does not re-alert, and reset outside active hours so the morning poll re-announces open ports. Tests: `python3 -m unittest test_blink_watch`. Billing: $5/month alert-only budget on OmBilling (spend caps don't cover Compute Engine).

1. Run `python3 blink_watch.py inspect` and confirm `request.curl` returns JSON with charger status. If it does not (wrong request, 401, HTML), say so; Om recaptures.
2. Pick `status_path` and `available_values`. Best: compare inspect output while busy vs free.
3. Find out how long the token lasts. If it expires fast, find the app's login/refresh request and add auto re-login to the script.
4. Run it in the background during work hours (launchd agent or `caffeinate -i`).

## Rules
- Poll no faster than every 60 s.
- Keep the script stdlib-only.
- Add a `.gitignore` covering `request.curl` and `config.json` before any `git init`.
