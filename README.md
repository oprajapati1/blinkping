# Blink charger watcher

Polls your private Blink charger once a minute during work hours and sends a push to your phone the moment it frees up.

Blink has no public API for drivers, so this replays the same request the Blink app sends. You capture that request once.

## 1. Phone alerts (2 min)

1. Install the **ntfy** app (iOS or Android).
2. Subscribe to a topic with a random name, e.g. `om-blink-7f3k29xq`. Anyone who knows the name receives the alerts, so make it unguessable.
3. Copy `config.example.json` to `config.json` and set `ntfy_topic` to that name.
4. `python3 blink_watch.py test-notify`: a push should arrive.

## 2. Capture the Blink request (10 min, once)

Easiest route: **Proxyman for iOS** (runs on the phone, no Mac needed).

1. Install Proxyman from the App Store. Follow its prompts to install and trust its certificate and enable its VPN.
2. In Proxyman, enable SSL proxying for Blink domains (look for hosts containing `blink`).
3. Open the Blink app, open your office charger's page, pull to refresh.
4. Back in Proxyman, find the request whose response contains the charger status (words like `status`, `AVAILABLE`, `IN_USE`, `evse`, `connector`).
5. Share or copy it **as cURL**. Save the text as `request.curl` next to the script.

Alternative on a Mac: Proxyman for macOS or `mitmproxy`, with the iPhone's Wi-Fi proxy pointed at the Mac.

If the Blink app stops loading data while the proxy is on, it pins its certificates and this capture route fails. Tell Claude and we try the Android emulator route.

`request.curl` contains your login token. Keep it private, don't commit it.

## 3. Find the status field

```
python3 blink_watch.py inspect
```

This prints every field in the response, with likely status fields marked `<--`. Run it once while the charger is busy and once while it is free. The field whose value changes is the one you want.

Put its path in `config.json`:

- one charger: `"status_path": "data.evses[1].status"`
- any port on the station: `"status_path": "data.evses[*].status"`

Set `available_values` to the exact free value you saw (e.g. `["AVAILABLE"]`, case does not matter).

## 4. Run it

```
caffeinate -i python3 blink_watch.py run
```

`caffeinate` keeps a Mac awake. Active hours default to Mon to Fri, 07:30 to 18:30 (`active_days`, `active_start`, `active_end`). Add `--ignore-schedule` to test outside them.

What you get:
- **"Office charger is FREE"**: urgent push, sent once per busy-to-free change.
- **"login expired"**: Blink rejected the token. Recapture `request.curl`; the running script picks it up within 2 minutes, no restart needed.
- **"failing"**: 5 errors in a row (network down, Blink changed its API).

Set `notify_when_taken: true` to also get a quiet push when someone plugs in.

## Notes

- 60 s polling keeps the load on Blink close to one person refreshing the app. Don't go much lower.
- This uses an undocumented API. It breaks when Blink changes the app, and Blink's terms likely don't permit automated access. Use at your own risk.
