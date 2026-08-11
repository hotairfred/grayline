# RX-Diversity Liveview — multi-instance decode merge in the station explode-down

**Status:** spec (write 2026-08-06). **Author:** Grayline + Fred (WF8Z).
**Goal:** In the per-station explode-down, merge decodes from *every* WSJT-X/JTDX
instance into one per-call thread, attribute each message to the receiver(s) that
heard it, and **flag (amber) any sequence-advancing message from the target that my
operating instance missed but another receiver caught** — so I know to manually
advance my WSJT-X instance to the next message.

## Why (the unlock)
The Airspy was "a pain" because it meant babysitting a second decoder window. If that
second decoder just **feeds Grayline as another UDP source**, the Airspy stops being a
*radio to watch* and becomes a *feed*. I watch one screen — the target's explode-down —
and Grayline tells me, cycle by cycle, which of my receivers has the freshest packet.
This dissolves the multi-instance complexity tax (cf. N1AV's FFMA-under-1500-days talk:
9 receivers / 8 instances, but he had to eyeball them all).

**Principle: window, not flight-computer.** Grayline SHOWS and FLAGS. It never
auto-advances WSJT-X. I stay the pilot. (Ref: rx_diversity_aggregator memory —
"Grayline = window not flight-computer".)

## What already exists (do NOT rebuild)
- `grayline_server.py:2279 _wsjtx_handle_datagram` — ingests Heartbeat/Status/Decode
  from **any** instance, keyed per `client_id`.
- `:786 _recent_decodes` — rolling raw-decode log; **each entry already stores
  `client_id`** (`:809`). Receiver attribution is already in the data.
- `:667 _wsjtx_spotter_label(client_id)` — maps `"WSJT-X - SliceA"` → `"SliceA"`.
- `:880 _station_thread(call, limit)` — **already merges across all `client_id`s**
  (snapshots `_recent_decodes`, filters by call). It just discards `client_id` when it
  builds the row (`:911-914`).
- `:790 _tx_latch: {client_id -> ts}` — records which instance transmitted last
  (latched ~13s). This IS the "operating instance" signal.
- `:846 _infer_qso_state` — parses FT8 message grammar (CQ / directed / report / R+report
  / RR73/RRR/73). Reuse for the "sequence-relevant" test.
- `:594 _wsjtx_state: {client_id -> state}` — live roster of instances (for the
  "SliceA MISSED" set) and their heartbeat/TTL.
- `/api/station?call=` (`:8613`) → `_station_thread`; frontend `:6749`.

**Net: this is a ~40-line backend change + a little explode-down CSS. No new subsystem.**

## Design decisions (chosen defaults — override in review if desired)
1. **Operating-instance identity:** most-recent `_tx_latch` entry (max ts) →
   fallback to a UI-pinned `client_id` (new `_operating_instance_pin`) →
   fallback to none (then show badges, no amber).
2. **Amber scope — sequence-relevant only:** flag a merged row amber ONLY when the
   message transmitter == the exploded target call, the operating instance is NOT in
   that row's heard-set, AND the message is relevant to MY QSO — i.e. callee == my call,
   OR token ∈ {RR73, RRR, 73}, OR it's a CQ from the target. (Prevents amber noise when
   the target is working a third party.)

## Data model — new thread-row shape
`_station_thread` row becomes:
```json
{
  "hms": "01:23:15",
  "msg": "WF8Z N5UC RR73",
  "txr": "N5UC",
  "mine": false,
  "dt": 0.1, "df": 1240,
  "heard": [ {"rx": "ASpyA", "snr": -21}, {"rx": "SliceB", "snr": -19} ],
  "missed": ["SliceA"],
  "op_heard": false,          // did the operating instance decode this?
  "flag_advance": true        // amber: op missed a sequence-relevant target message
}
```
- `heard` — receivers that decoded this (message,timeslot), best SNR each.
- `missed` — live roster (from `_wsjtx_state`, within TTL) minus `heard`.
- `op_heard` / `flag_advance` — drive the amber highlight.

