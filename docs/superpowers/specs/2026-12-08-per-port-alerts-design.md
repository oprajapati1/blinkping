# Per-port charger alerts: design (approved 2026-12-08)

## Why
Three EV drivers share the "Office Power Rangers" Teams chat; on weekdays all 4 ports at
Middlesex Green are usually full. Openings are rare and contested. Today the watcher only
alerts on 0 -> 1+ free, so later openings (1 -> 2) go unannounced, and one claim hides the
remaining open spots. The group sees an alert, discusses who needs it, and that person claims.

## Goals
- One alert per port that opens, naming the port and its speed, with its own claim button.
- A post when a port is taken (or goes out of service), with the remaining free count.
- Keep the claim button, 2 h timeout, phone alerts, weekly summary and error alerts as they are.

## Non-goals / anti-goals
- No waitlist or rotation (the group decides in chat).
- Ignore `isRestricted` (anyone can use every port).
- Claim message does not name the port (would need another Teams flow edit).
- No change to the Teams flow.

## Approaches considered
1. **Per-port alerts (chosen).** Track each port's status; alert on each port turning AVAILABLE.
   Claims map to a specific port.
2. Count-change alerts (0->1, 1->2) without port identity. Rejected: a claim can't map to a spot.
3. One live status card that updates. Rejected: the webhook flow can't edit earlier cards.

## Design
- Poll `GET https://apigw.blinknetwork.com/v1/locations/<locationId>?isPrivateStationReq=true`
  (same token; verified it works without the App Check header). Response: list; `[0].chargers[*]`
  with `portId`, `serialNumber`, `portName`, `maxPower` (W), `status`.
- A port is free only when `status == "AVAILABLE"` (Blink reports that only once the car is unplugged).
- Labels: `7.2 kW #063` / `7.2 kW #064` (last 3 of serial, since both are named "PORT-1"),
  `10.4 kW Port 1` / `10.4 kW Port 2` (Series 7 ports). Overridable via config `port_labels`
  {portId: name}.
- Events per poll, comparing each port's status to the previous poll:
  - -> AVAILABLE: claimable Teams card "⚡ <label> is open" / "<n> of 4 free. Go plug in." plus
    urgent phone push "<label> is open" / same body.
  - AVAILABLE -> CHARGING (or any status Blink uses for an occupied port): Teams-only plain card
    "<label> taken" / "<n> of 4 free."
  - AVAILABLE -> an out-of-service status (e.g. FAULTED/UNAVAILABLE/OFFLINE): Teams-only
    "<label> is unavailable (status: X)" / "<n> of 4 free."
- First poll of each active window (and after restart): ports already AVAILABLE get an "open" card.
- History: keep logging the free count per poll (weekly summary unchanged); log each status value
  the first time it is seen.

## Known limits (accepted)
- A card's button stays live for 2 h even if someone outside the chat takes the port; the "taken"
  post follows it.
- A claimed port nobody plugs into gets no new card (alerts fire on changes only).
- Unplug/replug inside one minute is invisible.

## Left to the builder
- Which statuses count as "occupied" vs "out of service": treat CHARGING, PREPARING, FINISHING,
  SUSPENDED*, OCCUPIED as occupied; everything else unknown that is not AVAILABLE as out of service.
