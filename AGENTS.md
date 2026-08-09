# AGENTS.md — working in the Grayline repo

Instructions for any agent (or human) making changes here. Grayline is built
mostly with AI assistance, so this file is the operating manual that keeps that
safe and coherent.

**Read first:** [CONSTITUTION.md](CONSTITUTION.md) (the binding rules) and
[docs/theory-of-operation.md](docs/theory-of-operation.md) (the reasoning behind
the invariants). Everything below assumes you know those.

---

## Prime directives (the ones that bite)

1. **Never write to the operator's logs.** Grayline reads QRZ / LoTW / local
   ADIF; it does not write back. (Constitution Art. 1)
2. **Don't break spot precedence.** *Local wins while live, then hands off;
   liveness ≠ data.* Re-read Constitution Art. 8 before touching any dedup,
   precedence, or cache-refresh code. This is the #1 place a "cleanup" turns into
   a zombie-spot bug.
3. **`flexradio.py` can key the transmitter.** Treat any TX/tuning path as
   dangerous. Test into a dummy load at low power; never assume the operator's
   interlocks. (Constitution Art. 5)
4. **Worked ≠ confirmed; LoTW mirror is the confirmation truth.** Don't collapse
   confirmation sources or trust QRZ flags over LoTW. (Constitution Art. 10)
5. **Verify against the source; validate before you destroy.** No reciting, no
   `--reset` without a temp-copy diff first. (Constitution Art. 14–15)

---

## What it is, mechanically

- **Single-file server:** `grayline_server.py` — Python stdlib `http.server`
  (`BaseHTTPRequestHandler` + `HTTPServer`), serves a self-contained dark-mode
  page on **HTTP :8080**. The HTML/CSS/JS is embedded as string constants in the
  server (e.g. `_FFMA_MAP_PAGE`), so a UI change is a Python edit.
- **Stdlib-only** except **`paho-mqtt`** (peer copies / PSKReporter MQTT). See
  `requirements.txt`.
- **No build step, no test suite.** The oracle is real data + the
  theory-of-operation invariants. Exercise them by running against live sources.

### Key modules

| File | Role |
|---|---|
| `grayline_server.py` | HTTP server, web UI, roster + award rendering, spot cache, route table |
| `worked_state.py` | Worked/needed model; source merge; WPX prefix; award scope logic |
| `dxcluster.py` | DX-cluster telnet client (spot ingest) |
| `telnet_server.py` | Re-broadcast of the local-filtered feed (:7374) |
| `lotw_fetch.py` / `lotw_activity.py` | LoTW confirmations + user-activity roster |
| `qrz.py` / `qrz_logbook_fetch.py` | QRZ XML (call→grid) + QRZ Logbook pull |
| `wsjtx_udp.py` | WSJT-X UDP (:2237) — live decodes, QSO-logged, Reply/tune |
| `peer_copies.py` / `psk_heard.py` | Peer/PSKReporter copies |
| `flexradio.py` | **FlexRadio control (:4992) — keys TX / tunes. Handle with care.** |
| `gridzilla_ffma_fetch.py` | FFMA rarity feed (daily cron) |
| `ctydat.py` | `cty.dat` DXCC/zone resolution (enrichment only — see Art. 11) |
| `logbook_uploads.py` / `qso_uploads.log` | Logbook upload handling |
| `data/` | Award universes, mode tables, rarity, grids (mostly static/regenerated) |

### Ports (all overridable in `config.json`)

`8080` HTTP · `23` GoCluster · `4992` Flex · `4533` rotctld · `7374` telnet
re-broadcast · `2237` WSJT-X · `12060` N1MM.

---

## Running it

```sh
./install.sh          # one-time: builds venv, installs paho-mqtt
./run.sh              # runs ./venv/bin/python grayline_server.py (passes args through)
```

In production it runs under **systemd as `grayline.service`** on the always-on
box (LXC/Pi/NAS), **not** the operating PC (keeps the spot/UDP firehose off the
machine running the radio — theory-of-operation §1). After editing the server:

```sh
python3 -m py_compile grayline_server.py     # fast syntax gate (no test suite)
sudo systemctl restart grayline
systemctl is-active grayline
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/   # smoke check
```

---

## Data-source truth model (get this right or awards lie)

| Source | File | Means | Authority |
|---|---|---|---|
| LoTW | `lotw_qsl.adi` | **Confirmations** | Confirmation truth |
| QRZ Logbook | `qrz_logbook.json` | **Worked** (long-tail archive) | Worked, lags |
| Local ADIF | `qso_logged.adi` | **Worked, real-time** (WSJT-X/N1MM QSO-logged) | Immediate worked |
| QRZ XML | `qrz_cache.json` | Call → grid | Enrichment (spotter/DX grid) |
| `cty.dat` | `cty.dat` | DXCC/zone derivation | Enrichment only (Art. 11) |

Records de-dup across sources; confirmation evidence is **OR'd** so the surviving
record keeps the strongest proof. "Not found in QRZ" ≠ "never worked" — check
LoTW and local ADIF before concluding a QSO doesn't exist.

---

## Secrets & config

- `secrets.json` (API keys) and `config.json` (callsign, grid, hosts) are
  **gitignored**. Only `*.example` templates are committed. **Never commit a
  key.** Bring-your-own-key for QRZ, LoTW, Club Log, Pushover.
- Runtime data (caches, ADIF, LoTW state, `*.log`, `*.bak`) is gitignored — it's
  re-fetched/regenerated, not source.
- `vendor/` holds OSS reference clones (GT2, etc.) for **mining logic** (Art. 18)
  — gitignored, never shipped.

---

## Contribution workflow

- **Branch before `master`**; small, focused commits; commit before a rebase;
  merge often. (Constitution Art. 20)
- Commit messages: imperative subject, a body explaining *why* when the change
  defends an invariant (future-you will thank you). End AI-assisted commits with:
  ```
  Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>
  ```
- **Restart `grayline.service`** after any server change so the running instance
  reflects it — an edit that isn't restarted isn't live.
- Before you submit, walk the **invariant checklist**:
  - [ ] No write path to any operator log? (Art. 1)
  - [ ] Spot precedence / liveness-vs-data still holds? (Art. 8)
  - [ ] Worked/confirmed sources still distinct; LoTW still truth? (Art. 10)
  - [ ] Confirmed DXCC not overridden by `cty.dat`? (Art. 11)
  - [ ] Per-band award scope intact; ARRL-default preserved? (Art. 12)
  - [ ] Any TX/tuning path tested safely? (Art. 5)
  - [ ] Verified against real data, not asserted? (Art. 14–15)

When unsure, re-read the Constitution and the theory of operation. If the answer
isn't there, **ask the operator** — don't guess. (Art. 16)