## Backend changes (grayline_server.py)
### 1. Merge across receivers (`_station_thread`)
- After `involved` is built and sorted, group by key
  `(timeslot_bucket, normalized_msg)` where `normalized_msg = " ".join(msg.upper().split())`
  and `timeslot_bucket = time_ms // period_ms` (period_ms: FT8=15000, FT4=7500,
  Q65≈per-mode, default 15000; tolerate small decoder skew — if needed, bucket by
  `round(time_ms/1000)`).
- Per group: collect `heard` = [{rx: label(client_id), snr}] (dedup by rx, keep best snr).
- `missed` = active roster (client_ids in `_wsjtx_state` with heartbeat within
  `WSJTX_STATE_TTL_SEC`) mapped through `_wsjtx_spotter_label`, minus `heard` labels.
- Keep chronological order by (timeslot, first ts).

### 2. Operating-instance resolution (new helper)
```
_operating_instance_pin: str | None   # set via new /api/op_instance POST (optional UI)
def _operating_client_id() -> str | None:
    # 1) most-recent _tx_latch entry still within a grace window (e.g. 120s)
    # 2) else _operating_instance_pin
    # 3) else None
```
- `op_heard` = label(_operating_client_id()) in row.heard labels (None → op_heard=None).

### 3. Amber flag (per row)
```
flag_advance = (
    op is not None
    and not op_heard
    and row.txr == target_call
    and _is_sequence_relevant(row.msg, target_call, MY_CALL)   # callee==me / RR73/RRR/73 / target CQ
)
```
- `_is_sequence_relevant` = thin reuse of `_infer_qso_state` grammar.
- Optional nicety: when `flag_advance`, include `hint` from `_infer_qso_state`
  (e.g. "N5UC sent RR73 — advance / log").

### 4. Preserve existing behavior
- MY-TX rows (`mine:true`, red) unchanged — they already interleave via `_maybe_record_my_tx`.
- If only one instance is running, `heard` has one entry, `missed`/amber never fire →
  **explode-down looks exactly as it does today** (feature is invisible until a 2nd
  instance appears).

## Frontend changes (explode-down render, ~`:6749` + CSS)
- Per row: render receiver badges — heard = solid (with SNR), missed = dim/struck.
- `flag_advance` rows: amber row background + a small "↻ advance" marker (+ `hint` tooltip).
- Header (optional): show active-receiver roster + which one is "operating" (pin control).
- No auto-actions. Purely visual.

## My-side plumbing (no Grayline code)
- **Phase 0 (test, no hardware):** launch JTDX pointed at the **same DAX channel** as a
  running WSJT-X, distinct rig-name → `client_id "JTDX - <name>"`, UDP server →
  `GRAYLINE:2237` (unicast). Two decoders on identical audio diverge on marginal cycles →
  exercises merge + attribution + amber end-to-end from the chair.
- **Phase 1 (real diversity):** move JTDX to the Airspy (separate antenna/pol/height =
  actual spatial diversity; same-antenna = decoder diversity only — still useful for the
  one-packet-in-a-pileup case per N1AV).
- Grayline already mirrors datagrams (`WSJTX_FORWARD_TARGETS`) so JTAlert/GridTracker
  keep their streams.

## Test plan
1. Phase 0 dual-decoder on shared DAX; confirm both `client_id`s in `_wsjtx_state`.
2. Watch a live FT8 run in an explode-down: verify merged rows show both receivers,
   correct SNRs, `missed` when one decoder drops a cycle.
3. Force a miss (mute/detune one decoder's passband): verify amber `flag_advance` fires
   only on target-directed / RR73 rows, not on third-party traffic.
4. Verify single-instance operation is visually unchanged.
5. Verify MY-TX (red) rows still interleave correctly.

## Guardrails
- Behind the existing explode-down (opt-in per row) — no change to the main roster.
- No auto-advance, no auto-log, no TX. Show + flag only.
- Roster/labels derive from live `_wsjtx_state`; no config table required (labels come
  free from rig-names via `_wsjtx_spotter_label`).

## Touchpoints
- `_station_thread` (merge + flags) — bulk of the work.
- new `_operating_client_id()` + optional `_operating_instance_pin` + `/api/op_instance`.
- explode-down template + CSS (badges, amber).
- Est. ~40-60 backend LOC + ~30 frontend LOC.
