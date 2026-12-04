#!/usr/bin/env python3
"""
Grayline Server v0 — read-only web view of GoCluster spots.

Phase 2 starter from project_grayline_dashboard.md. Stdlib only.
Runs on .101, serves HTML to any browser on the LAN. No UDP at the
workstation, no Flex panadapter inject, no audio-critical interference.
"""

# PEP 563 — defer annotation evaluation so `X | None` union syntax parses as a
# string instead of being evaluated at import. Lets Grayline run on Python 3.8+
# (all our unions are annotations, none runtime), so a crew install on an older
# stock Python — e.g. a Mac's 3.9 — doesn't choke at import. Must stay first.
from __future__ import annotations

import asyncio
import socket
import gzip
import json
import logging
import math
import os
import re
import threading
import time
import datetime
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

import ssl_ctx
import dxcluster
import flexradio
import logbook_uploads
import lotw_fetch
import lotw_activity
import dxmarathon
import psk_heard
import peer_copies
import telnet_server
from ctydat import CtyDat
import worked_state
from worked_state import WorkedState, mode_class, resolve_prefecture, _US_STATES_50

log = logging.getLogger("grayline")

# ---------------- config ----------------
# Operator-specific settings live in config.json (gitignored — copy
# config.json.example and edit). Any key not present falls back to the
# genericized default below, so a fresh clone still starts; hardware- and
# credential-dependent features (Flex, telnet feed, uploads, LoTW fetch) default
# OFF until enabled in config.json. API credentials live separately in
# secrets.json (see secrets.json.example).
_BASE_DIR = Path(__file__).parent
# Config path is overridable via $GRAYLINE_CONFIG (handy for testing / multiple
# instances); defaults to config.json next to this script.
_CONFIG_PATH = Path(os.environ.get("GRAYLINE_CONFIG") or (_BASE_DIR / "config.json"))
def _load_config() -> dict:
    try:
        cfg = json.loads(_CONFIG_PATH.read_text())
        log.info("loaded config.json (%d keys)", len(cfg))
        return cfg
    except FileNotFoundError:
        log.warning("no config.json found — using built-in defaults. Set callsign / "
                    "home_grid / hosts in config.json (see config.json.example).")
        return {}
    except Exception as e:
        log.warning("config.json unreadable (%s) — using built-in defaults", e)
        return {}
CONFIG = _load_config()

GOCLUSTER_HOST = CONFIG.get("gocluster_host", "ve7cc.net")   # a public DX cluster by default
GOCLUSTER_PORT = CONFIG.get("gocluster_port", 23)
CALLSIGN = CONFIG.get("callsign", "N0CALL")
HOME_GRID = CONFIG.get("home_grid", "")  # 6-char Maidenhead (e.g. "FN31pr"); needed for distance filtering
PEER_RADIUS_MI = CONFIG.get("peer_radius_mi", 60)  # "who near me also copied this?" — local-peer radius for peer_copies
# Commands sent after login. Empty by default — standard DX clusters (ve7cc.net
# etc.) stream spots immediately with no setup. GoCluster / DXSpider filter
# dialects (PASS ..., SET GRID ...) go here via config.json for those servers.
LOGIN_COMMANDS = CONFIG.get("login_commands", [])
# When True, drop any spot whose spotter we can't place (no grid in the QRZ
# cache) — the strict "only verifiable spotters" policy. Requires QRZ creds +
# a warm cache to show anything, so it defaults False: a fresh install with a
# default public cluster shows spots immediately; distance is just blank until
# the spotter resolves. Set True (with QRZ creds) to filter unverifiable feeds.
REQUIRE_SPOTTER_GRID = CONFIG.get("require_spotter_grid", False)

# Per-band award scopes. HF chases DXCC×band (ARRL Challenge / 5BDXCC). 6m chases
# BOTH DXCC×band AND grids (FFMA + 6m DXCC are both meaningful awards). 2m and up
# chase grids only (VUCC is grid-based; DXCC on VHF/UHF is real but extremely
# specialized, and most operators just want to know "is this a new grid").
DXCC_BANDS = {"160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m"}
GRID_BANDS = {"6m", "2m", "1.25m", "70cm", "33cm", "23cm", "13cm", "9cm", "6cm", "3cm"}
HTTP_PORT = CONFIG.get("http_port", 8080)
# mDNS / Bonjour self-advertisement: publish "<mdns_name>.local" on the LAN so
# the dashboard answers at e.g. http://grayline.local instead of making you
# hunt for the server's IP. Needs the optional `zeroconf` package; silently
# skipped if it isn't installed. Link-local only: works on the same subnet,
# NOT across routers or over Tailscale/VPN (mDNS multicast isn't routed).
MDNS_ENABLED = CONFIG.get("mdns_enabled", True)
MDNS_NAME = CONFIG.get("mdns_name", "grayline")   # -> "<name>.local"
MDNS_IP = CONFIG.get("mdns_ip", "")               # "" = auto-detect primary LAN IP
# Spot lifetimes, by mode class. CW/Phone/other spots stay useful for a while —
# the station tends to sit on frequency calling CQ. Digital (FT8/FT4) is "while
# the iron is hot": a decode minutes old usually means the station finished its
# QSO or moved, so clicking it just tunes you to a dead frequency. Hence a much
# shorter default for digital. Both configurable.
SPOT_TTL = CONFIG.get("spot_ttl_sec", 600)                  # CW / Phone / other (seconds)
SPOT_TTL_DIGITAL = CONFIG.get("spot_ttl_digital_sec", 180)  # FT8 / FT4 — short; stale decodes = dead click-to-tune
# How long a higher-priority (e.g. local WSJT-X) cache entry stays authoritative
# without its OWN source updating it. Past this, its freq/audio-offset/tune data
# are assumed frozen (station moved or faded locally), so a lower-priority spot
# is allowed to take it over rather than leave a zombie local entry whose freq
# and click-to-tune target are stale. ~4 FT8 cycles.
LOCAL_SPOT_FRESH_SEC = 60
MAX_SPOTS = 5000      # hard cap
PURGE_INTERVAL = 30   # seconds
REGION = 2            # ARRL band plan

DEFAULT_RADIUS_MI = 300
QRZ_CACHE_PATH = _BASE_DIR / "qrz_cache.json"
CTY_DAT_PATH = _BASE_DIR / "cty.dat"
LOGBOOK_PATH = _BASE_DIR / "qrz_logbook.json"
FLEX_HOST = CONFIG.get("flex_host", "")
FLEX_PORT = CONFIG.get("flex_port", 4992)
FLEX_ENABLED = CONFIG.get("flex_enabled", False)

# ---------------- Rotator control (Hamlib rotctld proxy) ----------------
# Manual beam control (and later click-to-rotate / autopilot). The browser never
# talks to rotctld directly — it calls /api/rotor here and Grayline relays over
# the net-rotctl protocol to a Hamlib rotctld (the K3NG / Alliance HD-73 on the
# packet Pi). When the rotator brain later moves to an ESP32/MQTT, only these
# settings + the _rotor_* helpers change; the /rotor page never does.
ROTCTLD_HOST = CONFIG.get("rotctld_host", "192.168.1.45")
ROTCTLD_PORT = CONFIG.get("rotctld_port", 4533)
# Beam-vs-controller azimuth calibration: the raw value rotctld reports when the beam
# physically points TRUE NORTH. 0 = uncalibrated (controller reading == true bearing).
# WF8Z's HD-73 slipped on the mast — north reads 243, so the mechanical stop at raw 180
# lands at true ~297 (WNW). true = (raw - this) % 360 ; raw = (true + this) % 360.
ROTOR_NORTH_RAW = float(CONFIG.get("rotor_az_north_raw", 0.0))

# Phase 2 panadapter injection tuning
FLEX_INJECT_ENABLED = CONFIG.get("flex_inject_enabled", False)
FLEX_INJECT_RATE_SEC = 0.5         # max 2 spots/sec to the radio (gentle on the API)
FLEX_INJECT_LIFETIME_SEC = 600     # how long Flex keeps each spot before auto-expiring it
FLEX_INJECT_DEDUP_SEC = 300        # don't re-inject the same (band, freq, call) within this window
FLEX_INJECT_SKIP_MODES = {"FT8", "FT4"}  # WSJT-X handles digital modes natively via DAX

# ---------------- Local skimmer suppression ----------------
# A home CW skimmer typically spots under your callsign (e.g. CALL and CALL-1).
# During contests it busts a high volume of calls and can flood the feed with
# junk. Flip EXCLUDE_LOCAL_SKIMMER True to drop those at ingest — kills them
# everywhere downstream (web UI, Flex inject, telnet feed). WSJT-X local decodes
# (source WSJTX-LOCAL) are NOT skimmer spots and are always kept. Override the
# matched spotter callsigns with local_skimmer_spotters in config.json; the
# default is [CALL, CALL-1].
EXCLUDE_LOCAL_SKIMMER = CONFIG.get("exclude_local_skimmer", False)   # set True during contests to drop the home skimmer's busted spots
LOCAL_SKIMMER_SPOTTERS = set(CONFIG.get("local_skimmer_spotters", [CALLSIGN, f"{CALLSIGN}-1"]))

# ---------------- SDC / DX-cluster telnet feed ----------------
# Re-broadcast GrayLine's filtered, annotated spots as a standard DX Spider
# telnet node so SDC-Connectors (or any DX cluster client) can consume them.
# Feed policy: LOCAL-spotter spots only — the same tiered radius as the web
# UI's "Local spotters only" toggle (HF <=300 mi, VHF+ <=150 mi of HOME_GRID).
# The per-band radius overrides in the browser are localStorage-only; the feed
# applies the fixed tiered default server-side.
TELNET_FEED_ENABLED = CONFIG.get("telnet_feed_enabled", False)
TELNET_FEED_PORT = CONFIG.get("telnet_feed_port", 7374)              # NOT 7301 (dxfilter) / 7373 (SDC's own server)
TELNET_FEED_NODE = CONFIG.get("telnet_feed_node", f"{CALLSIGN}-2")   # DX Spider node call advertised to clients
TELNET_FEED_RADIUS_HF_MI = 300
TELNET_FEED_RADIUS_VHF_MI = 150
# 6m and up are "local-signal" bands — nearer spotters are the meaningful ones.
# Mirrors the browser's VHF_PLUS_BANDS set so the feed and the UI agree.
TELNET_FEED_VHF_PLUS_BANDS = frozenset(
    {"6m", "2m", "1.25m", "70cm", "33cm", "23cm", "13cm", "9cm", "6cm", "3cm", "1.25cm"})

# WSJT-X UDP integration
# Listen for WSJT-X broadcasts (heartbeat, status, decode) so Grayline
# (a) ingests our own real-time decodes as local-source spots, and
# (b) knows the current dial frequency for click-to-tune audio-offset math.
WSJTX_ENABLED = CONFIG.get("wsjtx_enabled", True)
PEER_SPOTS_ENABLED = CONFIG.get("peer_spots_enabled", True)  # synthesize Live-view spots from local-peer PSKReporter receptions (peer-spots)
# Peer-group activity: callsigns whose TRANSMISSIONS we track from our OWN WSJT-X
# decodes (people you can hear — works even if they don't run Grayline). Powers
# the /peers page: "N8ECI -> W1ABC (R-15)" without tuning to their freq.
PEER_GROUP = set(c.upper() for c in CONFIG.get("peer_group", []))  # mutable: editable live from /peers
_peer_group_lock = threading.Lock()
_peer_activity: dict = {}                # PEER(upper) -> {working, exchange, message, freq_khz, snr, mode, band, ts}
_peer_activity_lock = threading.Lock()
WSJTX_LISTEN_HOST = "0.0.0.0"
WSJTX_LISTEN_PORT = CONFIG.get("wsjtx_listen_port", 2237)             # WSJT-X default UDP server port
# WSJT-X can be told to MULTICAST its UDP stream (so GridTracker, Grayline, …
# all hear it at once). GridTracker joins the multicast group explicitly; a
# bare 0.0.0.0 bind does NOT join, so Grayline would silently miss a multicast
# feed — it only ever caught one via an all-hosts quirk that newer network
# stacks drop. We therefore JOIN the configured groups with IP_ADD_MEMBERSHIP.
# 224.0.0.1 is the all-hosts link-local group WSJT-X uses for multicast by
# default. Set [] for pure unicast/broadcast (the old behavior). Joining is
# purely additive — unicast and broadcast still arrive either way.
WSJTX_MULTICAST_GROUPS = [g for g in CONFIG.get("wsjtx_multicast_groups", ["224.0.0.1"]) if g]
# Interface IP to join the group on. "0.0.0.0" lets the kernel pick the default
# multicast interface — correct for a single-NIC host. On a multi-homed box
# (LAN NIC + a Tailscale/VPN iface) set this to the LAN IP so the join lands on
# the interface WSJT-X's multicast actually arrives on.
WSJTX_MULTICAST_IFACE = CONFIG.get("wsjtx_multicast_iface", "0.0.0.0")
# Mirror every received WSJT-X UDP datagram (verbatim) to these hosts, so other
# consumers (e.g. GridTracker on another machine) see the same live stream and
# you can compare worked/needed status side-by-side. List of [host, port].
WSJTX_FORWARD_TARGETS = [tuple(t) for t in CONFIG.get("wsjtx_forward_targets", [])]
_wsjtx_fwd_sock = None                # lazily created in _forward_wsjtx
WSJTX_AUDIO_MIN_HZ = 200             # WSJT-X passband minimum (below this, decoder doesn't see signal)
WSJTX_AUDIO_MAX_HZ = 3000            # WSJT-X passband maximum
WSJTX_STATE_TTL_SEC = 60             # forget WSJT-X state if no heartbeat/status for this long
# Label prefixes that mark the PRIMARY operating decoder (WSJT-X-Improved). When
# several decoders share one DAX/band (a decoder-comparison run: AethC + MSHV +
# JTDX all on 6m), a click-to-tune Reply routes to the primary whenever it
# actually decoded the signal; a non-primary is used only as a flagged
# fall-through when the primary missed the decode. Fred's Improved instances are
# AethB/C/D (per-band Aether slices), so a case-insensitive "Aeth" prefix marks
# them and a new band ('AethE') needs no config change.
WSJTX_PRIMARY_LABELS = [s.strip() for s in CONFIG.get("wsjtx_primary_labels", ["Aeth"]) if s and s.strip()]

# FORCE-KEYING decoders (Decodium): a WSJT-X Reply makes them enable TX and key
# IMMEDIATELY, ignoring the Enable-TX toggle. So instead of driving Decodium with
# Reply (which would surprise-transmit into the amp), Grayline drives it via its
# native WebSocket command API: click = setDxCall (STAGE, no TX), Enable TX =
# startTx (the ONLY keying action), Clear TX = setTxFreq, Halt = halt (direct, far
# snappier than UDP HaltTx). WSJT-X family respects Enable-TX and keeps its normal
# Reply path. Decoder detected by Heartbeat version (Decodium='1.0.x'; WSJT-X=
# '2.x'/'3.x') OR a rig-name prefix. Keeps vanilla sacred (Jim/Mitch unaffected).
WSJTX_DECODIUM_LABELS = [s.strip() for s in CONFIG.get("wsjtx_decodium_labels", ["DEC"]) if s and s.strip()]
WSJTX_DECODIUM_VERSION_RE = CONFIG.get("wsjtx_decodium_version_re", r"^1\.0\.")
# Decodium WebSocket command API: served on (web_http_port + 1) with a ?token=.
# Token lives in gitignored config.json. Empty token => Decodium drive disabled.
DECODIUM_WS_HTTP_PORT = int(CONFIG.get("decodium_ws_http_port", 8080))   # WS is this + 1
DECODIUM_WS_TOKEN = CONFIG.get("decodium_ws_token", "")

# N1MM / SDC-Connectors QSO logging
# Listen for N1MM-compatible <contactinfo> UDP broadcasts (from N1MM Logger+ or
# SDC-Connectors) and mark the station worked in real time — award pills flip
# 'new'->'worked' on the next /spots.json poll, reusing the same ingest pipeline
# as WSJT-X logging (ADIF append + worked-state + logbook upload). Useful when
# running a contest in N1MM/SDC instead of WSJT-X.
N1MM_ENABLED = CONFIG.get("n1mm_enabled", True)
N1MM_LISTEN_HOST = "0.0.0.0"
N1MM_LISTEN_PORT = CONFIG.get("n1mm_listen_port", 12060)             # N1MM "Contact" broadcast port (matches GTBridge)

# Master switch for real-time logbook uploads (QRZ/ClubLog/eQSL) fired on every
# QSO logged via WSJT-X or N1MM. When True, every logged QSO appears on QRZ
# almost immediately — which during a contest is a non-radio confirmation
# channel (a station could verify a QSO via your QRZ page instead of off the
# air), something most contest rules prohibit. Keep it FALSE while contesting
# and batch-upload the clean local ADIF afterward; flip True for everyday ops.
LOGBOOK_UPLOAD_ENABLED = CONFIG.get("logbook_upload_enabled", False)   # uploads each logged QSO to QRZ + LoTW. Keep False while contesting (avoids live off-air QSO confirmation).

# Modes operated through WSJT-X (or a JTDX/MSHV equivalent that speaks the same
# UDP protocol). When clicking a spot in any of these modes, click-to-tune
# routes EXCLUSIVELY to WSJT-X — never to the Flex slice — and only fires if
# a WSJT-X instance is currently tuned to that spot's band. Otherwise no
# action is taken (don't surprise the operator with an unexpected Flex retune
# during a digital-mode QSO).
WSJTX_MODES = {"FT8", "FT4", "JT65", "JT9", "MSK144", "Q65",
               "FST4", "FST4W", "WSPR", "JT4"}

# Local ADIF file written on every WSJT-X QSO Logged broadcast. This is the
# canonical real-time log fed by Grayline directly from WSJT-X UDP — separate
# from QRZ logbook (which lags by minutes-to-hours via cron-pulled fetch).
# Future steps: parallel uploads to QRZ / ClubLog / eQSL / LoTW from this file.
QSO_LOG_PATH = _BASE_DIR / "qso_logged.adi"

# LoTW incremental download. Pulls confirmations from ARRL LoTW directly
# rather than waiting for them to surface via QRZ logbook (which lags by
# operator manual processing). Closes the Aruba/EU-Russia confirmation gap
# observed when QRZ hadn't yet reflected LoTW state. See lotw_fetch.py for
# the cursor + auth model (lifted from GT2 adif.js).
LOTW_FETCH_ENABLED = CONFIG.get("lotw_fetch_enabled", False)
LOTW_FETCH_INTERVAL_SEC = 3600   # 1 hr — LoTW pull is incremental; hourly is plenty

# Roster LoTW-user badge: a station that uploaded to LoTW within this many days
# is a "fresh" / good-bet target (the QSO will confirm). Stale users get a dimmed
# badge; non-users get none. Default 365 (Fred's "within the past year" rule of
# thumb). Mirror this into the frontend so the slider can tune it later.
LOTW_FRESH_DAYS = int(CONFIG.get("lotw_fresh_days", 365))

# Source priority for spot dedup. Higher numbers win when the same
# (band, mode, freq, call) tuple arrives from multiple sources within
# the spot TTL. Local sources (our own WSJT-X, our skimmer) always
# beat external cluster aggregators because we trust our own RX path
# more than third-party propagation.
SOURCE_PRIORITY = {
    "WSJTX-LOCAL": 100,    # our running WSJT-X — highest fidelity
    "SPARKGAP-LOCAL": 90,  # a local CW skimmer at the home station
    "PEER": 70,            # a local peer (within PEER_RADIUS_MI) heard it via PSKReporter —
                           # beats a far cluster spot for display (a neighbor's ears are a
                           # better local-workability proxy), loses to our own RX
    "GOCLUSTER": 50,       # local validated aggregator (default external feed)
    # everything else (RBN, DXSummit, PSKR ingest via GoCluster) defaults to 10
}
SOURCE_PRIORITY_DEFAULT = 10

# Loaded at startup
_cty: CtyDat | None = None
_worked: WorkedState | None = None
_flex: flexradio.FlexRadioClient | None = None
_flex_inject_queue: asyncio.Queue | None = None
_flex_recent_injects: dict[tuple, float] = {}
# Main asyncio event loop reference, captured at start of main(). Threads
# (HTTP handler) use this with asyncio.run_coroutine_threadsafe to call into
# async-only APIs like FlexRadioClient.tune().
_main_loop: asyncio.AbstractEventLoop | None = None
# DX-cluster telnet feed server (SDC-Connectors et al.), started in main().
_telnet_feed: "telnet_server.TelnetServer | None" = None

# Highest-freq band first, descending. Matches SmartSDR / HRD convention.
# Includes microwave bands so they have tab slots if spots ever arrive (rare via
# cluster but possible during contests / activations).
BAND_ORDER = ["3cm", "6cm", "9cm", "13cm", "23cm", "33cm", "70cm", "1.25m",
              "2m", "6m", "10m", "12m", "15m", "17m",
              "20m", "30m", "40m", "60m", "80m", "160m"]

# In-memory copy of GTBridge's QRZ cache. Loaded at startup; reloaded
# periodically to pick up new entries gtbridge has added live.
_qrz_cache: dict[str, str] = {}
_qrz_cache_lock = threading.Lock()


def load_qrz_cache():
    global _qrz_cache
    try:
        data = json.loads(QRZ_CACHE_PATH.read_text())
        with _qrz_cache_lock:
            _qrz_cache = data
        log.info("QRZ cache loaded: %d entries", len(data))
    except Exception as e:
        log.warning("QRZ cache load failed: %s", e)


def qrz_cache_reload_loop():
    while True:
        time.sleep(600)  # reload every 10 minutes
        load_qrz_cache()


def normalize_spotter(spotter: str) -> str:
    """Strip suffix (e.g. -#, -@) and operator-status notation (/4, /M, /P, /QRP)
    to get the base licensed callsign for QRZ lookup."""
    if not spotter:
        return ""
    s = spotter.upper()
    # Strip on first / first — handles FG1G/4/30, K3LR/M, W1AW/4, etc.
    if "/" in s:
        s = s.split("/")[0]
    if "-" in s:
        s = s.split("-")[0]
    return s


# Base callsigns whose spots originate AT home — my own station plus my local
# skimmer SSIDs (normalize_spotter() already collapses WF8Z-1/-4/etc. to WF8Z).
# spotter_distance_mi() forces these to 0 mi so my own catches show "0 mi",
# sort to the top of a distance sort, and always pass the local-spotter filter.
_LOCAL_SKIMMER_BASES = {normalize_spotter(s) for s in LOCAL_SKIMMER_SPOTTERS} | {(CALLSIGN or "").upper()}


# ---- Active QRZ lookup queue ----
# When add_spot sees an unknown spotter, we enqueue it. A background worker
# pops from the queue, calls QRZ's XML API (rate-limited), and writes the
# result back to qrz_cache.json so GTBridge benefits from the same lookups.
_lookup_queue: "OrderedDict[str, None]" = OrderedDict()  # used as ordered set
_lookup_queue_lock = threading.Lock()
_negative_cache: dict[str, float] = {}  # callsign -> ts of failed lookup; skip for a while
_NEGATIVE_TTL = 86400  # don't re-look-up the same unresolvable call for 24h
_LOOKUP_RATE_SEC = 2.0  # min seconds between QRZ API calls


def _enqueue_lookup(callsign: str):
    if not callsign:
        return
    with _qrz_cache_lock:
        if callsign in _qrz_cache:
            return  # already resolved
    now = time.time()
    last_failed = _negative_cache.get(callsign)
    if last_failed and (now - last_failed) < _NEGATIVE_TTL:
        return  # skip recently-failed lookups
    with _lookup_queue_lock:
        if callsign in _lookup_queue:
            return
        _lookup_queue[callsign] = None
        # Cap queue size — drop oldest if we ever runaway
        while len(_lookup_queue) > 5000:
            _lookup_queue.popitem(last=False)


def _qrz_writeback(callsign: str, grid: str):
    """Atomically merge a single (callsign, grid) into qrz_cache.json on disk
    so GTBridge picks it up too. Re-reads current disk state to avoid clobbering
    entries GTBridge wrote concurrently."""
    try:
        if QRZ_CACHE_PATH.exists():
            disk = json.loads(QRZ_CACHE_PATH.read_text())
        else:
            disk = {}
        if disk.get(callsign) == grid:
            # In-memory cache is also kept in sync below, no disk change needed.
            return
        disk[callsign] = grid
        tmp = QRZ_CACHE_PATH.with_suffix(QRZ_CACHE_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps(disk, indent=1, sort_keys=True))
        tmp.replace(QRZ_CACHE_PATH)
    except Exception as e:
        log.warning("QRZ cache writeback failed for %s: %s", callsign, e)


# ---- JA prefecture cache (for the WAJA spot pill) ----
# Maps a JA callsign -> prefecture code ("01".."47"), or "" when QRZ knows the
# call but we couldn't resolve a prefecture from its addr2 (cache the negative so
# we don't keep re-querying). Resolved best-effort from QRZ addr2 by the same
# lookup worker, on a separate lower-priority queue. Advisory only — never award
# credit (that comes from the logged QSO's STATE/CNTY). Written only by us, so no
# external-reload loop is needed (unlike the GTBridge-shared grid cache).
JA_PREF_CACHE_PATH = _BASE_DIR / "ja_pref_cache.json"
_ja_pref_cache: dict[str, str] = {}
_ja_pref_cache_lock = threading.Lock()
_pref_queue: "OrderedDict[str, None]" = OrderedDict()  # JA calls awaiting prefecture lookup
_pref_queue_lock = threading.Lock()


def load_ja_pref_cache():
    global _ja_pref_cache
    try:
        data = json.loads(JA_PREF_CACHE_PATH.read_text())
        with _ja_pref_cache_lock:
            _ja_pref_cache = data
        log.info("JA prefecture cache loaded: %d entries", len(data))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("JA prefecture cache load failed: %s", e)


def _ja_pref_writeback(callsign: str, code: str):
    """Persist a single (callsign, code) to ja_pref_cache.json. code may be ""
    (negative cache: call exists but no resolvable prefecture)."""
    try:
        with _ja_pref_cache_lock:
            snapshot = dict(_ja_pref_cache)
        tmp = JA_PREF_CACHE_PATH.with_suffix(JA_PREF_CACHE_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps(snapshot, indent=1, sort_keys=True))
        tmp.replace(JA_PREF_CACHE_PATH)
    except Exception as e:
        log.warning("JA prefecture cache writeback failed for %s: %s", callsign, e)


def _enqueue_pref(callsign: str):
    """Queue a JA callsign for a prefecture (addr2) lookup, if not already
    cached or queued. Lower priority than grid lookups."""
    if not callsign:
        return
    with _ja_pref_cache_lock:
        if callsign in _ja_pref_cache:
            return
    with _pref_queue_lock:
        if callsign in _pref_queue:
            return
        _pref_queue[callsign] = None
        while len(_pref_queue) > 5000:
            _pref_queue.popitem(last=False)


def _ja_pref_for_spot(call: str):
    """Return (pref_code, waja_status) for a JA spot. Enqueues a lookup on a
    cache miss. ("","") forms: unknown-yet or unresolved -> ("", None) -> no pill;
    a resolved code -> (code, "new"/"worked"/"confirmed")."""
    with _ja_pref_cache_lock:
        code = _ja_pref_cache.get(call)
    if code is None:
        _enqueue_pref(call)      # not looked up yet
        return "", None
    if not code:
        return "", None          # looked up, no resolvable prefecture
    return code, (_worked.prefecture_status(code) if _worked else "new")


def _apply_prefecture_to_cache(call: str, code: str):
    """After a prefecture lookup resolves, stamp it onto any cached JA spots for
    that call so the pill appears immediately (not just on the next refresh)."""
    if not _worked:
        return
    status = _worked.prefecture_status(code)
    with _lock:
        for s in _cache.values():
            if s.get("dx_call") == call and s.get("country") == "Japan":
                s["waja_pref"] = code
                s["waja_status"] = status


def qrz_lookup_worker():
    """Background worker: pops from queue, calls QRZ XML API, caches result."""
    import qrz as qrz_module  # use existing GTBridge QRZ client for auth + parse
    try:
        secrets = json.loads((_BASE_DIR / "secrets.json").read_text())
        client = qrz_module.QRZLookup(
            username=secrets["qrz_user"],
            password=secrets["qrz_password"],
            cache_file=str(QRZ_CACHE_PATH),  # share cache with GTBridge
        )
    except Exception as e:
        log.warning("QRZ lookup worker init failed (no active lookups): %s", e)
        return

    while True:
        # Grid lookups take priority — in strict mode they gate spot ingest.
        with _lookup_queue_lock:
            callsign = _lookup_queue.popitem(last=False)[0] if _lookup_queue else None
        if callsign:
            # Skip if it's been resolved between enqueue and pop
            with _qrz_cache_lock:
                if callsign in _qrz_cache:
                    continue
            try:
                grid = client._fetch_grid(callsign)  # synchronous; blocks for HTTP
            except Exception as e:
                log.warning("QRZ lookup error for %s: %s", callsign, e)
                grid = None
                _negative_cache[callsign] = time.time()
            if grid and isinstance(grid, str) and len(grid) >= 4:
                with _qrz_cache_lock:
                    _qrz_cache[callsign] = grid
                _qrz_writeback(callsign, grid)
                log.info("QRZ lookup: %s -> %s", callsign, grid)
            else:
                _negative_cache[callsign] = time.time()
            time.sleep(_LOOKUP_RATE_SEC)
            continue

        # Then JA prefecture lookups (advisory WAJA pill, lower priority).
        with _pref_queue_lock:
            pcall = _pref_queue.popitem(last=False)[0] if _pref_queue else None
        if pcall:
            with _ja_pref_cache_lock:
                if pcall in _ja_pref_cache:
                    continue  # resolved between enqueue and pop
            try:
                addr2 = client.fetch_addr2(pcall)
            except Exception as e:
                log.warning("QRZ addr2 lookup error for %s: %s", pcall, e)
                addr2 = None
            if addr2 is None:
                # Transient failure — don't cache; it'll re-enqueue on the next
                # JA spot for this call (naturally rate-limited by spot arrival).
                pass
            else:
                code = resolve_prefecture(pcall, addr2) or ""
                with _ja_pref_cache_lock:
                    _ja_pref_cache[pcall] = code
                _ja_pref_writeback(pcall, code)
                if code:
                    log.info("JA prefecture: %s -> %s", pcall, code)
                    _apply_prefecture_to_cache(pcall, code)
            time.sleep(_LOOKUP_RATE_SEC)
            continue

        time.sleep(5)


def _should_inject_to_flex(record: dict, active_bands: set[str]) -> bool:
    """True if this cached spot record should be queued for panadapter injection."""
    if not FLEX_INJECT_ENABLED or not _flex or not _flex.connected:
        return False
    if record["band"] not in active_bands:
        return False
    mode = (record.get("mode") or "").upper()
    if mode in FLEX_INJECT_SKIP_MODES:
        return False
    key = (record["band"], round(record["freq_khz"], 1), record["dx_call"])
    last = _flex_recent_injects.get(key)
    if last and (time.time() - last) < FLEX_INJECT_DEDUP_SEC:
        return False
    return True


def _maybe_queue_flex_inject(record: dict):
    """Best-effort enqueue for Flex injection. Called from add_spot. Non-blocking."""
    if _flex_inject_queue is None:
        return
    snap = active_bands_snapshot()
    if not snap.get("connected"):
        return
    active = set(snap.get("bands", []))
    if not active:
        return
    if not _should_inject_to_flex(record, active):
        return
    try:
        _flex_inject_queue.put_nowait(record)
    except asyncio.QueueFull:
        pass  # queue saturated; skip rather than block ingest


async def flex_inject_worker():
    """Drain the inject queue at rate limit, push each spot to the Flex panadapter.

    Per-spot rate limit (FLEX_INJECT_RATE_SEC = 0.5s) keeps API command load
    well below the level that competed with SmartSDR's audio DPCs in the
    earlier GTBridge-firehose era. With a 600s spot lifetime on the Flex
    side, we re-inject each spot at most once per 5 minutes (dedup window),
    so a typical cache of ~50 active-band non-FT spots produces ~10
    injects/min steady-state — orders of magnitude below the breaking point."""
    global _flex_inject_queue
    while True:
        try:
            record = await _flex_inject_queue.get()
        except asyncio.CancelledError:
            break
        try:
            if not _flex or not _flex.connected:
                continue
            await _flex.spot_add(
                callsign=record["dx_call"],
                freq_mhz=record["freq_khz"] / 1000.0,
                mode=(record.get("mode") or ""),
                comment=(record.get("spotter") or ""),
                lifetime_seconds=FLEX_INJECT_LIFETIME_SEC,
            )
            key = (record["band"], round(record["freq_khz"], 1), record["dx_call"])
            _flex_recent_injects[key] = time.time()
            # Periodic cleanup of stale dedup entries
            if len(_flex_recent_injects) > 2000:
                cutoff = time.time() - FLEX_INJECT_DEDUP_SEC
                stale = [k for k, t in _flex_recent_injects.items() if t < cutoff]
                for k in stale:
                    _flex_recent_injects.pop(k, None)
        except Exception as e:
            log.warning("Flex inject failed for %s: %s", record.get("dx_call"), e)
        await asyncio.sleep(FLEX_INJECT_RATE_SEC)


# ---------------- WSJT-X UDP integration ----------------
# Per-client WSJT-X state. Keyed by client_id so multiple WSJT-X instances
# can be tracked independently (typical in SO2R: one WSJT-X per radio).
# Each entry carries the latest dial freq + mode + the source addr so
# Reply UDP packets can be sent back to the right WSJT-X.
_wsjtx_state: dict[str, dict] = {}
_wsjtx_state_lock = threading.Lock()
# Last time we heard ANY packet (heartbeat/status/decode) from a client_id.
# Keyed alive-detection: MSHV only sends Status WHILE decoding, so on a dead
# band it drops to heartbeats — Status freshness would falsely read "silent".
_wsjtx_last_seen: dict[str, float] = {}
_wsjtx_last_seen_lock = threading.Lock()
_wsjtx_transport = None  # set by the listener task on startup; reused for sends
_wsjtx_loop = None       # asyncio event loop owning _wsjtx_transport (for threadsafe sends from the HTTP thread)
_wsjtx_version: dict[str, str] = {}   # client_id -> Heartbeat version string (decoder-software ID; Decodium='1.0.x')

# FT8 message text → spotted callsign + grid extractor.
# Standard message forms:
#   "CQ <call> <grid>"              — call is the transmitter
#   "CQ DX <call> <grid>"           — same, with directional prefix
#   "CQ TEST <call> <grid>"         — contest CQ (Field Day, etc.)
#   "<callee> <transmitter> <msg>"  — directed message; transmitter is the SECOND call
#                                     per the FT8 protocol convention. <msg> may be a
#                                     grid (AB12), a signal report (-15), an ack (R-15 / RR73),
#                                     or a 73.
_GRID_RE = re.compile(r'^[A-R]{2}[0-9]{2}([a-x]{2})?$')
_CALL_RE = re.compile(r'^[A-Z0-9]{1,3}[0-9][A-Z0-9]*[A-Z](?:/[A-Z0-9]+)?$')
_CQ_PREFIX_WORDS = {"DX", "NA", "EU", "AS", "AF", "OC", "SA", "JA", "TEST", "FD", "WW"}
# FT8 reserved tokens that can collide with the grid regex (RR73 in particular —
# RR is in A-R range and 73 looks like grid digits, but the token is the
# final-confirmation marker, never an actual grid).
_FT8_RESERVED_TOKENS = {"RR73", "RRR", "73"}


def _is_grid(s: str) -> bool:
    if not s or s in _FT8_RESERVED_TOKENS:
        return False
    return bool(_GRID_RE.match(s))


def _looks_like_call(s: str) -> bool:
    """Heuristic: starts with letter or digit, contains a digit, looks like a callsign.
    Tolerates portable/modifier suffixes (/P, /M, /<region>).
    """
    return bool(s and _CALL_RE.match(s.upper()))


def parse_ft8_message(message: str) -> tuple[str | None, str | None]:
    """Extract (transmitting_call, grid) from a WSJT-X-decoded FT8/FT4 message text.

    Returns (call, grid) where either may be None if the form isn't recognized.
    The *call* returned is the station that TRANSMITTED the signal — the one
    we'd want to spot on the cluster. Per FT8 protocol, in directed messages
    that's the SECOND call ("<being_called> <transmitter> <message>").
    """
    if not message:
        return None, None
    parts = message.strip().split()
    if not parts:
        return None, None

    if parts[0] == "CQ":
        # "CQ <call> [<grid>]" or "CQ <prefix> <call> [<grid>]"
        if len(parts) >= 2 and parts[1] in _CQ_PREFIX_WORDS:
            call_idx = 2
        else:
            call_idx = 1
        if len(parts) > call_idx and _looks_like_call(parts[call_idx]):
            call = parts[call_idx]
            grid = parts[call_idx + 1] if len(parts) > call_idx + 1 and _is_grid(parts[call_idx + 1]) else None
            return call, grid
        return None, None

    # Directed exchange: "<callee> <transmitter> <message>"
    # Skip if first token isn't a call (might be a non-standard format).
    if len(parts) >= 2 and _looks_like_call(parts[0]) and _looks_like_call(parts[1]):
        transmitter = parts[1]
        grid = None
        if len(parts) >= 3 and _is_grid(parts[2]):
            grid = parts[2]
        return transmitter, grid

    return None, None


def _wsjtx_spotter_label(client_id: str) -> str:
    """Extract a short instance label from a WSJT-X client_id.

    WSJT-X title format is typically 'WSJT-X - <InstanceName>' (e.g.
    'WSJT-X - SliceA' for the SO2R instance Fred runs on his Flex SliceA).
    This returns the part after the last ' - ' separator, which becomes
    the displayed spotter on WSJTX-LOCAL spots — visual confirmation
    that the spot came from the operator's running WSJT-X right now.

    Falls back to the whole client_id if no separator, or 'WSJTX' if empty.
    """
    cid = (client_id or "").strip()
    if not cid:
        return "WSJTX"
    if " - " in cid:
        label = cid.rsplit(" - ", 1)[-1].strip()
        return label or "WSJTX"
    return cid


def _wsjtx_is_primary(client_id: str) -> bool:
    """True if this WSJT-X instance is the designated PRIMARY operating decoder
    (WSJT-X-Improved). Click-to-tune Replies route to the primary whenever it
    actually decoded the signal; a non-primary (MSHV/JTDX) is a flagged
    fall-through used only when the primary missed the decode. Match is a
    case-insensitive label prefix (WSJTX_PRIMARY_LABELS)."""
    if not WSJTX_PRIMARY_LABELS:
        return False
    lbl = _wsjtx_spotter_label(client_id).upper()
    return any(lbl.startswith(p.upper()) for p in WSJTX_PRIMARY_LABELS)


def _wsjtx_is_decodium(client_id: str) -> bool:
    """True if this instance FORCE-KEYS on a Reply (Decodium) and therefore needs the
    arm/confirm gate on click-to-tune. WSJT-X family respects Enable-TX (single-click
    safe) → returns False. Detected by Heartbeat version (Decodium reports '1.0.x';
    WSJT-X/Improved/JTDX/MSHV report '2.x'/'3.x') OR a rig-name prefix override
    (WSJTX_DECODIUM_LABELS). Version wins (rename-proof) when a Heartbeat's been seen."""
    ver = _wsjtx_version.get(client_id, "")
    if ver and WSJTX_DECODIUM_VERSION_RE and re.match(WSJTX_DECODIUM_VERSION_RE, ver):
        return True
    if not WSJTX_DECODIUM_LABELS:
        return False
    lbl = _wsjtx_spotter_label(client_id).upper()
    return any(lbl.startswith(p.upper()) for p in WSJTX_DECODIUM_LABELS)


def _wsjtx_state_update(client_id: str, parsed: dict, source_addr: tuple):
    """Refresh per-client WSJT-X state from a parsed Status message."""
    with _wsjtx_state_lock:
        prev = _wsjtx_state.get(client_id)
        _wsjtx_state[client_id] = {
            "ts": time.time(),
            "client_id": client_id,
            "dial_freq_hz": parsed.get("dial_freq_hz", 0),
            "mode": parsed.get("mode", "") or "",
            "sub_mode": parsed.get("sub_mode", "") or "",
            "rx_df": parsed.get("rx_df", 0) or 0,
            "tx_df": parsed.get("tx_df", 0) or 0,
            "de_call": parsed.get("de_call", "") or "",
            "de_grid": parsed.get("de_grid", "") or "",
            "dx_call": parsed.get("dx_call", "") or "",     # who WE're working right now
            "dx_grid": parsed.get("dx_grid", "") or "",
            "report": parsed.get("report", "") or "",
            "tx_message": parsed.get("tx_message", "") or "",  # the exact text we're sending
            "tx_enabled": parsed.get("tx_enabled", False),
            "transmitting": parsed.get("transmitting", False),
            "decoding": parsed.get("decoding", False),
            "source_addr": source_addr,  # (host, port) — where to send Reply UDP back to
        }
    # Surface MY outgoing TX in the per-station thread (WSJT-X never decodes its own TX).
    _maybe_record_my_tx(parsed, prev, client_id)


def _wsjtx_state_get_latest() -> dict | None:
    """Return the most recently-updated WSJT-X state entry, or None if empty/stale."""
    cutoff = time.time() - WSJTX_STATE_TTL_SEC
    with _wsjtx_state_lock:
        live = [s for s in _wsjtx_state.values() if s["ts"] >= cutoff]
        if not live:
            return None
        return max(live, key=lambda s: s["ts"])


def _wsjtx_state_for_band(band: str, freq_khz: float | None = None) -> dict | None:
    """Return the live WSJT-X state to route a click-to-tune to. Gated on the
    instance's dial being on the given band (operator-respect: clicking an FT8
    spot when no WSJT-X is on that band does nothing).

    When freq_khz is given and MORE THAN ONE instance is on the band (e.g. a
    SliceA WSJT-X on 50.313 and a SliceB WSJT-X on 50.323 — both '6m'), prefer
    the instance whose audio passband [MIN..MAX Hz above its dial] actually
    CONTAINS the signal, so a 50.313 spot routes to the 50.313 slice instead of
    whichever instance merely sent a Status most recently. Among in-window
    instances the most recently heard wins. If none can currently hear it, fall
    back to the most-recent band match so the caller still reports the honest
    'dial would need adjusting' against a real dial."""
    if not band:
        return None
    cutoff = time.time() - WSJTX_STATE_TTL_SEC
    matches = []
    with _wsjtx_state_lock:
        for state in _wsjtx_state.values():
            if state["ts"] < cutoff:
                continue
            state_band = dxcluster.freq_to_band(state["dial_freq_hz"] / 1000.0)
            if state_band == band:
                matches.append(state)
    if not matches:
        return None
    if freq_khz is not None:
        in_window = []
        for s in matches:
            audio_hz = round((freq_khz - s["dial_freq_hz"] / 1000.0) * 1000)
            if WSJTX_AUDIO_MIN_HZ <= audio_hz <= WSJTX_AUDIO_MAX_HZ:
                in_window.append(s)
        if in_window:
            return max(in_window, key=lambda s: s["ts"])
    return max(matches, key=lambda s: s["ts"])


def _wsjtx_reply_target(band: str, freq_khz: float | None = None,
                        decoded_by: set | None = None) -> tuple:
    """Pick the WSJT-X instance to send a click-to-tune Reply to, honoring the
    PRIMARY-decoder preference with a flagged fall-through.

    Returns (state, info). state is the chosen instance state dict (or None);
    info = {fell_through: bool, primary_label: str|None, target_label: str|None,
    reason: str}.

    Same precedence shape as the spot invariant — primary always wins; when it
    can't serve, another can:
      - Candidate pool = instances live on `band`; with freq_khz, prefer those
        whose audio passband CONTAINS the signal (can actually hear it).
      - If decoded_by is given (client_ids that produced THIS local decode),
        restrict candidates to that set: a Reply only matches an instance that
        actually decoded the signal. This is what makes the fall-through honest.
      - Among candidates the primary (WSJT-X-Improved) wins. Only if no primary
        is a candidate do we fall through to the most-recent non-primary and set
        fell_through=True so the caller can tell the operator."""
    none_info = {"fell_through": False, "primary_label": None,
                 "target_label": None, "reason": ""}
    if not band:
        return None, {**none_info, "reason": "no band"}
    cutoff = time.time() - WSJTX_STATE_TTL_SEC
    with _wsjtx_state_lock:
        live = [dict(s) for s in _wsjtx_state.values() if s["ts"] >= cutoff]
    band_matches = [s for s in live
                    if dxcluster.freq_to_band(s["dial_freq_hz"] / 1000.0) == band]
    if not band_matches:
        return None, {**none_info, "reason": f"no WSJT-X on {band}"}
    # Prefer instances whose passband actually contains the signal.
    pool = band_matches
    if freq_khz is not None:
        in_window = [s for s in band_matches
                     if WSJTX_AUDIO_MIN_HZ
                     <= round((freq_khz - s["dial_freq_hz"] / 1000.0) * 1000)
                     <= WSJTX_AUDIO_MAX_HZ]
        if in_window:
            pool = in_window
    # A Reply only matches an instance that actually decoded this signal. If we
    # know who decoded it, restrict to them; if that intersection is empty (the
    # decoders that had it have since gone stale), keep the pool best-effort so
    # the caller still routes against a real dial (honest "adjust dial" report).
    if decoded_by:
        decoded_pool = [s for s in pool if s["client_id"] in decoded_by]
        if decoded_pool:
            pool = decoded_pool
    primary_on_band = [s for s in band_matches if _wsjtx_is_primary(s["client_id"])]
    primary_label = (_wsjtx_spotter_label(primary_on_band[0]["client_id"])
                     if primary_on_band else None)
    primaries = [s for s in pool if _wsjtx_is_primary(s["client_id"])]
    if primaries:
        target = max(primaries, key=lambda s: s["ts"])
        return target, {"fell_through": False, "primary_label": primary_label,
                        "target_label": _wsjtx_spotter_label(target["client_id"]),
                        "reason": "primary"}
    target = max(pool, key=lambda s: s["ts"])
    return target, {"fell_through": True, "primary_label": primary_label,
                    "target_label": _wsjtx_spotter_label(target["client_id"]),
                    "reason": ("primary missed this decode"
                               if primary_label else "no primary on band")}


def _wsjtx_primary_state(band: str | None = None, prefer_tx: bool = False) -> dict | None:
    """Pick a live WSJT-X instance for a per-station control action (Halt Tx /
    Enable Tx / preload), honoring the PRIMARY-decoder preference instead of
    'grab the first instance' — the same intent as _wsjtx_reply_target but for
    actions that carry no per-decode match. Optionally scoped to a band (so a
    multi-band multi-instance setup hits the right slice); with prefer_tx, an
    instance that is actually transmitting wins (Halt should stop whoever is
    keying). Returns a state dict copy or None."""
    cutoff = time.time() - WSJTX_STATE_TTL_SEC
    with _wsjtx_state_lock:
        live = [dict(s) for s in _wsjtx_state.values()
                if s["ts"] >= cutoff and s.get("source_addr")]
    if not live:
        return None
    pool = live
    if band:
        on_band = [s for s in live
                   if dxcluster.freq_to_band(s["dial_freq_hz"] / 1000.0) == band]
        if on_band:
            pool = on_band
    if prefer_tx:
        txing = [s for s in pool if s.get("transmitting") or s.get("tx_enabled")]
        if txing:
            return max(txing, key=lambda s: s["ts"])
    primaries = [s for s in pool if _wsjtx_is_primary(s["client_id"])]
    if primaries:
        return max(primaries, key=lambda s: s["ts"])
    return max(pool, key=lambda s: s["ts"])


def _band_from_spot_cache(dx_call: str) -> str:
    """Band of the most-recent cached spot for a call (prefers our own -LOCAL
    decode). Lets per-station TX controls scope to the call's band so a
    multi-band, multi-instance setup targets the right slice."""
    if not dx_call:
        return ""
    target = dx_call.strip().upper()
    best = ""
    with _lock:
        for rec in _cache.values():
            if (rec.get("dx_call", "") or "").upper() != target:
                continue
            b = rec.get("band", "") or ""
            if not b:
                continue
            if (rec.get("source", "") or "").endswith("-LOCAL"):
                return b            # our own decode wins outright
            if not best:
                best = b
    return best


def _wsjtx_status_snapshot() -> dict | None:
    """Compact view of the latest WSJT-X Status, for the live-view header readout:
    what we're sending, whether Tx is armed/keyed, who we're working, the dial."""
    st = _wsjtx_state_get_latest()
    if not st:
        return None
    return {
        "tx_enabled": bool(st.get("tx_enabled")),
        "transmitting": bool(st.get("transmitting")) or (time.time() < _tx_latch.get(st.get("client_id", ""), 0)),
        "tx_message": st.get("tx_message", "") or "",
        "tx_df": st.get("tx_df", 0) or 0,
        "rx_df": st.get("rx_df", 0) or 0,
        "dx_call": st.get("dx_call", "") or "",
        "dx_grid": st.get("dx_grid", "") or "",
        "de_call": st.get("de_call", "") or "",
        "dial_khz": round((st.get("dial_freq_hz", 0) or 0) / 1000.0, 1),
        "mode": st.get("mode", "") or "",
    }


# ── Rolling raw-decode log (per-station QSO threads) ─────────────────────────
# Grayline already ingests every WSJT-X Decode. Here we retain the raw message
# text in a short rolling window so the live-view "explode-down" can show a
# station's recent thread (who they're calling, where they are in a QSO) —
# reconstructed by parsing the FT8 message grammar, no extra WSJT-X hooks.
_recent_decodes_lock = threading.Lock()
_recent_decodes: list = []            # dicts: ts, time_ms, snr, df, rf_khz, band, msg, client_id
RECENT_DECODE_TTL = 360               # keep ~6 min of traffic
RECENT_DECODE_MAX = 600               # hard cap on buffer length
# Longer-retention decode log for the decoder A/B eval (/decoder-eval). Separate
# from _recent_decodes (6-min live view) so the eval has real sample size.
_eval_decodes_lock = threading.Lock()
_eval_decodes: list = []
EVAL_DECODE_TTL = 3600                 # keep ~1 hour for A/B comparison
EVAL_DECODE_MAX = 8000

# ── Decoder-comparison RUN controller (durable + integrity-monitored) ────────
# A comparison is a DEFINED EXPERIMENT: the operator picks which decoders (all on
# the same audio/band) to log, presses start, and every decode from them is
# persisted to SQLite tagged with the run. A watchdog marks any span where a
# participant changed band or went silent as INVALID so it can't skew later
# analysis. No live scoreboard — capture clean data first, analyze later.
import sqlite3
import queue as _pyqueue

_EVAL_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "decoder_eval.db")
_eval_run_lock = threading.Lock()
_eval_run = None                       # active run dict, or None
_eval_write_q = _pyqueue.Queue()
_eval_writer_started = False
EVAL_HEALTH_TTL = 60                    # no Status in this many sec => participant "silent"

def _eval_db_conn():
    c = sqlite3.connect(_EVAL_DB_PATH, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS runs(
        run_id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, stopped REAL,
        band TEXT, participants TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS decodes(
        run_id INTEGER, ts REAL, time_ms INTEGER, slot INTEGER, decoder TEXT,
        band TEXT, freq_khz REAL, msg TEXT, snr INTEGER, dt REAL, df INTEGER,
        valid INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS events(
        run_id INTEGER, ts REAL, participant TEXT, event TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS ix_dec_run ON decodes(run_id)")
    c.commit()
    return c

def _eval_participant_band(label):
    """Band of the decoder with this label, or None if TRULY silent. 'Alive'
    keys on ANY packet (heartbeats too), so a decoder that goes Status-quiet on a
    DEAD BAND — MSHV only Statuses while decoding — isn't misread as dead. Band is
    its last-known Status dial (it hasn't retuned, it's just not decoding)."""
    now = time.time()
    seen = 0.0
    with _wsjtx_last_seen_lock:
        for cid, ts in _wsjtx_last_seen.items():
            if _wsjtx_spotter_label(cid) == label and ts > seen:
                seen = ts
    if now - seen >= EVAL_HEALTH_TTL:
        return None
    dial = 0
    with _wsjtx_state_lock:
        for cid, st in _wsjtx_state.items():
            if _wsjtx_spotter_label(cid) == label:
                dial = st.get("dial_freq_hz", 0) or dial
    return dxcluster.freq_to_band(dial / 1000.0) if dial else None

def _eval_live_decoders():
    """[{label, band, alive}] for every decoder heard recently (from _wsjtx_state)."""
    now = time.time()
    seen = {}
    with _wsjtx_last_seen_lock:
        for cid, ts in _wsjtx_last_seen.items():
            lbl = _wsjtx_spotter_label(cid)
            seen[lbl] = max(seen.get(lbl, 0), ts)
    out = {}
    with _wsjtx_state_lock:
        for cid, st in _wsjtx_state.items():
            lbl = _wsjtx_spotter_label(cid)
            alive = (now - seen.get(lbl, 0)) < EVAL_HEALTH_TTL   # any packet, heartbeats too
            dial = st.get("dial_freq_hz", 0)
            band = dxcluster.freq_to_band(dial / 1000.0) if dial else ""
            if lbl not in out or alive:
                out[lbl] = {"label": lbl, "band": band or "", "alive": alive}
    return sorted(out.values(), key=lambda x: x["label"])

def _eval_integrity_check(conn):
    with _eval_run_lock:
        run = _eval_run
        if not run:
            return
        rid, band = run["id"], run["band"]
        prev = dict(run["health"])
        newh = {}
        for p in run["participants"]:
            pb = _eval_participant_band(p)
            newh[p] = "silent" if pb is None else ("offband" if pb != band else "ok")
        run["health"] = newh
        run["healthy"] = all(v == "ok" for v in newh.values())
        evs = []
        for p in run["participants"]:
            if newh[p] != prev.get(p, "ok"):
                evs.append((rid, time.time(), p, newh[p]))
                run["issues"].append({"ts": time.time(), "participant": p, "state": newh[p]})
    if evs:
        try:
            conn.executemany("INSERT INTO events(run_id,ts,participant,event) VALUES(?,?,?,?)", evs)
            conn.commit()
        except Exception as e:
            log.warning("eval events: %s", e)

def _eval_writer_loop():
    try:
        conn = _eval_db_conn()
    except Exception as e:
        log.warning("eval db open failed: %s", e); return
    last_health = 0.0
    while True:
        rows = []
        try:
            rows.append(_eval_write_q.get(timeout=2.0))
            while True:
                rows.append(_eval_write_q.get_nowait())
        except _pyqueue.Empty:
            pass
        if rows:
            try:
                conn.executemany(
                    "INSERT INTO decodes(run_id,ts,time_ms,slot,decoder,band,freq_khz,"
                    "msg,snr,dt,df,valid) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                conn.commit()
            except Exception as e:
                log.warning("eval writer: %s", e)
        if time.time() - last_health >= 5:
            last_health = time.time()
            _eval_integrity_check(conn)

def _eval_ensure_writer():
    global _eval_writer_started
    if not _eval_writer_started:
        _eval_writer_started = True
        threading.Thread(target=_eval_writer_loop, daemon=True, name="eval-writer").start()

def _eval_run_start(labels):
    global _eval_run
    labels = [l for l in (labels or []) if l]
    if len(labels) < 2:
        return {"ok": False, "error": "select at least two decoders"}
    bands = {l: _eval_participant_band(l) for l in labels}
    band_set = set(b for b in bands.values() if b)
    if len([b for b in bands.values() if b]) < 2:
        return {"ok": False, "error": "at least two selected decoders must be live"}
    if len(band_set) != 1:
        return {"ok": False, "error": "selected decoders are on different bands"}
    band = band_set.pop()
    _eval_ensure_writer()
    try:
        conn = _eval_db_conn()
        cur = conn.execute("INSERT INTO runs(started,stopped,band,participants) VALUES(?,?,?,?)",
                           (time.time(), None, band, json.dumps(labels)))
        conn.commit(); rid = cur.lastrowid; conn.close()
    except Exception as e:
        return {"ok": False, "error": f"db: {e}"}
    with _eval_run_lock:
        _eval_run = {"id": rid, "started": time.time(), "band": band, "participants": labels,
                     "health": {l: "ok" for l in labels}, "healthy": True, "issues": [],
                     "counts": {l: 0 for l in labels}, "logged": 0}
    return {"ok": True, "run_id": rid, "band": band}

def _eval_run_stop():
    global _eval_run
    with _eval_run_lock:
        run = _eval_run
        _eval_run = None
    if not run:
        return {"ok": False, "error": "no active run"}
    try:
        conn = _eval_db_conn()
        conn.execute("UPDATE runs SET stopped=? WHERE run_id=?", (time.time(), run["id"]))
        conn.commit(); conn.close()
    except Exception as e:
        log.warning("eval stop: %s", e)
    return {"ok": True, "run_id": run["id"], "logged": run["logged"]}

def _eval_run_status():
    decs = _eval_live_decoders()
    with _eval_run_lock:
        run = _eval_run
        r = None if not run else {
            "id": run["id"], "started": run["started"], "band": run["band"],
            "participants": run["participants"], "health": dict(run["health"]),
            "healthy": run["healthy"], "logged": run["logged"],
            "counts": dict(run["counts"]), "issues": run["issues"][-25:]}
    return {"decoders": decs, "run": r, "db": os.path.basename(_EVAL_DB_PATH)}

def _eval_run_log(label, band, entry):
    """Decode hook: if a run is active and this decoder is a participant, enqueue
    the decode for durable logging (valid = whether the run is currently healthy)."""
    with _eval_run_lock:
        run = _eval_run
        if not run or label not in run["participants"]:
            return
        rid = run["id"]; valid = 1 if run["healthy"] else 0
        run["counts"][label] = run["counts"].get(label, 0) + 1
        run["logged"] += 1
    tms = entry.get("time_ms") or 0
    _eval_write_q.put((rid, entry.get("ts") or time.time(), tms, round(tms / 15000),
                       label, band, entry.get("rf_khz"), entry.get("msg", ""),
                       entry.get("snr"), entry.get("dt", 0.0), entry.get("df", 0), valid))
_tx_latch: dict = {}                  # client_id -> ts until which we hold transmitting=True
TX_LATCH_SEC = 13                     # FT8 TX is ~12.6s; WSJT-X flags 'transmitting' only briefly,
                                      # so latch it long enough for the 5s poll to reliably catch it

def _record_recent_decode(parsed: dict, rf_khz: float, band: str):
    """Retain a decode's raw message for per-station thread reconstruction. Called
    for EVERY decode (reports/RR73/73 included), before the spottable filter."""
    msg = (parsed.get("message") or "").strip()
    if not msg:
        return
    entry = {
        "ts": time.time(),
        "time_ms": parsed.get("time_ms", 0) or 0,   # ms since 00:00 UTC — the decode's timeslot
        "snr": parsed.get("snr"),
        "dt": parsed.get("delta_time", 0.0) or 0.0,  # DT (audio sync offset, seconds)
        "df": parsed.get("delta_freq", 0) or 0,
        "rf_khz": rf_khz,
        "band": band,
        "msg": msg,
        "client_id": parsed.get("client_id") or "",
    }
    with _recent_decodes_lock:
        _recent_decodes.append(entry)
        cut = entry["ts"] - RECENT_DECODE_TTL
        while _recent_decodes and (_recent_decodes[0]["ts"] < cut
                                   or len(_recent_decodes) > RECENT_DECODE_MAX):
            _recent_decodes.pop(0)
    with _eval_decodes_lock:
        _eval_decodes.append(entry)
        ecut = entry["ts"] - EVAL_DECODE_TTL
        while _eval_decodes and (_eval_decodes[0]["ts"] < ecut
                                 or len(_eval_decodes) > EVAL_DECODE_MAX):
            _eval_decodes.pop(0)
    # Durable comparison-run logging (only when a run is active — cheap fast-path skip).
    if _eval_run is not None:
        _eval_run_log(_wsjtx_spotter_label(entry.get("client_id") or ""), band, entry)


def _maybe_record_my_tx(parsed: dict, prev: dict | None, client_id: str):
    """Record MY outgoing TX message into the thread log so it shows interleaved
    (marked mine → red) in the station thread — WSJT-X never decodes its own TX.
    Records once per transmission: on the not-transmitting→transmitting edge, or
    when the sent text changes mid-transmit."""
    if not parsed.get("transmitting"):
        return
    txmsg = (parsed.get("tx_message", "") or "").strip()
    if not txmsg:
        return
    prev_tx = bool(prev and prev.get("transmitting"))
    prev_msg = (prev.get("tx_message", "").strip() if prev else "")
    if prev_tx and txmsg == prev_msg:
        return   # same ongoing transmission — already logged
    dial_khz = (parsed.get("dial_freq_hz", 0) or 0) / 1000.0
    band = dxcluster.freq_to_band(dial_khz) if dial_khz else ""
    _record_recent_decode({
        "message": txmsg,
        "time_ms": int((time.time() % 86400) * 1000),   # current UTC timeslot, for interleaving
        "snr": None,
        "delta_time": 0.0,
        "delta_freq": parsed.get("tx_df", 0) or 0,
        "client_id": client_id or "",
    }, dial_khz, band)
    _tx_latch[client_id] = time.time() + TX_LATCH_SEC   # hold 'transmitting' true for the poll


def _infer_qso_state(call_u: str, involved: list) -> tuple[str, str]:
    """Infer where `call_u` is in a QSO from the most recent message it sent.
    Returns (state_key, human_detail). state_key is a CSS-friendly slug."""
    # Most recent message where call_u is the TRANSMITTER (2nd token), else any.
    tx_msgs = []
    for d in involved:
        parts = d["msg"].split()
        up = [p.upper() for p in parts]
        if up and up[0] == "CQ":
            # CQ [PREFIX] <call> — transmitter is the call after CQ/prefix
            idx = 2 if (len(up) >= 2 and up[1] in _CQ_PREFIX_WORDS) else 1
            if len(up) > idx and up[idx] == call_u:
                tx_msgs.append((d, parts, up, "cq"))
        elif len(up) >= 2 and up[1] == call_u:
            tx_msgs.append((d, parts, up, "directed"))
    if not tx_msgs:
        return "heard", "Heard on band"
    d, parts, up, kind = tx_msgs[-1]
    if kind == "cq":
        return "cq", "Calling CQ"
    callee = up[0]
    token = up[2] if len(up) >= 3 else ""
    who = callee if callee != "CQ" else ""
    if token in ("RR73", "RRR", "73"):
        return "finishing", f"Wrapping up with {who} ({token})".strip()
    if token.startswith("R") and token[1:].lstrip("+-").isdigit():
        return "roger", f"Working {who} — sent {token}".strip()
    if len(parts) >= 3 and _is_grid(parts[2]):
        return "answering", f"Answering {who} (grid)".strip()
    if token.lstrip("+-").isdigit():
        return "report", f"Working {who} — sent report {token}".strip()
    return "working", (f"Working {who}".strip() or "In a QSO")


def _station_thread(call: str, limit: int = 10) -> dict:
    """Recent decode thread + inferred QSO state for a callsign, for the
    live-view explode-down. `thread` is chronological (oldest→newest)."""
    call_u = (call or "").strip().upper()
    if not call_u:
        return {"call": call, "thread": [], "state": "", "detail": ""}
    cutoff = time.time() - RECENT_DECODE_TTL
    with _recent_decodes_lock:
        snap = [d for d in _recent_decodes if d["ts"] >= cutoff]
    involved = [d for d in snap if call_u in d["msg"].upper().split()]
    involved.sort(key=lambda d: (d["time_ms"], d["ts"]))
    state, detail = _infer_qso_state(call_u, involved)
    me = (CALLSIGN or "").upper()
    now = time.time()

    # Operating instance for THIS station: the decoder we're actively working it
    # on (its Status dx_call == target), else the most-recently-transmitting one.
    op_cid = None
    with _wsjtx_state_lock:
        for cid, st in _wsjtx_state.items():
            if now - st.get("ts", 0) < WSJTX_STATE_TTL_SEC and (st.get("dx_call") or "").upper() == call_u:
                op_cid = cid
                break
    if op_cid is None and _tx_latch:
        cid, exp = max(_tx_latch.items(), key=lambda kv: kv[1])
        if exp > now - 120:
            op_cid = cid
    op_label = _wsjtx_spotter_label(op_cid) if op_cid else None

    # Same-band decoder roster (who's live on a band right now), for the "missed"
    # set — a decoder on another band didn't "miss" a decode it can't hear.
    _roster_cache = {}
    def _roster(band):
        if band in _roster_cache:
            return _roster_cache[band]
        r = set()
        with _wsjtx_state_lock:
            for cid, st in _wsjtx_state.items():
                if now - st.get("ts", 0) >= WSJTX_STATE_TTL_SEC:
                    continue
                dial = st.get("dial_freq_hz", 0)
                if dial and dxcluster.freq_to_band(dial / 1000.0) == band:
                    r.add(_wsjtx_spotter_label(cid))
        _roster_cache[band] = r
        return r

    # Merge decodes across all feeding receivers: one row per (slot, band, msg),
    # tagged with which receivers heard it and which same-band ones missed it.
    groups = {}
    for d in involved:
        cmsg, _ap, _hh = _canon_decode_msg(d["msg"])
        slot = round((d.get("time_ms") or 0) / 15000)
        band = d.get("band") or (dxcluster.freq_to_band(d.get("rf_khz") or 0) or "")
        key = (slot, band, cmsg)
        g = groups.get(key)
        if g is None:
            g = {"d": d, "band": band, "time_ms": d.get("time_ms") or 0,
                 "ts": d["ts"], "heard": {}}
            groups[key] = g
        rx = _wsjtx_spotter_label(d.get("client_id") or "")
        s = d.get("snr")
        if rx not in g["heard"] or (s is not None and (g["heard"][rx] is None or s > g["heard"][rx])):
            g["heard"][rx] = s

    thread = []
    for g in sorted(groups.values(), key=lambda x: (x["time_ms"], x["ts"]))[-limit:]:
        d = g["d"]
        msg = d["msg"]
        up = msg.upper().split()
        # transmitter: 2nd token for directed msgs; the CQ-call for a CQ
        if up and up[0] == "CQ":
            idx = 2 if (len(up) >= 2 and up[1] in _CQ_PREFIX_WORDS) else 1
            txr = up[idx] if len(up) > idx else ""
        else:
            txr = up[1] if len(up) >= 2 else ""
        tms = g["time_ms"]
        if tms:
            hh, rem = divmod(tms // 1000, 3600); mm, ss = divmod(rem, 60)
            hms = "%02d:%02d:%02d" % (hh % 24, mm, ss)
        else:
            hms = time.strftime("%H:%M:%S", time.gmtime(g["ts"]))
        heard = g["heard"]
        missed = sorted(_roster(g["band"]) - set(heard.keys()))
        # Advance cue: the target sent something directed at ME, my operating
        # instance did NOT decode it, but another receiver did → go advance WSJT-X.
        directed_to_me = (len(up) >= 2 and up[0] == me and up[1] == call_u)
        flag_advance = bool(op_label and op_label not in heard and directed_to_me)
        best = None
        for s in heard.values():
            if s is not None and (best is None or s > best):
                best = s
        thread.append({
            "hms": hms, "snr": best, "dt": d.get("dt", 0.0),
            "df": d["df"], "msg": msg, "mine": bool(me and txr == me),
            "heard": [{"rx": r, "snr": heard[r]} for r in sorted(heard)],
            "missed": missed,
            "op_heard": (op_label in heard) if op_label else None,
            "flag_advance": flag_advance,
        })
    return {"call": call_u, "thread": thread, "state": state, "detail": detail,
            "operating": op_label}


# ── Decoder / receiver A/B evaluation (/decoder-eval) ────────────────────────
# Compare what different decoders (or the same decoder on different receivers)
# pull from the SAME band, using Grayline's own decode stream — data instead of
# folklore. Two confounders are normalized for MATCHING but retained for
# SEGMENTING, because a naive "unique decode" count misreads them as sensitivity:
#   - AP (a-priori) decodes carry a trailing 'aN' marker. AP pulls a decode below
#     threshold using KNOWN calls (yours / who you're working) -> biased to your
#     own QSO, NOT raw sensitivity. Stripped for matching; counted separately.
#   - Hashed calls '<CALL>' resolve from each decoder's recent-call table and can
#     differ or be wrong -> matched with the hash slot wildcarded, flagged apart.
# Only the RAW bucket (no aN, no hash) answers "is one decoder actually deafer".
_AP_MARK_RE = re.compile(r'^[aA]\d+$')
_HASH_TOK_RE = re.compile(r'^<.*>$')

def _canon_decode_msg(msg: str):
    """(canonical_msg, had_ap, had_hash) for cross-decoder matching."""
    toks = (msg or "").upper().split()
    had_ap = False
    # Strip trailing decoder annotations: AP-type marker (aN) and the '?'
    # low-confidence flag (WSJT-X-Improved) — either/both, in any trailing order.
    while toks and (_AP_MARK_RE.match(toks[-1]) or toks[-1] == "?"):
        if toks[-1] != "?":
            had_ap = True
        toks.pop()
    had_hash = False
    out = []
    for t in toks:
        if _HASH_TOK_RE.match(t):
            had_hash = True
            out.append("<#>")
        else:
            out.append(t)
    return " ".join(out), had_ap, had_hash

# ── False-decode screen ─────────────────────────────────────────────────────
# Aggressive decoders (deep threshold + AP) occasionally emit LDPC garbage: a
# hallucinated message that passes CRC but was never transmitted. Counting those
# as "catches" rewards the noisier decoder and — worse — can flag a phantom as a
# NEEDED slot. A cheap grammar screen kills the obvious ones ('CALL CALL 599 1895'
# RTTY-shaped exchanges, non-message noise); corroboration (call seen in >1 slot)
# handles the plausible-but-deep one-shots.
_CALLSIGN_RE = re.compile(r'^(?:[A-Z0-9]{1,3}/)?[A-Z0-9]{0,2}[0-9][A-Z]{1,4}(?:/[A-Z0-9]{1,3})?$')
_GRID4_RE = re.compile(r'^[A-R]{2}[0-9]{2}$')
_REPORT_RE = re.compile(r'^R?[+-][0-9]{2}$')
_FT8_TERM = {"RRR", "RR73", "73"}

def _is_ft8_call(t: str) -> bool:
    return (t.startswith("<") and t.endswith(">")) or bool(_CALLSIGN_RE.match(t))

def _ft8_plausible(msg: str) -> bool:
    """True if msg fits a standard FT8 grammar (CQ / exchange / terminator) with
    well-formed callsigns — a cheap false-decode screen. Free-text/telemetry is
    rare and conservatively treated as NOT plausible."""
    t = (msg or "").upper().split()
    while t and (_AP_MARK_RE.match(t[-1]) or t[-1] == "?"):
        t.pop()
    if not t:
        return False
    if t[0] == "CQ":
        rest = t[1:]
        if rest and rest[0] in _CQ_PREFIX_WORDS:
            rest = rest[1:]
        if not rest or not _is_ft8_call(rest[0]):
            return False
        if len(rest) == 1:
            return True
        return len(rest) == 2 and bool(_GRID4_RE.match(rest[1]))
    if len(t) >= 2 and _is_ft8_call(t[0]) and _is_ft8_call(t[1]):
        if len(t) == 2:
            return True
        if len(t) == 3:
            x = t[2]
            return bool(_GRID4_RE.match(x) or _REPORT_RE.match(x) or x in _FT8_TERM)
    return False

def _eval_needed(call: str, band: str) -> bool:
    """Best-effort: is this DX a NEW DXCC on this band (a needed slot)?"""
    if not call or not _worked or not _cty:
        return False
    try:
        e = _cty.lookup(call)
        if not e or not e.dxcc:
            return False
        return _worked.entity_band_status(str(e.dxcc), e.entity or "", band) == "new"
    except Exception:
        return False

def _decoder_eval(window_sec: int = 1800, exclude=None) -> dict:
    """Pairwise A/B comparison of every decoder feeding Grayline, over the last
    window_sec, from _eval_decodes. Segments uniques into raw / AP / hash and
    flags needed (new DXCC-slot) raw catches."""
    now = time.time()
    cutoff = now - window_sec
    with _eval_decodes_lock:
        snap = [d for d in _eval_decodes if d.get("ts", 0) >= cutoff]
    from collections import defaultdict
    exclude = set(exclude or [])
    totals = defaultdict(int)
    dec_bands = defaultdict(set)
    call_slots = defaultdict(set)   # call -> {slots seen in} (corroboration)
    sig = {}
    for d in snap:
        cid = d.get("client_id") or "?"
        raw = (d.get("msg") or "").strip()
        if not raw:
            continue
        canon, had_ap, had_hash = _canon_decode_msg(raw)
        if not canon:
            continue
        totals[cid] += 1
        # Round to the nearest 15 s FT8 slot, not floor — decoders report time_ms
        # with sub-second jitter around the boundary, and floor() would bucket a
        # boundary decode one slot off, manufacturing a false "unique". (FT8 15 s;
        # FT4/other periods refined later — both sides are FT8 today.)
        slot = round((d.get("time_ms") or 0) / 15000)
        band = d.get("band") or (dxcluster.freq_to_band(d.get("rf_khz") or 0) or "")
        dec_bands[cid].add(band)
        key = (slot, band, canon)
        rec = sig.get(key)
        if rec is None:
            call, _grid = parse_ft8_message(raw)
            rec = {"who": {}, "call": call or "", "band": band, "msg": canon}
            sig[key] = rec
        if rec["call"]:
            call_slots[rec["call"].upper()].add(slot)
        w = rec["who"].get(cid)
        snr = d.get("snr")
        if w is None:
            rec["who"][cid] = {"snr": snr, "ap": had_ap, "hash": had_hash}
        else:
            if snr is not None and (w["snr"] is None or snr > w["snr"]):
                w["snr"] = snr
            w["ap"] = w["ap"] or had_ap
            w["hash"] = w["hash"] or had_hash
    clients = [c for c in sorted(totals, key=lambda c: -totals[c])
               if _wsjtx_spotter_label(c) not in exclude]
    pairs = []
    for i in range(len(clients)):
        for j in range(i + 1, len(clients)):
            A, B = clients[i], clients[j]
            shared = dec_bands[A] & dec_bands[B]
            if not shared:
                continue   # different bands — not comparable (e.g. 6m vs 17m)
            both = onlyA = onlyB = 0
            rawA = rawB = apA = apB = hashA = hashB = needA = needB = 0
            suspA = suspB = 0
            uniques = []
            for rec in sig.values():
                if rec["band"] not in shared:
                    continue
                w = rec["who"]
                ha, hb = A in w, B in w
                if not (ha or hb):
                    continue
                if ha and hb:
                    both += 1
                    continue
                side, cid = (A, "a") if ha else (B, "b")
                f = w[side]
                if f["ap"]:
                    apA += 1 if ha else 0
                    apB += 0 if ha else 1
                elif f["hash"]:
                    hashA += 1 if ha else 0
                    hashB += 0 if ha else 1
                else:
                    # False-decode screen: a grammar-invalid message, or a deep
                    # one-shot the rest of the band never corroborated, is likely
                    # LDPC garbage — keep it out of the scoreboard, and NEVER let a
                    # phantom set NEEDED (that would fire a false scream alert).
                    call_u2 = (rec["call"] or "").upper()
                    corrob = len(call_slots.get(call_u2, ())) >= 2
                    snr_v = f["snr"]
                    suspect = (not _ft8_plausible(rec["msg"])) or (
                        snr_v is not None and snr_v <= -23 and not corrob)
                    nd = (not suspect) and bool(_eval_needed(rec["call"], rec["band"]))
                    if ha:
                        if suspect:
                            suspA += 1
                        else:
                            rawA += 1
                            needA += 1 if nd else 0
                    else:
                        if suspect:
                            suspB += 1
                        else:
                            rawB += 1
                            needB += 1 if nd else 0
                    uniques.append({"by": _wsjtx_spotter_label(side), "msg": rec["msg"],
                                    "snr": snr_v, "band": rec["band"], "needed": nd,
                                    "suspect": suspect})
                if ha:
                    onlyA += 1
                else:
                    onlyB += 1
            tot = both + onlyA + onlyB
            raw_tot = both + rawA + rawB
            uniques.sort(key=lambda u: (u.get("suspect", False), not u["needed"],
                                        (u["snr"] if u["snr"] is not None else 99)))
            pairs.append({
                "a": _wsjtx_spotter_label(A), "b": _wsjtx_spotter_label(B),
                "bands": sorted(shared),
                "both": both, "only_a": onlyA, "only_b": onlyB,
                "agree_pct": round(100.0 * both / tot, 1) if tot else 0.0,
                "raw_agree_pct": round(100.0 * both / raw_tot, 1) if raw_tot else 0.0,
                "raw_only_a": rawA, "raw_only_b": rawB,
                "ap_only_a": apA, "ap_only_b": apB,
                "hash_only_a": hashA, "hash_only_b": hashB,
                "need_only_a": needA, "need_only_b": needB,
                "susp_only_a": suspA, "susp_only_b": suspB,
                "uniques": uniques[:50],
            })
    return {
        "window_sec": window_sec,
        "generated": time.strftime("%H:%M:%SZ", time.gmtime(now)),
        "signals": len(sig),
        "decoders": [{"label": _wsjtx_spotter_label(c), "decodes": totals[c],
                      "bands": sorted(dec_bands[c]),
                      "excluded": _wsjtx_spotter_label(c) in exclude}
                     for c in sorted(totals, key=lambda c: -totals[c])],
        "pairs": pairs,
    }


# ── Clear-TX-frequency picker ───────────────────────────────────────────────
# Grayline sees every WSJT-X decode's audio offset, so it holds the whole
# waterfall as data. On operator request, pick the clearest slot to call on and
# push it to WSJT-X's Tx offset via the session helper (grayline_txhelper.ps1 on
# the workstation). Human-in-the-loop only — never fired autonomously.
_decode_offsets_lock = threading.Lock()
_decode_offsets: list = []            # (offset_hz, snr, width_hz, ts), last ~30 s
DECODE_OFFSET_TTL = 30
CLEAR_TX_MIN_HZ = 300
# Upper bound for the Clear-TX pick. Default 2800 Hz keeps the whole TX signal inside a
# standard ~2.7-2.8 kHz radio filter (not everyone has a 3 kHz roofing/DSP filter). A
# narrower-filter station can tighten it via config (clear_tx_max_hz).
CLEAR_TX_MAX_HZ = int(CONFIG.get("clear_tx_max_hz", 2800))

def _record_decode_offset(offset, snr, glyph):
    """Log a decode's occupied audio slot. Called for EVERY decode, spottable or
    not — any signal occupies the waterfall."""
    if not offset:
        return
    width = 90 if glyph == "+" else 50   # FT4 ~90 Hz wide, FT8 ~50 Hz
    now = time.time()
    with _decode_offsets_lock:
        _decode_offsets.append((int(offset), snr if snr is not None else -30, width, now))
        cut = now - DECODE_OFFSET_TTL
        while _decode_offsets and _decode_offsets[0][3] < cut:
            _decode_offsets.pop(0)

def _pick_clear_tx_freq():
    """Clearest TX audio slot from the last ~30 s of decodes: the widest empty gap
    in the passband, or (band full) the weakest-SNR occupant to co-exist on.
    Returns (hz, info_dict)."""
    now = time.time()
    with _decode_offsets_lock:
        recent = [(o, s, w) for (o, s, w, ts) in _decode_offsets if now - ts <= DECODE_OFFSET_TTL]
    if not recent:
        return (CLEAR_TX_MIN_HZ + CLEAR_TX_MAX_HZ) // 2, {"reason": "band empty", "signals": 0}
    occ = []
    for o, s, w in recent:
        lo = max(CLEAR_TX_MIN_HZ, o - w // 2); hi = min(CLEAR_TX_MAX_HZ, o + w // 2)
        if lo < hi:
            occ.append((lo, hi))
    occ.sort()
    merged = []
    for lo, hi in occ:
        if merged and lo <= merged[-1][1] + 10:          # +10 Hz guard between signals
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    gaps = []; prev = CLEAR_TX_MIN_HZ
    for lo, hi in merged:
        if lo - prev > 0:
            gaps.append((prev, lo))
        prev = max(prev, hi)
    if CLEAR_TX_MAX_HZ - prev > 0:
        gaps.append((prev, CLEAR_TX_MAX_HZ))
    good = [(a, b) for (a, b) in gaps if b - a >= 70]     # room for our ~60 Hz signal
    if good:
        a, b = max(good, key=lambda g: g[1] - g[0])
        return (a + b) // 2, {"reason": "clear gap", "gap": [a, b], "signals": len(recent)}
    # Co-exist on the quietest neighbor — but only one inside the filter (co-existing on a
    # signal above the cap would put us outside our own passband). Clamp for safety.
    in_band = [r for r in recent if CLEAR_TX_MIN_HZ <= r[0] <= CLEAR_TX_MAX_HZ]
    weakest = min(in_band or recent, key=lambda r: r[1])
    hz = max(CLEAR_TX_MIN_HZ, min(CLEAR_TX_MAX_HZ, int(weakest[0])))
    return hz, {"reason": "coexist on weakest", "snr": weakest[1], "signals": len(recent)}

def _send_txhelper(cmd):
    """Send a line command to grayline_txhelper.ps1 on the workstation; (ok, response)."""
    host = CONFIG.get("txhelper_host", "")
    if not host:
        return False, "txhelper_host not configured"
    import socket
    try:
        with socket.create_connection((host, int(CONFIG.get("txhelper_port", 2299))), timeout=4) as s:
            s.sendall((cmd + " " + CONFIG.get("txhelper_token", "") + "\n").encode())
            resp = s.recv(256).decode(errors="replace").strip()
        return resp.startswith("OK"), resp
    except Exception as e:
        return False, f"txhelper unreachable: {e}"


def _ingest_wsjtx_decode(parsed: dict, source_addr: tuple):
    """Convert a WSJT-X Decode message into a DXSpot and feed it into add_spot()
    with cluster_name='WSJTX-LOCAL' so source-precedence dedup gives our local
    decodes priority over external cluster duplicates of the same signal.
    """
    client_id = parsed.get("client_id") or "WSJTX"
    state = None
    with _wsjtx_state_lock:
        state = _wsjtx_state.get(client_id)
    if state is None:
        # No Status received yet for this client_id — we don't know the dial freq,
        # so we can't compute the RF frequency. Skip until first Status arrives.
        return
    dial_hz = state.get("dial_freq_hz", 0)
    if not dial_hz:
        return

    delta_freq = parsed.get("delta_freq", 0) or 0
    rf_hz = dial_hz + delta_freq
    freq_khz = rf_hz / 1000.0

    # Feed the clear-TX-frequency picker: every decode's audio slot, spottable or not.
    _record_decode_offset(delta_freq, parsed.get("snr"), parsed.get("mode", ""))
    # Retain the raw message for per-station QSO threads (reports/RR73 included).
    _record_recent_decode(parsed, freq_khz, dxcluster.freq_to_band(freq_khz))

    message = parsed.get("message", "") or ""
    # Peer-group activity: capture the peer's TX regardless of whether it's a
    # "spottable" signal (a peer sending "TO PEER R-15" isn't a spot, but it IS
    # what they're working). Runs before the spottable-call filter below.
    _update_peer_activity(message, freq_khz, parsed.get("snr"), parsed.get("mode", ""))
    call, grid = parse_ft8_message(message)
    if not call:
        return  # message format we don't recognize as a spottable signal

    # Filter our own transmissions if WSJT-X loops them back as decodes.
    de_call = (state.get("de_call") or "").upper()
    if de_call and call.upper() == de_call:
        return

    # "Calling me": a directed message whose CALLEE (the FIRST token) is my own
    # callsign — i.e. some station is transmitting toward ME this cycle (saw me
    # working someone and clicked me to start a QSO, or is replying to my CQ).
    # These should jump out and bypass the roster's band/mode/wanted/radius
    # filters, since the whole point is "don't miss someone trying to work me."
    mp = message.strip().split()
    calling_me = bool(len(mp) >= 2 and mp[0].upper() == CALLSIGN.upper()
                      and _looks_like_call(mp[1]))

    # WSJT-X mode glyph → printable mode. ~ = FT8, + = FT4. Any OTHER glyph (Q65,
    # MSK144, JT65, …) falls back to the instance's Status mode (full name) rather
    # than being mislabeled "FT8" — fixes Q65 decodes from a slice showing as FT8.
    glyph = parsed.get("mode", "") or ""
    mode_str = {"~": "FT8", "+": "FT4"}.get(glyph) or (state.get("mode") or "").upper() or "FT8"

    spot = dxcluster.DXSpot(
        spotter=_wsjtx_spotter_label(client_id),  # 'SliceA' from 'WSJT-X - SliceA'
        freq_khz=freq_khz,
        dx_call=call,
        comment=message[:60],
        time_utc=time.strftime("%H%M", time.gmtime()),
        mode=mode_str,
        snr=parsed.get("snr"),
        grid=grid,
        audio_offset=delta_freq,
    )
    add_spot(spot, "WSJTX-LOCAL", calling_me=calling_me)

    # Stash WSJT-X-specific fields needed to construct a Reply that matches
    # the original decode in WSJT-X's recent-decode list. Reply matching
    # uses time_ms and delta_time as lookup keys (not just tolerance), so
    # current_time_ms() at click time wouldn't match — we need to replay
    # the same time the decode reported.
    cache_key = _spot_dedup_key(dxcluster.freq_to_band(freq_khz), mode_str, freq_khz, call)
    with _lock:
        cached = _cache.get(cache_key)
        if cached and cached.get("source") == "WSJTX-LOCAL":
            rec = {
                "time_ms": parsed.get("time_ms", 0) or 0,
                "delta_time": parsed.get("delta_time", 0.0) or 0.0,
                "delta_freq": delta_freq,
                "snr": parsed.get("snr"),
                "glyph": parsed.get("mode", "~") or "~",
            }
            # Per-instance Reply keys: which instances decoded THIS signal, each
            # with its own time/dt/df. A Reply only matches the recent-decode
            # list of an instance that actually decoded it, so the click-to-tune
            # target must come from this set (see _wsjtx_reply_target).
            by = cached.get("wsjtx_by")
            if not isinstance(by, dict):
                by = {}
            by[client_id] = rec
            cached["wsjtx_by"] = by
            # Flat keys kept as a generic last-decoder-wins fallback for paths
            # with no per-instance record (external/synthetic spots).
            cached["wsjtx_time_ms"] = rec["time_ms"]
            cached["wsjtx_delta_time"] = rec["delta_time"]
            cached["wsjtx_glyph"] = rec["glyph"]


DXCC_CHALLENGE_BANDS = ("160m", "80m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m")
DXCC_VHF_BANDS = ("2m", "1.25m", "70cm", "33cm", "23cm", "13cm", "9cm", "6cm", "3cm", "1.25cm")
# Five-Band DXCC / Five-Band WAS use exactly the five classic HF bands —
# NOT 160/30/17/12/6. Both awards require the per-band target confirmed on
# each of these five (100 entities for 5BDXCC, 50 states for 5BWAS).
FIVE_BAND_BANDS = ("80m", "40m", "20m", "15m", "10m")
DXCC_HONOR_ROLL_TOTAL = 340   # current ARRL DXCC entity count (changes over time)
VUCC_BANDS = ("6m", "2m", "1.25m", "70cm", "33cm", "23cm", "13cm", "9cm", "6cm", "3cm", "1.25cm")
WAS_TARGET = 50
WAJA_TARGET = 47   # JARL Worked All Japan prefectures
WAZ_TARGET = 40
WPX_TARGET = 400   # CQ WPX Award (Mixed) basic level


# CQ WPX prefix designators that DON'T count as a prefix on their own (treated
# as droppable suffixes): portable/mobile/QRP etc.
_WPX_SUFFIX = {"P", "M", "MM", "AM", "A", "E", "J", "QRP", "R", "B", "LH", "N", "T", "Y"}


def _wpx_prefix(call: str) -> str:
    """CQ WPX prefix for a callsign. Handles the common case (letters/numerals
    up to and including the last digit) plus portable designators per the WPX
    rules: a portable region-digit (W3GRF/4 -> W4), a portable prefix
    (KH6XX/W0 -> W0, N8BJQ/KP2 -> KP2), and a no-digit portable prefix
    (PA/N8BJQ -> PA0). Non-counting suffixes (/P, /M, /QRP, bare letters) are
    dropped. Exotic interior-subdivision designators aren't special-cased —
    fine for a worked-prefix tally, where the vast majority of calls are plain."""
    call = (call or "").strip().upper()
    if not call:
        return ""
    parts = [p for p in call.split("/") if p]
    # drop trailing non-counting suffix designators (/P, /M, /QRP, single letters)
    while len(parts) > 1 and (parts[-1] in _WPX_SUFFIX
                              or (len(parts[-1]) == 1 and parts[-1].isalpha())):
        parts.pop()
    if len(parts) >= 2:
        a, b = parts[0], parts[1]
        desig, base = (a, b) if len(a) <= len(b) else (b, a)   # shorter = designator
        if desig.isdigit():                       # region change: home letters + new digit
            m = re.match(r"([A-Z]+)", base)
            return (m.group(1) if m else base[:1]) + desig[-1]
        if re.search(r"\d", desig):               # designator carries a digit
            return re.match(r".*\d", desig).group(0)
        return desig + "0"                         # no-digit designator -> append 0
    m = re.search(r".*\d", parts[0])               # plain call: through the last digit
    return m.group(0) if m else parts[0] + "0"


# Live "re-work this for the confirmation" map, rebuilt each _build_ffma_chase pass.
# grids: grid4 -> 'dead'|'ghost' (worked-but-unconfirmed FFMA grids that need a fresh
# QSO, not just patience); calls: op -> tier (for gridless live spots). HOT/WARM are
# omitted on purpose — those self-confirm, no nag. Read-only at spot-serialize time.
_FFMA_REWORK: dict = {"grids": {}, "callgrid": {}}


def _ffma_conf_tier(recs) -> str:
    """Confirmation prognosis for an UNCONFIRMED FFMA grid, from its 6m QSO recs
    [(qso_date 'YYYYMMDD', time_on, call, confirmed), ...]:
      hot   - recent (<=90d) with a still-live LoTW path (an op who has NOT uploaded
              a batch past our QSO yet) -> just wait, likely self-confirms
      warm  - same, 90d-1yr, fading
      ghost - silent: op isn't a LoTW user, or the only live path is >1yr quiet ->
              a re-work (or their LoTW conversion) is the realistic path
      dead  - every op has UPLOADED to LoTW *after* our QSO and we're STILL unconfirmed
              => provably not in their log; a fresh clean QSO is the ONLY path.
    Fred's taxonomy (2026-06-30): dead = 'they hit upload and I wasn't in the batch.'"""
    today = datetime.date.today()
    most_recent = None
    alive = dead = ghost = 0
    for qd, _t, call, _cf in recs:
        try:
            qdate = datetime.date(int(qd[:4]), int(qd[4:6]), int(qd[6:8]))
        except Exception:
            continue
        if most_recent is None or qdate > most_recent:
            most_recent = qdate
        lu = lotw_activity.last_upload(call) if call else None
        if lu:
            try:
                ludate = datetime.date.fromisoformat(lu)
            except Exception:
                ludate = None
            if ludate and ludate > qdate:
                dead += 1            # uploaded since our QSO, still unconfirmed
            else:
                alive = 1            # LoTW user who hasn't uploaded past our QSO yet
        else:
            ghost += 1               # not a LoTW user
    if most_recent is None:
        return "ghost"
    age = (today - most_recent).days
    if alive:
        return "hot" if age <= 90 else ("warm" if age <= 365 else "ghost")
    if dead and not ghost:
        return "dead"
    return "ghost"


def _ffma_call_tier(call, recs):
    """Per-OP confirmation prognosis for ONE call's QSOs into a grid (recs are this
    call's (qso_date,time_on,call,confirmed) tuples). Returns (tier, up) where up is
    the op's last LoTW-upload date when tier=='dead' (the evidence), else None. Same
    hot/warm/ghost/dead meaning as the grid-level classifier but scoped to a single
    op — so a re-worked grid can show several ops with DIFFERENT status."""
    today = datetime.date.today()
    most_recent = None
    for qd, _t, _c, _cf in recs:
        try:
            qdate = datetime.date(int(qd[:4]), int(qd[4:6]), int(qd[6:8]))
        except Exception:
            continue
        if most_recent is None or qdate > most_recent:
            most_recent = qdate
    if most_recent is None:
        return ("ghost", None)
    lu = lotw_activity.last_upload(call) if call else None
    if not lu:
        return ("ghost", None)              # not a LoTW user
    try:
        ludate = datetime.date.fromisoformat(lu)
    except Exception:
        ludate = None
    if ludate and ludate > most_recent:
        return ("dead", lu)                 # uploaded after our QSO, still unconfirmed
    age = (today - most_recent).days
    return ("hot" if age <= 90 else ("warm" if age <= 365 else "ghost"), None)


def _ffma_rework_tier(band: str, grid: str, call: str):
    """Live re-work flag for a 6m spot, keyed by (CALL, GRID) so a rover's status is
    grid-SPECIFIC — K8JH can be a 'dead' re-work in DN75 yet a brand-new grid in DN64:
      - you've worked THIS op in THIS grid, unconfirmed -> that contact's own tier
        ('dead' = uploaded without you / 'ghost' = not on LoTW or silent)
      - else a fresh op in a grid you've worked-but-can't-confirm -> 'need': a new path
        to land the grid (NOT a ghost — judge the op by their own LoTW badge)
    Gridless spots return None (can't place them; avoids cross-grid rover false-flags).
    Pure read of the map built in _build_ffma_chase."""
    if band != "6m":
        return None
    g4 = (grid or "")[:4].upper()
    if not g4:
        return None
    cg = _FFMA_REWORK["callgrid"].get(((call or "").upper(), g4))
    if cg:                                  # worked THIS op in THIS grid -> their own status
        return cg
    if g4 in _FFMA_REWORK["grids"]:         # fresh op in a grid you need a re-work in
        return "need"
    return None


def _build_ffma_chase(grid_qsos: dict) -> dict:
    """FFMA chase intel for the dedicated FFMA tab, all derived LIVE from the
    6m FFMA QSO detail so entries self-clear as confirmations arrive:
      - pending: worked-but-unconfirmed grids + who-to-nudge (multi-op grids
        confirm easier; flagged). Sorted rarest-first, then most recent.
      - recent_atno: the grid whose first-ever 6m QSO is the most recent
        (your latest All-Time-New-One), with confirm status.
      - rares_worked: rare/uncommon-tier grids already in the log (the
        trophies — the ones usually only a rover/portable puts on the air).
    """
    def tier_of(g):
        info = _FFMA_RARITY.get(g) or {}
        return (info.get("tier", "common"), float(info.get("pct_needed", 0.0)),
                int(info.get("leaders_needing", 0)))

    pending, rares, atno_list = [], [], []
    _FFMA_REWORK["grids"].clear()
    _FFMA_REWORK["callgrid"].clear()
    for g, recs in grid_qsos.items():
        confirmed = any(r[3] for r in recs)
        tier, pct, leaders = tier_of(g)
        fd, ft = min((r[0], r[1]) for r in recs)   # first-ever QSO for this grid
        first_call = sorted(recs)[0][2]            # the call that opened the grid
        if not confirmed:
            # Per-OP status: a grid can hold ops with DIFFERENT prognoses (esp. after
            # a re-work adds a fresh HOT QSO beside an old DEAD one). Group this grid's
            # QSOs by call and classify each op on its own, most-recent op first.
            by_call: dict[str, list] = {}
            for r in recs:
                if r[2]:
                    by_call.setdefault(r[2], []).append(r)
            calls = []
            for c in sorted(by_call, key=lambda cc: max(r[0] for r in by_call[cc]), reverse=True):
                cct, cup = _ffma_call_tier(c, by_call[c])
                calls.append({"call": c, "tier": cct, "up": cup})
            ct = _ffma_conf_tier(recs)             # grid overall (best op) -> row tint + order
            ld = max(r[0] for r in recs)           # LAST worked (most-recent QSO) — the freshest attempt, consistent w/ the recency tier (fd stays first-worked for the ATNO panel)
            pending.append({"grid": g, "date": ld, "calls": calls,
                            "multi_op": len(calls) > 1, "tier": tier, "pct": pct,
                            "conf_tier": ct})
            _FFMA_REWORK["grids"][g] = ct          # ANY unconfirmed grid -> flag FRESH ops as 'need' (a backup
                                                   # path). Even with a HOT pending op, keep surfacing new ops
                                                   # until the grid is ACTUALLY confirmed — a fresh op may
                                                   # confirm faster than a flaky pending path (e.g. an RRR guy
                                                   # who may never upload). "See the grid, work the grid."
            for c in calls:                        # per-(call,GRID) flags — a rover's status is grid-SPECIFIC.
                if c["tier"] in ("dead", "ghost"): # NOTE: HOT/WARM ops stay unflagged (blue) — don't nag to
                    _FFMA_REWORK["callgrid"][(c["call"], g)] = c["tier"]  # re-work an op that's self-confirming
        if tier in ("rare", "uncommon"):
            rep = sorted([r for r in recs if r[3]] or recs)[0]   # prefer a confirmed QSO
            rares.append({"grid": g, "tier": tier, "pct": pct, "leaders": leaders,
                          "confirmed": confirmed, "call": rep[2], "date": rep[0]})
        atno_list.append({"grid": g, "date": fd, "time": ft, "call": first_call,
                          "confirmed": confirmed, "tier": tier, "pct": pct})

    # Action-sorted: DEAD (re-work-only) and GHOST (re-work/card) on top, then WARM,
    # then HOT (self-confirming — leave alone); within a tier, rarest then newest.
    _ct_pri = {"dead": 0, "ghost": 1, "warm": 2, "hot": 3}
    pending.sort(key=lambda p: (_ct_pri.get(p.get("conf_tier"), 9),
                                -(p.get("pct") or 0.0), -int(p.get("date") or 0)))
    rares.sort(key=lambda r: (-r["pct"], r["grid"]))                  # rarest first
    atno_list.sort(key=lambda a: (a["date"], a["time"]), reverse=True)  # newest grids first
    recent_atnos = atno_list[:5]
    return {"pending": pending, "rares_worked": rares,
            "recent_atno": recent_atnos[0] if recent_atnos else None,  # back-comat
            "recent_atnos": recent_atnos}


def _build_grid_discrepancies() -> dict:
    """Grid-award QSOs where YOUR logged grid != the grid LoTW actually credited.
    Rover/portable mismatches (the op's TQSL station location left on home), a
    gridless LoTW upload, or your own mis-log — each silently costs FFMA/VUCC
    credit (Grayline now counts only LoTW's grid, matching the award/Gridzilla).
    6m+ only (grid matters there) and terrestrial only; matched by
    (call, band, qso_date) against the authoritative LoTW download. This view
    doesn't exist in Gridzilla — it's the actionable "who needs to re-upload" list."""
    if not _worked:
        return {"count": 0, "items": []}
    try:
        lotw_recs = worked_state._parse_adif_qsos(worked_state._LOTW_ADIF_PATH)
    except Exception as e:
        log.warning("grid-discrepancy: LoTW ADIF unavailable (%s)", e)
        return {"count": 0, "items": []}
    lotw_grid = {}
    for r in lotw_recs:
        key = ((r.get("call") or "").upper(),
               (r.get("band") or "").lower(),
               r.get("qso_date", ""))
        lotw_grid[key] = (r.get("grid") or "").upper()[:4]
    items, seen = [], set()
    for q in _worked.qsos:
        band = (q.get("band") or "").lower()
        if band not in VUCC_BANDS:
            continue
        if (q.get("prop_mode") or "").upper() == "SAT":
            continue
        logged = (q.get("grid") or "").upper()[:4]
        if not logged:
            continue
        call = (q.get("call") or "").upper()
        date = q.get("qso_date", "")
        credited = lotw_grid.get((call, band, date))
        if credited is None or credited == logged:
            continue   # QSO isn't LoTW-confirmed, or the grids agree — no issue
        dk = (call, band, date, logged)
        if dk in seen:
            continue
        seen.add(dk)
        # Does this actually cost an award? The advertised grid affects an award
        # only if YOU don't already have it confirmed via some other QSO — i.e.
        # the mismatch is the sole reason that grid isn't in the bank.
        # Only surface discrepancies that actually COST a grid — i.e. you don't
        # already hold the advertised grid another way. No point flagging a
        # mismatch on a grid that's confirmed elsewhere.
        if (logged, band) in _worked.confirmed_grid_band:
            continue
        rar = _FFMA_RARITY.get(logged) or {}
        items.append({
            "band": band, "call": call, "date": date,
            "logged": logged, "credited": credited or None,
            "ffma": band == "6m" and logged in _FFMA_GRID_SET,
            "tier": rar.get("tier"),            # FFMA grid rarity (None for non-FFMA grids)
            "pct": rar.get("pct_needed"),       # % of FFMA leaders still needing it
            "kind": "no_grid" if not credited else "mismatch",
        })
    # Rarest first — the worth-an-email ones on top; common grids sink.
    items.sort(key=lambda x: (-(x["pct"] or 0), not x["ffma"], x["band"], x["call"], x["date"]))
    return {"count": len(items), "items": items}


def _wae_key(e):
    """WAE country key for a cty.dat entity. The five WAE split entities
    (cty.dat '*' prefix — Sicily, Shetland, Bear Island, European Turkey,
    Vienna Intl Ctr) share a DXCC id with their parent, so they key by prefix;
    every other WAE country keys by its DXCC id."""
    if e is None:
        return None
    return e.prefix if e.prefix.startswith("*") else e.dxcc


_WAE_ENTITIES_CACHE = None


def _wae_entity_keys() -> dict:
    """WAE country key -> name, built from cty.dat continent==EU entities.
    Validated exact-match (73 entities, zero diff) against DARC's official
    Worked All Europe Country List, so this is the governing-body set, not a
    continent approximation that happens to be close."""
    global _WAE_ENTITIES_CACHE
    if _WAE_ENTITIES_CACHE is None and _cty:   # don't cache empty before cty loads
        out: dict = {}
        for store in (_cty._prefixes, _cty._entities):
            for e in store.values():
                if e.continent == "EU":
                    out.setdefault(_wae_key(e), e.entity)
        _WAE_ENTITIES_CACHE = out
    return _WAE_ENTITIES_CACHE or {}


def _build_scores_payload() -> dict:
    """ARRL-default award rollup. Per the per-band-scope memory rule, this
    surfaces only ARRL-tracked awards by default (DXCC variants, Challenge,
    WAS, WAZ, VUCC). Personal goals via user extension is a future feature."""
    if not _worked:
        return {"error": "worked_state not loaded"}

    # DXCC by mode class — confirmed entities (set of DXCC IDs). DXCC-ID
    # keyed (not country-name) so QRZ/cty.dat label drift can't double-count.
    # Mixed = any mode class. Includes a small "Other" bucket (digital voice,
    # etc. classified as Other) but ARRL only awards the four named variants.
    dxcc_w = {"Mixed": set(_worked.worked_dxcc), "CW": set(), "Phone": set(), "Digital": set()}
    dxcc_c = {"Mixed": set(_worked.confirmed_dxcc), "CW": set(), "Phone": set(), "Digital": set()}
    for (d, cls) in _worked.worked_dxcc_modeclass:
        if cls in dxcc_w:
            dxcc_w[cls].add(d)
    for (d, cls) in _worked.confirmed_dxcc_modeclass:
        if cls in dxcc_c:
            dxcc_c[cls].add(d)
    dxcc = {
        cls: {"worked": len(dxcc_w[cls]), "confirmed": len(dxcc_c[cls])}
        for cls in ("Mixed", "CW", "Phone", "Digital")
    }
    # Satellite is a fifth DXCC variant ARRL recognizes (PROP_MODE=SAT).
    dxcc["Satellite"] = {
        "worked": len(_worked.worked_dxcc_satellite),
        "confirmed": len(_worked.confirmed_dxcc_satellite),
    }

    # DXCC Challenge — sum of confirmed (dxcc_id, band) slots on the 10
    # Challenge bands (160-6m). Bands above 6m do NOT count toward Challenge.
    # Computed AFTER dxcc_by_band below so it pulls from the same per-band
    # counts (band_w / band_c).

    # Per-band DXCC entity counts. Count from the worked-state (dxcc_id, band)
    # sets — the SAME mirror-merged sets that drive the spot panel's band-slot
    # coloring — so the scores panel agrees with the spots AND with LoTW's
    # authoritative per-band totals.
    #
    # The previous path recomputed from self.qsos with QRZ flags only (missing
    # the LoTW-mirror merge → under-counted by every LoTW-confirmed-but-QRZ-
    # unsynced QSO) and applied a satellite exclusion. But LoTW credits a
    # satellite-band-tagged QSO ON that band — its per-band totals include them
    # — so the exclusion made us disagree with the authoritative ledger. Using
    # the sets matches LoTW exactly (verified against the live DXCC account) and
    # keeps the scores panel consistent with the spot coloring.
    band_w: dict[str, set[str]] = {}
    band_c: dict[str, set[str]] = {}
    for (d, b) in _worked.worked_dxcc_band:
        band_w.setdefault(b, set()).add(d)
    for (d, b) in _worked.confirmed_dxcc_band:
        band_c.setdefault(b, set()).add(d)
    dxcc_by_band: dict[str, dict] = {}
    for b in DXCC_CHALLENGE_BANDS:
        dxcc_by_band[b] = {"worked": len(band_w.get(b, set())),
                           "confirmed": len(band_c.get(b, set()))}
    for b in DXCC_VHF_BANDS:
        w = len(band_w.get(b, set()))
        c = len(band_c.get(b, set()))
        if w or c:
            dxcc_by_band[b] = {"worked": w, "confirmed": c}

    # Derive Challenge from the per-band counts so it agrees with the per-band
    # rows above and with LoTW's Challenge total.
    challenge_worked = sum(dxcc_by_band[b]["worked"] for b in DXCC_CHALLENGE_BANDS)
    challenge_confirmed = sum(dxcc_by_band[b]["confirmed"] for b in DXCC_CHALLENGE_BANDS)

    # FFMA + per-band VUCC — terrestrial only (PROP_MODE != SAT). Same
    # rationale as DXCC by band: satellite QSOs frequently carry an HF/VHF
    # band tag (uplink), and ARRL counts them under Satellite VUCC, not the
    # per-band award. Computed from the deduped qsos list so backfilled
    # prop_mode is honored.
    ffma_target = len(_FFMA_GRID_SET) or 488
    vucc_band_w: dict[str, set[str]] = {}
    vucc_band_c: dict[str, set[str]] = {}
    ffma_worked_set: set[str] = set()
    ffma_confirmed_set: set[str] = set()
    # Per-grid 6m FFMA QSO detail, for the chase panel (pending list / ATNO /
    # rares worked). grid4 -> list of (qso_date, time_on, call, confirmed, exch_grid)
    ffma_grid_qsos: dict[str, list] = {}
    for q in _worked.qsos:
        pm = (q.get("prop_mode") or "").strip().upper()
        if pm == "SAT":
            continue
        b = (q.get("band") or "").strip().lower()
        g = (q.get("grid") or "").strip().upper()[:4]
        if not b or not g:
            continue
        # Grid-award confirmation is LoTW-authoritative AND grid-specific. LoTW
        # credits the grid on its OWN confirmation record, which can differ from
        # the grid you logged on rover/portable mismatches (e.g. a rover whose
        # TQSL station location was left set to home — the QSO confirms, but at
        # the wrong grid). worked_state.confirmed_grid_band holds the LoTW grids
        # (QRZ/eQSL flags are stripped at ingest), so a logged grid counts as
        # confirmed only when LoTW actually confirmed THAT grid. This is what
        # makes FFMA/VUCC match LoTW (= what Gridzilla's direct LoTW sync shows).
        confirmed = (g, b) in _worked.confirmed_grid_band
        if b in VUCC_BANDS:
            vucc_band_w.setdefault(b, set()).add(g)
            if confirmed:
                vucc_band_c.setdefault(b, set()).add(g)
        if b == "6m" and g in _FFMA_GRID_SET:
            ffma_worked_set.add(g)
            if confirmed:
                ffma_confirmed_set.add(g)
            ffma_grid_qsos.setdefault(g, []).append((
                q.get("qso_date", ""), (q.get("time_on") or "").zfill(6),
                (q.get("call") or "").strip().upper(), confirmed))

    # The loop above keys ffma_grid_qsos on each QSO's GRIDSQUARE (for the chase
    # panel). But the worked/confirmed COUNTS derive from the authoritative
    # grid_band sets, which also credit VUCC_GRIDS multi-grid rover confirmations
    # — so a grid confirmed only via VUCC_GRIDS (a different GRIDSQUARE) isn't
    # missed here, and /api/scores matches /api/ffma_map (which reads the same
    # sets). Fixes the scores-vs-map split Mitch N8XS reported 2026-07-06.
    ffma_worked_set = {g for (g, b) in _worked.worked_grid_band
                       if b == "6m" and g in _FFMA_GRID_SET}
    ffma_confirmed_set = {g for (g, b) in _worked.confirmed_grid_band
                          if b == "6m" and g in _FFMA_GRID_SET}
    vucc_band_w = {}
    vucc_band_c = {}
    for _b in VUCC_BANDS:
        _w = {g for (g, bb) in _worked.worked_grid_band if bb == _b}
        _c = {g for (g, bb) in _worked.confirmed_grid_band if bb == _b}
        if _w:
            vucc_band_w[_b] = _w
        if _c:
            vucc_band_c[_b] = _c

    ffma_chase = _build_ffma_chase(ffma_grid_qsos)

    # CQ WPX — unique worked prefixes (Mixed). Own pass: WPX counts every QSO
    # (grid not required), so it can't piggyback the grid-gated FFMA/VUCC loop.
    wpx_worked: set[str] = set()
    wpx_confirmed: set[str] = set()
    for q in _worked.qsos:
        px = _wpx_prefix(q.get("call"))
        if not px:
            continue
        wpx_worked.add(px)
        if ((q.get("lotw_qsl_rcvd") or "").upper() in ("Y", "V")
                or (q.get("qsl_rcvd") or "").upper() in ("Y", "V")
                or (q.get("eqsl_qsl_rcvd") or "").upper() in ("Y", "V")):
            wpx_confirmed.add(px)

    # WAE (Worked All Europe, DARC) — worked/confirmed WAE countries + per band.
    # Resolves dxcc=False so the WAE split entities (Sicily, Shetland, ...) count
    # separately from their DXCC parent.
    wae_keys = _wae_entity_keys()
    wae_target = len(wae_keys) or 73
    wae_worked: set = set()
    wae_confirmed: set = set()
    wae_conf_by_band: dict[str, set] = {}
    if _cty:
        for q in _worked.qsos:
            k = _wae_key(_cty.lookup(q.get("call") or "", dxcc=False))
            if k is None or k not in wae_keys:
                continue
            wae_worked.add(k)
            if ((q.get("lotw_qsl_rcvd") or "").upper() in ("Y", "V")
                    or (q.get("qsl_rcvd") or "").upper() in ("Y", "V")
                    or (q.get("eqsl_qsl_rcvd") or "").upper() in ("Y", "V")):
                wae_confirmed.add(k)
                b = (q.get("band") or "").strip().lower()
                if b:
                    wae_conf_by_band.setdefault(b, set()).add(k)
    wae_by_band_detail = {}
    for b, ks in wae_conf_by_band.items():
        missing = sorted(name for k, name in wae_keys.items() if k not in ks)
        wae_by_band_detail[b] = {"confirmed": len(ks),
                                 "missing": missing if len(missing) <= 10 else []}
    # overall (Mixed) chase lists — the actionable cut
    wae_missing = sorted(name for k, name in wae_keys.items() if k not in wae_confirmed)
    wae_unworked = sorted(name for k, name in wae_keys.items() if k not in wae_worked)

    # WAS-by-band: confirmed states per band + the missing-state list, so the UI
    # can surface single-band WAS endorsements (e.g. 160m / 6m WAS) and show
    # exactly which states remain. 5BWAS uses the 5 contest bands separately.
    was_states_by_band: dict[str, set] = {}
    for (_st, b) in _worked.confirmed_state_band:
        if _st in _US_STATES_50:
            was_states_by_band.setdefault(b, set()).add(_st)
    was_by_band = {b: len(s) for b, s in was_states_by_band.items()}
    was_by_band_detail = {
        b: {"confirmed": len(s), "missing": sorted(_US_STATES_50 - s)}
        for b, s in was_states_by_band.items()
    }

    # VUCC — confirmed grid count per VHF/UHF band, terrestrial only
    # (computed above into vucc_band_c with the SAT filter applied).
    vucc: dict[str, int] = {b: len(vucc_band_c.get(b, set())) for b in VUCC_BANDS
                             if vucc_band_c.get(b)}

    # Five-Band DXCC — 100 confirmed entities on EACH of the five classic bands.
    # Reuses band_c (confirmed dxcc_id per band) so it agrees with DXCC-by-band.
    five_dxcc_by_band = {b: len(band_c.get(b, set())) for b in FIVE_BAND_BANDS}
    five_dxcc_complete = sum(1 for b in FIVE_BAND_BANDS if five_dxcc_by_band[b] >= 100)

    # N-Band DXCC — 5BDXCC is the BASE award (the five classic bands); each
    # additional band at 100 confirmed is an ENDORSEMENT on it, so the milestone
    # shorthand is "NBDXCC" where N = total bands at 100. Classic + the 3 WARC
    # bands = 8BDXCC; + 160m + 6m = 10BDXCC. The level is only meaningful once
    # 5BDXCC itself is earned (all five classic bands), since the WARC/etc. bands
    # are endorsements ON 5BDXCC, not standalone here.
    _band_order = list(DXCC_CHALLENGE_BANDS) + list(DXCC_VHF_BANDS)
    nb_dxcc_bands = sorted(
        (b for b, d in dxcc_by_band.items() if d["confirmed"] >= 100),
        key=lambda b: _band_order.index(b) if b in _band_order else 99,
    )
    nb_dxcc_has_base = five_dxcc_complete == 5
    nb_dxcc_level = len(nb_dxcc_bands) if nb_dxcc_has_base else 0
    # Bands still short of 100 on the Challenge bands — the path to the next level.
    nb_dxcc_short = {b: dxcc_by_band[b]["confirmed"]
                     for b in DXCC_CHALLENGE_BANDS
                     if dxcc_by_band[b]["confirmed"] < 100}

    # Five-Band WAS — 50 confirmed states on EACH of the five classic bands.
    state_band_c: dict[str, set[str]] = {}
    for (_st, _b) in _worked.confirmed_state_band:
        state_band_c.setdefault(_b, set()).add(_st)
    five_was_by_band = {b: len(state_band_c.get(b, set())) for b in FIVE_BAND_BANDS}
    five_was_complete = sum(1 for b in FIVE_BAND_BANDS if five_was_by_band[b] >= 50)

    # DXCC Honor Roll — standing off confirmed Mixed entities. Honor Roll =
    # within 9 of the current total (>= TOTAL-9); #1 = all TOTAL. NOTE: this
    # counts every confirmed entity incl. any deleted ones, so it can read a
    # touch high vs ARRL's strict current-entity Honor Roll — informational.
    honor_confirmed = len(dxcc_c["Mixed"])

    # WAS by mode (per-mode WAS endorsements) — ARRL-eligible confirmations
    # (LoTW or card, no eQSL), keyed by (state, modeclass).
    was_by_mode = {}
    for _cls in ("CW", "Phone", "Digital"):
        was_by_mode[_cls] = {
            "worked": len({s for (s, c) in _worked.worked_state_modeclass if c == _cls}),
            "confirmed": len({s for (s, c) in _worked.confirmed_state_modeclass if c == _cls}),
        }

    # Triple Play — earn WAS three times: all 50 states on CW, on Phone, AND on
    # Digital, LoTW-confirmed ONLY (no paper, no eQSL). It's three sub-awards
    # (the three "legs"), so progress is naturally legs-complete out of 3, with
    # each leg's LoTW state count for detail.
    tp_legs = {cls: len({s for (s, c) in _worked.lotw_state_modeclass if c == cls})
               for cls in ("CW", "Phone", "Digital")}
    triple_play = {
        "legs": tp_legs,                                              # {"CW": 48, ...} LoTW state counts
        "legs_complete": sum(1 for n in tp_legs.values() if n >= 50),  # X of 3
        "target_legs": 3,
        "per_leg_target": 50,
    }

    # WAC — Worked All Continents (6). Continent derived from the canonical
    # entity via cty.dat.
    wac = {
        "worked": len(_worked.worked_continents),
        "confirmed": len(_worked.confirmed_continents),
        "target": 6,
        "continents": sorted(_worked.confirmed_continents),
    }

    # Contacts by year × mode-class — for the Scores bar chart. Pure-stdlib walk
    # over the deduped QSO list; no new deps and no external charting/Python
    # packages (rendered client-side as a vanilla CSS bar). mode_class() is our
    # own GT2-ported classifier, already imported.
    _ym: dict[str, dict[str, int]] = {}
    for q in _worked.qsos:
        d = q.get("qso_date") or ""
        if len(d) < 4 or not d[:4].isdigit():
            continue
        cls = mode_class(q.get("mode") or "")
        if cls not in ("CW", "Phone", "Digital"):
            cls = "Other"
        _ym.setdefault(d[:4], {"CW": 0, "Phone": 0, "Digital": 0, "Other": 0})[cls] += 1
    qso_by_year_mode = {yr: _ym[yr] for yr in sorted(_ym)}

    # Last-5 DXCC ATNOs (All-Time-New-Ones): the 5 most-recently first-worked
    # DXCC entities. Keyed by DXCC id; the ATNO QSO = earliest contact with that
    # entity in the log. Recent ATNOs are reliable (their QSO is in the log);
    # deep-past ATNO dates depend on log completeness. Pure stdlib.
    _first_dxcc: dict = {}
    for q in _worked.qsos:
        d = q.get("dxcc")
        if not d:
            continue
        k = (q.get("qso_date") or "", q.get("time_on") or "")
        cur = _first_dxcc.get(d)
        if cur is None or k < cur[0]:
            _first_dxcc[d] = (k, q)
    last5_atno = [
        {"date": r.get("qso_date", ""), "country": r.get("country", ""),
         "call": r.get("call", ""), "band": r.get("band", ""), "mode": r.get("mode", "")}
        for (_k, r) in sorted(_first_dxcc.values(), key=lambda x: x[0], reverse=True)[:5]
    ]

    # Most Wanted progress — every ranked entity, worked/confirmed per band + mode,
    # from the number-keyed worked-state (your complete QRZ + LoTW history). Rank
    # order, rarest first. Pairs with the Club Log rarity list already loaded.
    _wb = _worked.worked_dxcc_band; _cb = _worked.confirmed_dxcc_band
    _wm = _worked.worked_dxcc_modeclass; _cm = _worked.confirmed_dxcc_modeclass
    _sc = getattr(_worked, "slot_calls", {})  # (dxcc,band) -> {calls worked there}
    def _slot(w, c):
        return "confirmed" if c else ("worked" if w else "new")
    rare_progress = []
    oqrs_claimable = []   # rares with a matched, not-yet-confirmed slot (do OQRS)
    oqrs_suspect = []     # rares logged on a band that is NOT in the DX's log (verify)
    for _num, _rank in sorted(_DXCC_RARITY.items(), key=lambda kv: kv[1]):
        bands = {}
        claim, suspect = [], []
        for b in DXCC_CHALLENGE_BANDS:
            if (_num, b) in _cb:
                bands[b] = "confirmed"
            elif (_num, b) in _wb:
                here = _sc.get((_num, b), set())  # calls you actually worked on this slot
                if (_num, b) in _MATCHED_SLOTS:
                    bands[b] = "claimable"; claim.append({"band": b, "call": _MATCHED_SLOTS[(_num, b)]})
                elif here & _MATCHED_CALLS:
                    # The exact station you logged here is in Club Log's match set on
                    # some other band, but not this slot -> genuine "they don't have me
                    # on this band." A different op of the same entity does NOT count.
                    bands[b] = "suspect"
                    suspect.append({"band": b, "calls": sorted(here & _MATCHED_CALLS)})
                else:
                    bands[b] = "worked"
            else:
                bands[b] = "new"
        modes = {m: _slot((_num, m) in _wm, (_num, m) in _cm) for m in ("CW", "Phone", "Digital")}
        nm = _DXCC_NAME.get(_num, _num)
        rare_progress.append({
            "rank": _rank, "dxcc": _num, "name": nm, "bands": bands, "modes": modes,
            "worked": any(s != "new" for s in bands.values()),
            "confirmed": any(s == "confirmed" for s in bands.values()),
        })
        if claim:
            oqrs_claimable.append({"rank": _rank, "dxcc": _num, "name": nm, "slots": claim})
        if suspect:
            oqrs_suspect.append({"rank": _rank, "dxcc": _num, "name": nm, "slots": suspect})

    # M0OXO OQRS — entities whose M0OXO-managed logs hold your call (separate
    # confirmation channel from Club Log). Entity-level only; new-entity hits
    # (worked but confirmed nowhere) float to the top — those are the prizes.
    m0oxo = []
    if _cty and _M0OXO_CALLS:
        groups: dict = {}
        for c in _M0OXO_CALLS:
            e = _cty.lookup(c)
            if not e:
                continue
            num = str(e.dxcc)
            groups.setdefault(num, {"name": _DXCC_NAME.get(num, e.entity), "calls": []})["calls"].append(c)
        for num, g in groups.items():
            conf_ent = num in _worked.confirmed_dxcc
            open_slots = sorted({b for (d, b) in _wb if d == num} - {b for (d, b) in _cb if d == num})
            # new = entity unconfirmed (the real prize); partial = entity confirmed
            # but some worked bands aren't; done = fully confirmed (no action). Being
            # in an M0OXO log says nothing about needing M0OXO — most go to LoTW free.
            status = "new" if not conf_ent else ("partial" if open_slots else "done")
            m0oxo.append({
                "dxcc": num, "name": g["name"],
                "rank": _DXCC_RARITY.get(num, 9999),
                "calls": sorted(g["calls"]),
                "new_entity": not conf_ent, "status": status, "open_slots": open_slots,
            })
        _ord = {"new": 0, "partial": 1, "done": 2}
        m0oxo.sort(key=lambda x: (_ord[x["status"]], x["rank"]))

    return {
        "as_of": time.time(),
        "qso_by_year_mode": qso_by_year_mode,
        "last5_atno": last5_atno,
        "rare_progress": rare_progress,
        "oqrs_claimable": oqrs_claimable,
        "oqrs_suspect": oqrs_suspect,
        "m0oxo": m0oxo,
        "totals": {
            "qsos": _worked.qso_count,
            "unique_calls": _worked.unique_calls_count,
            "confirmed_qsos": _worked.confirmed_qso_count,
        },
        "dxcc": dxcc,
        "challenge": {
            "worked": challenge_worked,
            "confirmed": challenge_confirmed,
            "bands": list(DXCC_CHALLENGE_BANDS),
        },
        "was": {
            "worked": len(_worked.worked_states),
            "confirmed": len(_worked.confirmed_states),
            "target": WAS_TARGET,
            "by_band": was_by_band,
            "by_band_detail": was_by_band_detail,
        },
        "waja": {
            "worked": len(_worked.worked_prefectures),
            "confirmed": len(_worked.confirmed_prefectures),
            "target": WAJA_TARGET,
            "worked_codes": sorted(_worked.worked_prefectures),
            "confirmed_codes": sorted(_worked.confirmed_prefectures),
        },
        "waz": {
            "worked": len(_worked.worked_cq_zones),
            "confirmed": len(_worked.confirmed_cq_zones),
            "target": WAZ_TARGET,
        },
        "wpx": {
            "worked": len(wpx_worked),
            "confirmed": len(wpx_confirmed),
            "target": WPX_TARGET,
        },
        "wae": {
            "worked": len(wae_worked),
            "confirmed": len(wae_confirmed),
            "target": wae_target,
            "by_band_detail": wae_by_band_detail,
            "missing": wae_missing,      # WAE countries not yet confirmed (Mixed)
            "unworked": wae_unworked,    # not even worked — the true needs
        },
        "vucc": vucc,
        "vucc_satellite": {
            "worked": len(_worked.worked_satellite_grids),
            "confirmed": len(_worked.confirmed_satellite_grids),
            "target": 100,
        },
        "ffma": {
            "worked": len(ffma_worked_set),
            "confirmed": len(ffma_confirmed_set),
            "target": ffma_target,
        },
        "ffma_chase": ffma_chase,
        "recent_confirmations": _build_recent_confirmations(),
        "grid_discrepancies": _build_grid_discrepancies(),
        "five_band_dxcc": {
            "by_band": five_dxcc_by_band,
            "bands_complete": five_dxcc_complete,
            "target_bands": len(FIVE_BAND_BANDS),
            "per_band_target": 100,
        },
        "nb_dxcc": {
            "level": nb_dxcc_level,          # 8 -> "8BDXCC"; 0 until 5BDXCC base earned
            "has_base": nb_dxcc_has_base,
            "bands": nb_dxcc_bands,
            "short": nb_dxcc_short,          # {160m: 70, 6m: 28} — path to next level
        },
        "five_band_was": {
            "by_band": five_was_by_band,
            "bands_complete": five_was_complete,
            "target_bands": len(FIVE_BAND_BANDS),
            "per_band_target": 50,
        },
        "honor_roll": {
            "confirmed": honor_confirmed,
            "honor_roll_at": DXCC_HONOR_ROLL_TOTAL - 9,
            "number_one_at": DXCC_HONOR_ROLL_TOTAL,
        },
        "was_by_mode": was_by_mode,
        "triple_play": triple_play,
        "wac": wac,
        "dxcc_by_band": dxcc_by_band,
    }


# Bumped every time worked-state-derived fields are re-evaluated (a QSO logged,
# LoTW/QRZ pull, N1MM/SDC mutation). Surfaced in /spots.json so the 5s spot poll
# can tell the scorecard to re-fetch /api/scores immediately — keeps the FFMA /
# award panels in lockstep with the liveview instead of lagging the 5-min timer.
_WORKED_REV = 0


def _refresh_cache_worked_status():
    """Re-evaluate worked-state-derived fields on every cached spot. Called
    after a fresh QSO is logged so the spot panel reflects the new worked /
    confirmed status immediately, not after the QRZ → ADIF → reload roundtrip.
    Cheap: at most MAX_SPOTS=5000 entries, each lookup is O(1)."""
    if not _worked:
        return
    global _WORKED_REV
    _WORKED_REV += 1
    with _lock:
        for s in _cache.values():
            s["call_status"] = _worked.call_band_status(s["dx_call"], s["band"])
            country = s.get("country", "")
            band = s["band"]
            mode = s.get("mode") or ""
            modeclass = s.get("modeclass") or (mode_class(mode) if mode else "")
            if country:
                s["dxcc_band_status"] = _worked.entity_band_status(s.get("dxcc", ""), country, band)
                if mode:
                    s["dxcc_band_mode_status"] = _worked.country_band_mode_status(country, band, mode)
                if modeclass:
                    s["dxcc_band_modeclass_status"] = _worked.country_band_modeclass_status(country, band, modeclass)
                    # entity-level (any band) — the ARRL mode DXCC grain
                    s["dxcc_modeclass_status"] = _worked.country_modeclass_status(country, modeclass)
            grid = s.get("grid", "")
            if grid:
                s["grid_band_status"] = _worked.grid_band_status(grid, band)
            s["ffma_tier"] = _ffma_rework_tier(band, grid, s["dx_call"])
            if s.get("waja_pref"):
                s["waja_status"] = _worked.prefecture_status(s["waja_pref"])
            if _cty:
                s["marathon"] = _marathon_status(dxmarathon.entity_id(s["dx_call"], _cty),
                                                 dxmarathon.zone(s["dx_call"], _cty))
                s["wae_status"], s["wae_name"] = _wae_spot_status(s["dx_call"])


def _build_adif_record(parsed: dict, country: str = "", dxcc: str = "", band: str = "") -> str:
    """Build a single ADIF record string from a parsed QSO Logged message.
    Returns the record text (one line, ending with `<EOR>`). No newline.
    Used both for appending to the local log file AND for uploading to QRZ /
    ClubLog / eQSL — keeps a single source of truth for the field set."""
    fields = []
    def add(tag: str, val):
        if val is None:
            return
        s = str(val).strip()
        if not s:
            return
        fields.append(f"<{tag}:{len(s)}>{s}")

    add("CALL", parsed.get("dx_call"))
    add("BAND", band)
    add("MODE", parsed.get("mode"))
    freq_hz = parsed.get("freq_hz", 0) or 0
    if freq_hz:
        add("FREQ", f"{freq_hz/1e6:.6f}")
    add("QSO_DATE", parsed.get("date_on"))
    add("TIME_ON", parsed.get("time_on"))
    add("QSO_DATE_OFF", parsed.get("date_off"))
    add("TIME_OFF", parsed.get("time_off"))
    add("RST_SENT", parsed.get("report_sent"))
    add("RST_RCVD", parsed.get("report_rcvd"))
    add("TX_PWR", parsed.get("tx_power"))
    add("STATION_CALLSIGN", parsed.get("my_call"))
    add("OPERATOR", parsed.get("operator_call"))
    add("MY_GRIDSQUARE", parsed.get("my_grid"))
    add("GRIDSQUARE", parsed.get("dx_grid"))
    add("NAME", parsed.get("name"))
    add("COMMENT", parsed.get("comments"))
    if country:
        add("COUNTRY", country)
    if dxcc:
        add("DXCC", dxcc)
    add("PROP_MODE", parsed.get("adif_prop_mode"))
    add("APP_N1MM_ID", parsed.get("app_n1mm_id"))

    return " ".join(fields) + " <EOR>"


def _append_to_qso_log_adif(adif_record: str):
    """Append the given ADIF record to the local log file. Creates the file
    with an ADIF header on first write."""
    try:
        if not QSO_LOG_PATH.exists():
            with open(QSO_LOG_PATH, "w") as f:
                f.write("Grayline real-time WSJT-X QSO log\n")
                f.write("<ADIF_VER:5>3.1.4 <PROGRAMID:8>Grayline <EOH>\n")
        with open(QSO_LOG_PATH, "a") as f:
            f.write(adif_record + "\n")
    except Exception as e:
        log.warning("Failed to append to QSO log %s: %s", QSO_LOG_PATH, e)


def _adif_field(record: str, tag: str) -> str:
    """Extract one field's value from a single ADIF record line. '' if absent."""
    m = re.search(rf"<{re.escape(tag)}:(\d+)(?::[^>]*)?>", record, re.I)
    if not m:
        return ""
    start = m.end()
    return record[start:start + int(m.group(1))]


_RECENT_CONF_CACHE: dict = {"mtime": None, "data": []}


_ALL_CONF_CACHE = {"mtime": 0.0, "data": []}


def _build_all_confirmations() -> list:
    """ALL-band LoTW confirmations, newest-confirmed-first (by APP_LOTW_RXQSL).
    Each flagged new_dxcc (first-ever confirm for that entity, any band),
    new_band (first confirm for that entity on THAT band = a new Challenge slot),
    and new_grid (first confirm for that grid). Feeds the log-search 'Recent
    confirmations' filter. Parsed from lotw_qsl.adi, cached on its mtime."""
    path = LOGBOOK_PATH.parent / "lotw_qsl.adi"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    if _ALL_CONF_CACHE["mtime"] == mtime:
        return _ALL_CONF_CACHE["data"]
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    recs = []
    first_dxcc: dict = {}     # country        -> earliest confirm ms (new-entity moment)
    first_band: dict = {}     # (country,band) -> earliest confirm ms (new-band-slot moment)
    first_grid: dict = {}     # grid4          -> earliest confirm ms (new-grid moment)
    for rec in re.split(r"(?i)<eor>", txt):
        rx = (_adif_field(rec, "app_lotw_rxqsl") or _adif_field(rec, "qslrdate")).strip()
        if not rx:
            continue
        try:
            dt = datetime.datetime.strptime(rx[:19], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        ms = int(dt.timestamp() * 1000)
        country = (_adif_field(rec, "country") or "").strip()
        band = (_adif_field(rec, "band") or "").strip().lower()
        g4 = (_adif_field(rec, "gridsquare") or "")[:4].upper()
        recs.append({
            "ts": ms, "confirm_date": rx[:10],
            "call": (_adif_field(rec, "call") or "").strip().upper(),
            "band": band, "mode": (_adif_field(rec, "mode") or "").strip().upper(),
            "grid": g4, "country": country,
            "state": (_adif_field(rec, "state") or "").strip().upper(),
            "qso_date": (_adif_field(rec, "qso_date") or "").strip(),
        })
        if country and (country not in first_dxcc or ms < first_dxcc[country]):
            first_dxcc[country] = ms
        bk = (country, band)
        if country and (bk not in first_band or ms < first_band[bk]):
            first_band[bk] = ms
        if g4 and (g4 not in first_grid or ms < first_grid[g4]):
            first_grid[g4] = ms
    recs.sort(key=lambda r: r["ts"], reverse=True)
    for r in recs:
        r["new_dxcc"] = bool(r["country"]) and first_dxcc.get(r["country"]) == r["ts"]
        r["new_band"] = bool(r["country"]) and first_band.get((r["country"], r["band"])) == r["ts"]
        r["new_grid"] = bool(r["grid"]) and first_grid.get(r["grid"]) == r["ts"]
    _ALL_CONF_CACHE["mtime"] = mtime
    _ALL_CONF_CACHE["data"] = recs
    return recs


def _build_recent_confirmations(limit: int = 12) -> list:
    """The most recent 6 m LoTW confirmations (ordered by APP_LOTW_RXQSL), each
    flagged new_grid / new_dxcc — i.e. whether THIS confirmation is the FIRST
    one for that grid / entity on six. Feeds the FFMA tab's 'Latest
    confirmations' strip so the greens announce themselves.

    Parsed straight from lotw_qsl.adi and cached on its mtime: the full ADIF is
    only re-walked when a LoTW fetch actually rewrites the file, never on every
    /api/scores poll."""
    path = LOGBOOK_PATH.parent / "lotw_qsl.adi"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    if _RECENT_CONF_CACHE["mtime"] == mtime:
        return _RECENT_CONF_CACHE["data"]
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    recs = []              # (ms, rx_str, call, grid4, country, state)
    first_grid: dict = {}  # grid4   -> earliest confirmation ms (its "new grid" moment)
    first_dxcc: dict = {}  # country -> earliest confirmation ms (its "new entity" moment)
    for rec in re.split(r"(?i)<eor>", txt):
        if (_adif_field(rec, "band") or "").upper() != "6M":
            continue
        rx = (_adif_field(rec, "app_lotw_rxqsl") or _adif_field(rec, "qslrdate")).strip()
        if not rx:
            continue
        try:
            dt = datetime.datetime.strptime(rx[:19], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        ms = int(dt.timestamp() * 1000)
        g4 = (_adif_field(rec, "gridsquare") or "")[:4].upper()
        country = (_adif_field(rec, "country") or "").strip()
        state = (_adif_field(rec, "state") or "").strip().upper()
        call = (_adif_field(rec, "call") or "").strip().upper()
        recs.append((ms, rx, call, g4, country, state))
        if g4 and (g4 not in first_grid or ms < first_grid[g4]):
            first_grid[g4] = ms
        if country and (country not in first_dxcc or ms < first_dxcc[country]):
            first_dxcc[country] = ms
    recs.sort(key=lambda r: r[0], reverse=True)
    out = []
    for ms, rx, call, g4, country, state in recs[:limit]:
        rar = _FFMA_RARITY.get(g4) or {}
        out.append({
            "ts": ms,
            "date": rx[:10],
            "call": call,
            "grid": g4,
            "country": country,
            "state": state,
            "ffma": g4 in _FFMA_GRID_SET,
            "tier": rar.get("tier"),
            "pct": rar.get("pct_needed"),
            # this confirmation IS the first for its grid / entity (== a new one)
            "new_grid": bool(g4) and first_grid.get(g4) == ms,
            "new_dxcc": bool(country) and first_dxcc.get(country) == ms,
        })
    _RECENT_CONF_CACHE["mtime"] = mtime
    _RECENT_CONF_CACHE["data"] = out
    return out


def _remove_qso_from_adif(n1mm_id: str) -> bool:
    """Rewrite qso_logged.adi without the record whose APP_N1MM_ID == n1mm_id.

    ADIF is RECORD-delimited by <EOR>, NOT line-oriented — multiple records can
    share a physical line. So we split on the header (<EOH>) and then on <EOR>
    and operate on whole records, never whole lines (a line-based delete could
    take an unrelated record that happens to share the line). The rewrite also
    re-normalizes the body to one record per line so concatenation can't recur.
    Atomic (temp file + rename). Returns True if a record was removed."""
    if not n1mm_id or not QSO_LOG_PATH.exists():
        return False
    try:
        text = QSO_LOG_PATH.read_text()
    except Exception as e:
        log.warning("ADIF edit: failed reading %s: %s", QSO_LOG_PATH, e)
        return False
    m = re.search(r"<EOH>", text, re.I)
    header, body = (text[:m.end()], text[m.end():]) if m else ("", text)
    kept, removed = [], 0
    # re.split keeps everything between <EOR> delimiters; the final element is
    # the trailing remainder (whitespace) after the last record — dropped.
    chunks = re.split(r"(?i)<EOR>", body)
    for chunk in chunks[:-1]:
        record = chunk.strip()
        if not record:
            continue
        full = record + " <EOR>"
        if _adif_field(full, "APP_N1MM_ID") == n1mm_id:
            removed += 1
            continue
        kept.append(full)
    if not removed:
        return False
    try:
        out = header.rstrip("\n") + "\n" + ("\n".join(kept) + "\n" if kept else "")
        tmp = QSO_LOG_PATH.with_suffix(".adi.tmp")
        tmp.write_text(out)
        tmp.replace(QSO_LOG_PATH)
    except Exception as e:
        log.warning("ADIF edit: failed rewriting %s: %s", QSO_LOG_PATH, e)
        return False
    return True


def _grid_from_spot_cache(dx_call: str) -> str:
    """Most-recent decoded grid for a call from the live spot cache, preferring
    our OWN local decode (a *-LOCAL source). Used to backfill a QSO Logged that
    arrived without a grid: the decode is the only CORRECT grid for portables
    (e.g. KH6XX/W0), where a QRZ lookup would wrongly return the home-call grid
    (KH6XX's Hawaii BL11) instead of the grid actually transmitted (EN08)."""
    if not dx_call:
        return ""
    target = dx_call.strip().upper()
    best, best_local = "", False
    with _lock:
        for rec in _cache.values():
            if (rec.get("dx_call", "") or "").upper() != target:
                continue
            g = (rec.get("grid", "") or "").strip()
            if not g:
                continue
            is_local = (rec.get("source", "") or "").endswith("-LOCAL")
            if is_local:
                return g            # our own decode wins outright
            if not best:
                best = g
    return best


def _ingest_wsjtx_qso_logged(parsed: dict):
    """Handle WSJT-X QSO Logged (type 5): push QSO into worked-state in-memory,
    append to local ADIF, refresh cache statuses so the UI flips pills from
    'new' to 'worked' immediately on next refresh."""
    dx_call = (parsed.get("dx_call") or "").strip()
    dx_grid = (parsed.get("dx_grid") or "").strip()
    mode = (parsed.get("mode") or "").strip().upper()
    freq_hz = parsed.get("freq_hz", 0) or 0
    freq_khz = freq_hz / 1000.0 if freq_hz else 0
    band = dxcluster.freq_to_band(freq_khz) if freq_khz else ""

    if not dx_call:
        log.warning("QSO Logged with empty dx_call — ignoring")
        return

    # Backfill a missing DX grid from our own live decode cache — NEVER from QRZ.
    # WSJT-X sometimes logs without the grid (it wasn't captured during the
    # exchange); for a portable (/W0 etc.) QRZ would return the WRONG grid (the
    # home-call location), so the decode we copied is the only correct source.
    # This protects grid-based awards (FFMA / VUCC) on portable contacts.
    if not dx_grid:
        cached = _grid_from_spot_cache(dx_call)
        if cached:
            dx_grid = cached
            parsed["dx_grid"] = cached   # so the ADIF record carries it too
            log.info("QSO Logged %s: no grid from WSJT-X — backfilled %r from local decode",
                     dx_call, cached)

    # cty.dat enrichment for country / DXCC entity
    country = ""
    dxcc = ""
    if _cty:
        e = _cty.lookup(dx_call)
        if e:
            country = e.entity or ""
            dxcc_val = getattr(e, "dxcc", None) or getattr(e, "dxcc_id", None)
            if dxcc_val:
                dxcc = str(dxcc_val)

    # Push to in-memory worked-state
    if _worked:
        _worked.record_qso(call=dx_call, country=country, dxcc=dxcc,
                           band=band, mode=mode, grid=dx_grid)

    # Build the ADIF record once, use for both local-log append and uploads
    adif_record = _build_adif_record(parsed, country=country, dxcc=dxcc, band=band)
    _append_to_qso_log_adif(adif_record)

    # Refresh worked-state-derived fields on every cached spot so award pills
    # update immediately on the next /spots.json poll (5s default)
    _refresh_cache_worked_status()

    # Fire parallel uploads to QRZ / ClubLog / eQSL. Background thread,
    # fire-and-forget, never blocks the WSJT-X UDP handler. Results land
    # in qso_uploads.log (alongside the app) per service per QSO.
    if LOGBOOK_UPLOAD_ENABLED:
        logbook_uploads.upload_qso_to_all(adif_record, dx_call=dx_call)
    else:
        log.info("QSO %s: logbook uploads DISABLED (LOGBOOK_UPLOAD_ENABLED=False)", dx_call)

    log.info("QSO Logged: %s on %s %s (country=%r grid=%r) — ADIF appended, "
             "worked-state updated, uploads dispatched",
             dx_call, band or '?', mode, country, dx_grid)


def _forward_wsjtx(data: bytes):
    """Mirror a raw WSJT-X UDP datagram to WSJTX_FORWARD_TARGETS (e.g. GridTracker
    on the workstation). Sent FROM the listener socket (bound to :2237) so a
    downstream consumer sees the decodes arriving from :2237 and sends its replies
    (click-to-tune) BACK to :2237 — where the relay path catches them. Sending
    from a throwaway ephemeral socket would make the consumer reply to that
    ephemeral port, which nothing reads, so click-to-tune would be lost."""
    if not WSJTX_FORWARD_TARGETS or _wsjtx_transport is None:
        return
    try:
        for tgt in WSJTX_FORWARD_TARGETS:
            _wsjtx_transport.sendto(data, tgt)
    except Exception as e:
        log.debug("WSJT-X forward failed: %s", e)


def _wsjtx_send(pkt: bytes, addr) -> None:
    """Send a client→WSJT-X control packet (Reply/Configure/Halt) to `addr`
    FROM the :2237 listener socket, so consumers using a *connected* UDP socket
    accept it. Decodium's MessageClient (kept from WSJT-X) filters inbound by
    peer address:port, so a reply from a throwaway ephemeral port is dropped —
    vanilla WSJT-X is lenient and takes any source, Decodium is not. Sending
    from :2237 makes both accept it.

    The :2237 socket is an asyncio transport owned by the event-loop thread, but
    these sends originate on the HTTP handler thread — so marshal onto the loop
    with call_soon_threadsafe (touching the transport cross-thread is unsafe).
    That thread-affinity is exactly why the old code used a throwaway socket;
    this keeps the safety AND fixes the source port. Falls back to a throwaway
    socket if the transport/loop aren't up yet (degrades to the old behavior)."""
    if _wsjtx_transport is not None and _wsjtx_loop is not None:
        try:
            _wsjtx_loop.call_soon_threadsafe(_wsjtx_transport.sendto, pkt, addr)
            return
        except Exception as e:
            log.debug("threadsafe WSJT-X send failed, using ephemeral fallback: %s", e)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(pkt, addr)
    finally:
        s.close()


def _decodium_ws_cmd(host: str, action: str, payload: dict | None = None, timeout: float = 3.0):
    """Send one command to a Decodium instance's WebSocket command API and return
    (ok, info). Decodium force-keys on a WSJT-X Reply, so Grayline drives it here
    instead: setDxCall (stage, no TX), startTx (key), setTxFreq (clear TX), halt.
    The WS lives on (web_http_port + 1) with a ?token= query; protocol is a single
    fire-and-forget JSON text frame {type:cmd, action, payload}. Pure stdlib
    RFC6455 client — no dependency added to the live service. Host is the Decodium
    instance's own IP (from its WSJT-X source_addr)."""
    if not DECODIUM_WS_TOKEN:
        return False, "no decodium_ws_token configured"
    import base64, struct
    port = DECODIUM_WS_HTTP_PORT + 1
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /?token={DECODIUM_WS_TOKEN} HTTP/1.1\r\nHost: {host}:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        s = socket.create_connection((host, port), timeout=timeout)
        s.settimeout(timeout)
        try:
            s.sendall(req.encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                c = s.recv(1024)
                if not c:
                    return False, "ws closed during handshake"
                resp += c
            if b" 101 " not in resp.split(b"\r\n", 1)[0]:
                return False, "ws handshake not 101 (token/port?)"
            msg = json.dumps({"type": "cmd", "action": action,
                              "payload": payload or {}}).encode()
            n = len(msg)
            mask = os.urandom(4)
            if n < 126:
                hdr = struct.pack("!BB", 0x81, 0x80 | n)
            elif n < 65536:
                hdr = struct.pack("!BBH", 0x81, 0x80 | 126, n)
            else:
                hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
            s.sendall(hdr + mask + bytes(msg[i] ^ mask[i % 4] for i in range(n)))
            return True, f"ws {action} sent -> {host}:{port}"
        finally:
            s.close()
    except Exception as e:
        return False, f"ws {action} failed: {e}"


def _decodium_host_for(client_id: str):
    """Resolve a Decodium instance's IP from its tracked WSJT-X state (source_addr).
    Returns the host string, or None if unknown."""
    st = _wsjtx_state.get(client_id)
    if st and st.get("source_addr"):
        return st["source_addr"][0]
    return None


# WSJT-X message types a CLIENT sends TO WSJT-X (never sent *by* it): Reply(4),
# HaltTx(8), FreeText(9), Location(11), HighlightCallsign(13),
# SwitchConfiguration(14), Configure(15). Receiving one on our listen port means
# it came from a downstream consumer we forward decodes to (e.g. GridTracker) and
# is headed UPSTREAM — relaying it to WSJT-X is what makes that consumer's
# click-to-tune (Reply) work while Grayline is the WSJT-X receiver. Identified by
# type/direction, not source address, so it's robust even if WSJT-X and the
# consumer share a host.
_WSJTX_CLIENT_MSG_TYPES = frozenset({4, 8, 9, 11, 13, 14, 15})


def _wsjtx_peek_type(data: bytes):
    """Message type of a raw WSJT-X datagram (magic + schema + type@offset 8),
    or None if it doesn't look like one."""
    if len(data) >= 12 and data[:4] == b"\xad\xbc\xcb\xda":
        return int.from_bytes(data[8:12], "big")
    return None


def _relay_to_wsjtx(data: bytes):
    """Relay a client→WSJT-X control packet (e.g. a GridTracker click-to-tune
    Reply) to every known WSJT-X instance. The instance whose Id matches acts on
    it; the others ignore it — so broadcasting is safe and needs no Id parsing.
    Makes Grayline a bidirectional WSJT-X UDP hub: WSJT-X ⇄ Grayline ⇄ {GT, ...}."""
    global _wsjtx_fwd_sock
    with _wsjtx_state_lock:
        addrs = {s["source_addr"] for s in _wsjtx_state.values() if s.get("source_addr")}
    if not addrs:
        return
    try:
        if _wsjtx_fwd_sock is None:
            _wsjtx_fwd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for a in addrs:
            _wsjtx_fwd_sock.sendto(data, a)
    except Exception as e:
        log.debug("WSJT-X reply relay failed: %s", e)


def _wsjtx_handle_datagram(data: bytes, addr: tuple):
    """Top-level WSJT-X UDP message dispatcher. Called from the asyncio
    DatagramProtocol on each received packet. Errors are caught here so
    one malformed packet can't kill the listener task."""
    # A client→WSJT-X control packet (click-to-tune Reply, Halt, etc.) from a
    # downstream consumer we forward to is headed upstream — relay it to WSJT-X
    # and stop. Don't mirror it back out (would echo to the consumer) or try to
    # parse it as a decode.
    _mt = _wsjtx_peek_type(data)
    if _mt in _WSJTX_CLIENT_MSG_TYPES:
        log.debug("relaying downstream WSJT-X control packet (type %s) from %s upstream", _mt, addr)
        _relay_to_wsjtx(data)
        return
    _forward_wsjtx(data)   # mirror raw datagram to GridTracker / other consumers
    try:
        from wsjtx_udp import (parse_message, parse_header, MSG_HEARTBEAT, MSG_STATUS,
                               MSG_DECODE, MSG_QSO_LOGGED)
        _hdr = parse_header(data)
        if _hdr and _hdr[1]:
            with _wsjtx_last_seen_lock:
                _wsjtx_last_seen[_hdr[1]] = time.time()
        msg_type, parsed = parse_message(data)
        if msg_type is None or parsed is None:
            return
        if msg_type == MSG_STATUS:
            _wsjtx_state_update(parsed["client_id"], parsed, addr)
        elif msg_type == MSG_DECODE:
            _ingest_wsjtx_decode(parsed, addr)
        elif msg_type == MSG_QSO_LOGGED:
            _ingest_wsjtx_qso_logged(parsed)
        elif msg_type == MSG_HEARTBEAT:
            # Capture the decoder-software version so click-to-tune can tell a
            # force-keying decoder (Decodium, version '1.0.x') from an Enable-TX-
            # respecting one (WSJT-X family, '2.x'/'3.x') and gate accordingly.
            _v = parsed.get("version")
            if _v:
                _wsjtx_version[parsed["client_id"]] = _v
    except Exception as e:
        log.warning("WSJT-X handler error: %s (data=%d bytes)", e, len(data))


class _WsjtxProtocol(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        global _wsjtx_transport, _wsjtx_loop
        _wsjtx_transport = transport
        _wsjtx_loop = asyncio.get_running_loop()
        sock = transport.get_extra_info("sockname")
        log.info("WSJT-X UDP listener up on %s:%d", sock[0], sock[1])

    def datagram_received(self, data, addr):
        _wsjtx_handle_datagram(data, addr)

    def error_received(self, exc):
        log.warning("WSJT-X UDP error: %s", exc)

    def connection_lost(self, exc):
        global _wsjtx_transport
        _wsjtx_transport = None
        log.info("WSJT-X UDP listener closed (%s)", exc)


def _make_wsjtx_socket():
    """Build the WSJT-X UDP receive socket: bind the listen port and JOIN any
    configured multicast groups, so a MULTICAST WSJT-X feed is actually
    received (a bare 0.0.0.0 bind never joins a group). Reusable address/port
    so other consumers (GridTracker) can co-bind the same port on this host.
    Unicast and broadcast keep working regardless — the join is additive."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    # Bind all interfaces so unicast AND any joined multicast are both delivered.
    sock.bind((WSJTX_LISTEN_HOST, WSJTX_LISTEN_PORT))
    for group in WSJTX_MULTICAST_GROUPS:
        try:
            # mreq = 4-byte group addr + 4-byte interface addr (no struct needed)
            mreq = socket.inet_aton(group) + socket.inet_aton(WSJTX_MULTICAST_IFACE)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            log.info("WSJT-X: joined multicast group %s (iface %s) on udp/%d",
                     group, WSJTX_MULTICAST_IFACE, WSJTX_LISTEN_PORT)
        except OSError as e:
            log.warning("WSJT-X: could not join multicast group %s (%s) — "
                        "unicast/broadcast still work", group, e)
    sock.setblocking(False)
    return sock


async def wsjtx_listener_task():
    """Bind the WSJT-X UDP port and process incoming Heartbeat/Status/Decode
    messages from any WSJT-X instance sending here — unicast, broadcast, OR
    multicast (we join WSJTX_MULTICAST_GROUPS). Runs for the process lifetime."""
    loop = asyncio.get_running_loop()
    sock = _make_wsjtx_socket()
    transport, _protocol = await loop.create_datagram_endpoint(
        _WsjtxProtocol, sock=sock)
    try:
        while True:
            await asyncio.sleep(3600)  # task body — protocol handles datagrams
    except asyncio.CancelledError:
        transport.close()
        raise


# ---------------- N1MM / SDC-Connectors QSO logging ----------------
def _n1mm_contactinfo_to_parsed(root) -> dict | None:
    """Map an N1MM <contactinfo> XML element to the parsed-QSO dict that
    _ingest_wsjtx_qso_logged() consumes, so N1MM/SDC contest logging reuses the
    exact same ADIF-append + worked-state + upload pipeline as WSJT-X. Returns
    None if there's no callsign to log."""
    def t(tag: str) -> str:
        return (root.findtext(tag, "") or "").strip()

    dx_call = t("call")
    if not dx_call:
        return None

    # N1MM rxfreq is in tens of Hz (e.g. 1407400 -> 14074000 Hz). Same unit
    # GTBridge decodes from SDC-Connectors.
    try:
        freq_hz = int(t("rxfreq") or "0") * 10
    except ValueError:
        freq_hz = 0

    # timestamp "YYYY-MM-DD HH:MM:SS" -> ADIF QSO_DATE / TIME_ON (and OFF).
    date_s = time_s = ""
    ts = t("timestamp")
    if ts:
        try:
            dp, tp = ts.split()
            date_s = dp.replace("-", "")
            time_s = tp.replace(":", "")
        except ValueError:
            pass

    # Keep the contest exchange in the local log so the ADIF isn't lossy
    # (award status doesn't need it, but the operator's log should have it).
    snt_nr, rcv_nr = t("sntnr"), t("rcvnr")
    exch = " ".join(p for p in (f"snt {snt_nr}" if snt_nr else "",
                                f"rcv {rcv_nr}" if rcv_nr else "") if p)
    comment = (t("comment") + (" " + exch if exch else "")).strip()

    return {
        "dx_call": dx_call,
        "dx_grid": t("gridsquare"),
        "mode": t("mode").upper(),
        "freq_hz": freq_hz,
        "date_on": date_s, "time_on": time_s,
        "date_off": date_s, "time_off": time_s,
        "report_sent": t("snt"), "report_rcvd": t("rcv"),
        "tx_power": t("power"),
        "my_call": t("mycall") or CALLSIGN,
        "operator_call": t("operator"),
        "my_grid": HOME_GRID,
        "name": t("name"),
        "comments": comment or None,
        # N1MM's per-QSO GUID. Stored in the ADIF (APP_N1MM_ID) so a later
        # <contactdelete>/<contactreplace> can find and remove/replace this exact
        # record. contactreplace carries the same field set, so this parser
        # serves all three message types.
        "app_n1mm_id": t("ID"),
    }


def _n1mm_apply_mutation_reload():
    """After an in-process ADIF edit (delete/replace), recompute worked-state
    from scratch (force_reload, not incremental — so removals are reflected) and
    refresh the cached spot pills so the award badges revert/update live."""
    if _worked:
        _worked.force_reload()
    _refresh_cache_worked_status()


def _n1mm_delete(root):
    """Handle N1MM <contactdelete>: remove the matching QSO from the local ADIF
    (keyed on N1MM <ID>) and recompute worked-state so award pills revert.
    Does NOT delete from remote logbooks (QRZ/ClubLog/eQSL) — those can't be
    un-uploaded automatically; if real-time uploads were on, fix them by hand."""
    n1mm_id = (root.findtext("ID", "") or "").strip()
    call = (root.findtext("call", "") or "").strip() or "?"
    if not n1mm_id:
        log.warning("N1MM contactdelete for %s had no <ID> — cannot match; ignoring", call)
        return
    if _remove_qso_from_adif(n1mm_id):
        _n1mm_apply_mutation_reload()
        log.info("N1MM contactdelete: removed %s (ID=%s) from ADIF, worked-state recomputed",
                 call, n1mm_id)
    else:
        log.info("N1MM contactdelete: no local ADIF record matched ID=%s (%s) — nothing to do",
                 n1mm_id, call)


def _n1mm_replace(root):
    """Handle N1MM <contactreplace> (an edited QSO): drop the stale ADIF record
    (matched by N1MM <ID>), append the corrected one, then recompute worked-state.
    Like delete, does NOT re-push to remote logbooks."""
    parsed = _n1mm_contactinfo_to_parsed(root)  # contactreplace carries the full contact fields
    if not parsed:
        return
    n1mm_id = parsed.get("app_n1mm_id") or ""
    if n1mm_id:
        _remove_qso_from_adif(n1mm_id)  # drop the stale version (no-op if not present)

    # Enrich + append the corrected record, mirroring the contactinfo ingest path
    country = dxcc = ""
    if _cty:
        e = _cty.lookup(parsed.get("dx_call", ""))
        if e:
            country = e.entity or ""
            dxcc_val = getattr(e, "dxcc", None) or getattr(e, "dxcc_id", None)
            if dxcc_val:
                dxcc = str(dxcc_val)
    fh = parsed.get("freq_hz", 0) or 0
    band = dxcluster.freq_to_band(fh / 1000.0) if fh else ""
    _append_to_qso_log_adif(_build_adif_record(parsed, country=country, dxcc=dxcc, band=band))
    _n1mm_apply_mutation_reload()
    log.info("N1MM contactreplace: updated %s (ID=%s), worked-state recomputed",
             parsed.get("dx_call", "?"), n1mm_id or "?")


def _n1mm_handle_datagram(data: bytes, addr: tuple):
    """Parse one N1MM UDP datagram and dispatch by root tag. N1MM/SDC multiplex
    several message types on this port; we act on the three QSO-lifecycle ones
    (contactinfo / contactreplace / contactdelete) and ignore RadioInfo,
    dynamicresults (score), spot, lookupinfo, etc."""
    try:
        root = ET.fromstring(data.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return
    tag = root.tag
    if tag == "contactinfo":
        parsed = _n1mm_contactinfo_to_parsed(root)
        if parsed:
            log.info("N1MM contactinfo from %s: %s — ingesting",
                     addr[0] if addr else "?", parsed["dx_call"])
            _ingest_wsjtx_qso_logged(parsed)
    elif tag == "contactreplace":
        _n1mm_replace(root)
    elif tag == "contactdelete":
        _n1mm_delete(root)
    # else: RadioInfo / dynamicresults / spot / lookupinfo — silently ignored


class _N1mmProtocol(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        sock = transport.get_extra_info("sockname")
        log.info("N1MM UDP listener up on %s:%d", sock[0], sock[1])

    def datagram_received(self, data, addr):
        try:
            _n1mm_handle_datagram(data, addr)
        except Exception as e:
            log.warning("N1MM handler error: %s (data=%d bytes)", e, len(data))

    def error_received(self, exc):
        log.warning("N1MM UDP error: %s", exc)


async def n1mm_listener_task():
    """Bind UDP N1MM_LISTEN_HOST:N1MM_LISTEN_PORT and ingest <contactinfo> QSO
    broadcasts from N1MM Logger+ / SDC-Connectors. Runs for process lifetime."""
    loop = asyncio.get_running_loop()
    transport, _protocol = await loop.create_datagram_endpoint(
        _N1mmProtocol,
        local_addr=(N1MM_LISTEN_HOST, N1MM_LISTEN_PORT))
    try:
        while True:
            await asyncio.sleep(3600)  # task body — protocol handles datagrams
    except asyncio.CancelledError:
        transport.close()
        raise


def active_bands_snapshot() -> dict:
    """Return current Flex slice state as {bands: [list], slices: {n: {freq_mhz, mode, band}}}.
    Empty if Flex is disconnected or disabled."""
    if not _flex or not _flex.connected:
        return {"connected": False, "bands": [], "slices": {}}
    bands_set = set()
    slice_info = {}
    for sn, info in _flex.slices.items():
        if info.get("in_use") != "1":
            continue
        try:
            freq_mhz = float(info.get("RF_frequency", "0"))
        except ValueError:
            continue
        freq_khz = freq_mhz * 1000
        band = dxcluster.freq_to_band(freq_khz)
        if not band:
            continue
        bands_set.add(band)
        slice_info[str(sn)] = {
            "freq_mhz": freq_mhz,
            "freq_khz": freq_khz,
            "mode": info.get("mode", ""),
            "band": band,
            "index_letter": info.get("index_letter", ""),
        }
    # Sort bands per BAND_ORDER for stable display
    bands_sorted = sorted(bands_set, key=lambda b: BAND_ORDER.index(b) if b in BAND_ORDER else 99)
    return {"connected": True, "bands": bands_sorted, "slices": slice_info}


def spotter_distance_mi(spotter: str) -> int | None:
    """Distance from HOME_GRID to spotter's QRZ-cached grid. None if unknown.
    Side effect: enqueues active QRZ lookup if spotter is unknown."""
    if not HOME_LATLON:
        return None
    base = normalize_spotter(spotter)
    if not base:
        return None
    # My own station / local skimmer sits AT home → distance 0. Short-circuits
    # the QRZ-grid-center lookup, which otherwise lands ~tens of miles off my
    # exact home_grid (grid-square center rounding), so my own spots read "0 mi"
    # and sort to the top of a distance sort instead of ~29 mi down.
    if base in _LOCAL_SKIMMER_BASES:
        return 0
    with _qrz_cache_lock:
        grid = _qrz_cache.get(base)
    if not grid:
        _enqueue_lookup(base)
        return None
    spotter_ll = maidenhead_to_latlon(grid)
    if not spotter_ll:
        return None
    return round(haversine_miles(HOME_LATLON[0], HOME_LATLON[1],
                                 spotter_ll[0], spotter_ll[1]))


def maidenhead_to_latlon(grid):
    """Convert a 4- or 6-char Maidenhead grid to (lat, lon) at the *center* of the square.
    Returns None if the grid is invalid or too short."""
    if not grid:
        return None
    g = grid.strip()
    if len(g) < 4:
        return None
    try:
        F0, F1 = g[0].upper(), g[1].upper()
        if not ("A" <= F0 <= "R") or not ("A" <= F1 <= "R"):
            return None
        lon = (ord(F0) - ord("A")) * 20 - 180
        lat = (ord(F1) - ord("A")) * 10 - 90
        lon += int(g[2]) * 2
        lat += int(g[3]) * 1
        if len(g) >= 6:
            S0, S1 = g[4].lower(), g[5].lower()
            if not ("a" <= S0 <= "x") or not ("a" <= S1 <= "x"):
                # fall through to 4-char center
                lon += 1
                lat += 0.5
            else:
                lon += (ord(S0) - ord("a")) * (5 / 60)
                lat += (ord(S1) - ord("a")) * (2.5 / 60)
                # center of subsquare
                lon += 2.5 / 60
                lat += 1.25 / 60
        else:
            lon += 1
            lat += 0.5
        return (lat, lon)
    except Exception:
        return None


def haversine_miles(lat1, lon1, lat2, lon2):
    R_MI = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * R_MI * math.asin(math.sqrt(a))


def great_circle_bearing(lat1, lon1, lat2, lon2):
    """Initial great-circle bearing in degrees true (0-360) from point 1 to point 2 —
    the heading you'd point a beam to work a station at (lat2, lon2)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    y = math.sin(dlon) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


HOME_LATLON = maidenhead_to_latlon(HOME_GRID)


def bearing_to_grid(grid):
    """Initial great-circle bearing (deg true, whole degree, 0-360) from HOME to the
    center of a Maidenhead grid. None if HOME or the grid is unknown/too short."""
    if not HOME_LATLON or not grid:
        return None
    c = maidenhead_to_latlon(grid)
    if c is None:
        return None
    return round(great_circle_bearing(HOME_LATLON[0], HOME_LATLON[1], c[0], c[1])) % 360


def dist_to_grid(grid):
    """Great-circle distance (miles) from HOME to the center of a Maidenhead grid.
    None if HOME or the grid is unknown/too short. Companion to bearing_to_grid —
    together they place a DX spot on the rotor radar (bearing=angle, dist=radius).
    NOTE: distinct from a spot's `distance_mi`, which is the SPOTTER's distance (≈0
    for our own local decodes) and is wrong for plotting the DX itself."""
    if not HOME_LATLON or not grid:
        return None
    c = maidenhead_to_latlon(grid)
    if c is None:
        return None
    return round(haversine_miles(HOME_LATLON[0], HOME_LATLON[1], c[0], c[1]))


# FT8 sign-off / control tokens that are NOT grids but pass a naive Maidenhead format
# check — RR73 especially ("Roger Roger 73" → a valid-looking 4-char locator at ~80N
# 166E, middle of the Arctic). A naive parser cached these as grids for 713 calls;
# reject them wherever a grid is accepted so a poisoned cache / sloppy parse can't
# fake a location (and misaim the beam via click-to-aim).
_NON_GRID_TOKENS = {"RR73", "RRR", "73", "RR", "R", "RR73AA"}


def _clean_grid(g) -> str:
    """Return a grid string with FT8 sign-off tokens rejected (-> "")."""
    g = (g or "").strip()
    return "" if g.upper() in _NON_GRID_TOKENS else g


def _nearby_grid_squares(home_latlon, home_grid, radius_mi):
    """The 4-char Maidenhead squares whose center is within radius+slop of home —
    peer_copies' cheap pre-filter set (a square spans ~70mi, so +70 slop keeps
    edge receivers). Bounded to the 3x3 fields around home so it's fast at startup."""
    if not home_latlon or len(home_grid) < 2:
        return set()
    f0, f1 = home_grid[0].upper(), home_grid[1].upper()
    fields0 = [chr(o) for o in (ord(f0) - 1, ord(f0), ord(f0) + 1) if ord('A') <= o <= ord('R')]
    fields1 = [chr(o) for o in (ord(f1) - 1, ord(f1), ord(f1) + 1) if ord('A') <= o <= ord('R')]
    out = set()
    for A in fields0:
        for B in fields1:
            for x in range(10):
                for y in range(10):
                    sq = f"{A}{B}{x}{y}"
                    c = maidenhead_to_latlon(sq)
                    if c and haversine_miles(home_latlon[0], home_latlon[1], c[0], c[1]) <= radius_mi + 70:
                        out.add(sq)
    return out


# ---------------- spot cache ----------------
_lock = threading.Lock()
_cache: "OrderedDict[tuple, dict]" = OrderedDict()


def _spot_dedup_key(band: str, mode: str, freq_khz: float, dx_call: str) -> tuple:
    """Cache dedup key. WSJT-X modes use a coarser key without frequency
    because FT8/FT4 audio offsets jitter cycle-to-cycle and across reporting
    sources but represent the same station — same call + band + mode is
    enough to identify the QSO opportunity. Other modes keep freq precision
    so a station moving frequency creates a new spot entry (operator wants
    to know where to listen)."""
    if mode and mode.upper() in WSJTX_MODES:
        return (band, mode, dx_call)
    return (band, mode, round(freq_khz, 1), dx_call)


def _telnet_feed_radius_mi(band: str) -> int:
    """Tiered local-spotter radius for the telnet feed, mirroring the browser's
    radiusForBand(): VHF+ bands use the tighter 150 mi gate, HF uses 300 mi."""
    return (TELNET_FEED_RADIUS_VHF_MI if band in TELNET_FEED_VHF_PLUS_BANDS
            else TELNET_FEED_RADIUS_HF_MI)


# Contest bands for the standalone Band Activity page (FD/HF set, 160m..2m).
CONTEST_BANDS = ["160m", "80m", "40m", "20m", "15m", "10m", "6m", "2m"]


def _band_activity_payload() -> dict:
    """Local-filtered spot counts per contest band x mode-class (CW/Phone/Digital)
    for the standalone Band Activity page. 'Local' = within the same tiered
    spotter radius as the roster's local filter, so the bars reflect *workable*
    activity — where the stations you can actually reach are, not the firehose.
    Deliberately dumb: just the numbers, no current-band awareness; you decide."""
    counts = {b: {"CW": 0, "Phone": 0, "Digital": 0} for b in CONTEST_BANDS}
    with _lock:
        spots = list(_cache.values())
    for s in spots:
        b = s.get("band")
        if b not in counts:
            continue
        d = s.get("distance_mi")
        if d is None or d > _telnet_feed_radius_mi(b):
            continue
        cls = mode_class(s.get("mode") or "")
        if cls in counts[b]:
            counts[b][cls] += 1
    return {"bands": CONTEST_BANDS, "counts": counts, "ts": time.time()}


# Standalone Band Activity page — deliberately separate from the main roster UI
# (a contest tool you pop open, not main-page clutter). Horizontal stacked bars,
# one per contest band, split CW/SSB/Digital, scaled to the hottest band. Polls
# /api/band_activity. Big/glanceable for a second monitor across the trailer.
_BAND_ACTIVITY_PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Band Activity</title>
<style>
  :root { --cw:#e0a83c; --ssb:#4caf50; --dig:#3fc7e0; }
  * { box-sizing:border-box; }
  body { margin:0; background:#0a0a0a; color:#ddd; font-family:system-ui,Arial,sans-serif;
         font-variant-numeric:tabular-nums; padding:1.2em 1.4em; }
  h1 { margin:0 0 .1em; font-size:1.5em; letter-spacing:.06em; color:#fff; font-weight:700; }
  .sub { color:#777; font-size:.85em; margin-bottom:1em; }
  .legend { display:flex; gap:1.3em; margin-bottom:1.2em; font-size:.95em; }
  .legend span { display:inline-flex; align-items:center; gap:.4em; }
  .leg { cursor:pointer; user-select:none; padding:.15em .35em; border-radius:3px; }
  .leg:hover { background:#1a1a1a; }
  .leg.off { opacity:.32; text-decoration:line-through; }
  .sub2 { color:#666; font-size:.78em; margin:-.7em 0 1.2em; }
  .sw { width:1em; height:1em; border-radius:2px; display:inline-block; }
  .rows { display:flex; flex-direction:column; gap:.55em; }
  .row { display:grid; grid-template-columns:3.4em 1fr 3.2em; align-items:center; gap:.8em; }
  .band { font-weight:700; color:#aaa; text-align:right; font-size:1.15em; }
  .bar { height:2.1em; background:#141414; border-radius:4px; display:flex; overflow:hidden; }
  .seg { height:100%; display:flex; align-items:center; justify-content:center;
         font-size:.82em; font-weight:800; color:#0a0a0a; overflow:hidden; white-space:nowrap; min-width:0; }
  .seg.cw  { background:var(--cw); }
  .seg.ssb { background:var(--ssb); }
  .seg.dig { background:var(--dig); }
  .total { text-align:right; color:#888; font-size:1.15em; font-weight:700; }
  .row.hot .band { color:#fff; }
  .row.hot .total { color:#fff; }
  .empty { color:#444; font-size:.85em; padding-left:.3em; align-self:center; }
</style></head>
<body>
  <h1>BAND ACTIVITY</h1>
  <div class="sub" id="sub">local-filtered spots &middot; loading&hellip;</div>
  <div class="legend" id="legend">
    <span class="leg" data-mode="CW"><i class="sw" style="background:var(--cw)"></i>CW</span>
    <span class="leg" data-mode="Phone"><i class="sw" style="background:var(--ssb)"></i>SSB</span>
    <span class="leg" data-mode="Digital"><i class="sw" style="background:var(--dig)"></i>Digital</span>
  </div>
  <div class="sub2">click a mode to show/hide it &middot; bars rescale to the shown modes</div>
  <div class="rows" id="rows"></div>
<script>
const MODES = [["CW","cw","CW"],["Phone","ssb","SSB"],["Digital","dig","Digital"]];
const LS = "grayline_bands_modes";
function loadSel(){ try{ const r=localStorage.getItem(LS); if(r) return new Set(JSON.parse(r)); }catch(e){} return new Set(["CW","Phone","Digital"]); }
let sel = loadSel(), lastData = null;
function saveSel(){ try{ localStorage.setItem(LS, JSON.stringify([...sel])); }catch(e){} }
function syncLegend(){ document.querySelectorAll("#legend .leg").forEach(el => el.classList.toggle("off", !sel.has(el.dataset.mode))); }
function render(){
  if (!lastData) return;
  const j = lastData, counts = j.counts || {};
  const active = MODES.filter(m => sel.has(m[0]));
  const bandTotal = b => { const c = counts[b]||{}; return active.reduce((s,[k]) => s+(c[k]||0), 0); };
  let maxTotal = 1;
  for (const b of j.bands){ const t = bandTotal(b); if (t > maxTotal) maxTotal = t; }
  const html = j.bands.map(b => {
    const c = counts[b]||{}, t = bandTotal(b);
    const hot = (t === maxTotal && t > 0) ? " hot" : "";
    let inner;
    if (t === 0) { inner = '<span class="empty">—</span>'; }
    else {
      const frac = (t/maxTotal)*100;
      const segs = active.map(([k,cls,lbl]) => {
        const n = c[k]||0; if (!n) return "";
        return `<div class="seg ${cls}" style="width:${(n/t)*100}%" title="${b} ${lbl}: ${n}">${n}</div>`;
      }).join("");
      inner = `<div style="display:flex;width:${frac}%;height:100%">${segs}</div>`;
    }
    return `<div class="row${hot}"><div class="band">${b}</div><div class="bar">${inner}</div><div class="total">${t||""}</div></div>`;
  }).join("");
  document.getElementById("rows").innerHTML = html;
  const modeStr = [...sel].map(m => m==="Phone"?"SSB":m).join("/") || "no modes";
  document.getElementById("sub").textContent =
    `local-filtered spots · ${modeStr} · updated ` + new Date().toLocaleTimeString();
}
async function refresh(){
  try { lastData = await (await fetch("/api/band_activity",{cache:"no-store"})).json(); }
  catch(e) { document.getElementById("sub").textContent = "fetch failed — retrying…"; return; }
  render();
}
document.getElementById("legend").addEventListener("click", e => {
  const el = e.target.closest(".leg"); if (!el) return;
  const m = el.dataset.mode;
  sel.has(m) ? sel.delete(m) : sel.add(m);
  saveSel(); syncLegend(); render();
});
syncLegend();
refresh();
setInterval(refresh, 20000);
</script>
</body></html>"""


# ---- CQ DX Marathon (annual, worked-based: entities + CQ zones for the current
# UTC year, against the OFFICIAL 346/40 list via the WAE-aware resolver). Built
# from _worked.qsos so it stays in lockstep with the logbook; rebuilt on reload.
_MARATHON_ENT: set[str] = set()    # Combined-ADIF-Code entity ids worked this year
_MARATHON_ZONE: set[str] = set()   # CQ zones ("1".."40") worked this year
_MARATHON_YEAR: str = ""           # the UTC year these sets cover (for display)


def _rebuild_marathon():
    """Rebuild the current-year Marathon worked sets from the logbook. Auto-resets
    Jan 1 UTC because the year filter changes. Resolves each QSO's call through the
    WAE-aware dxmarathon resolver so the 6 WAE entities (Sicily, etc.) count right."""
    global _MARATHON_ENT, _MARATHON_ZONE, _MARATHON_YEAR
    if not (_worked and _cty):
        return
    year = time.strftime("%Y", time.gmtime())
    ents, zones = set(), set()
    for q in getattr(_worked, "qsos", []):
        if (q.get("qso_date", "") or "")[:4] != year:
            continue
        call = q.get("call", "")
        mid = dxmarathon.entity_id(call, _cty)
        if mid:
            ents.add(mid)
        z = dxmarathon.zone(call, _cty)
        if z:
            zones.add(z)
    _MARATHON_ENT, _MARATHON_ZONE, _MARATHON_YEAR = ents, zones, year


def _marathon_status(entity_id, zone):
    """Per-spot Marathon need: 'DXCC' | 'CQz' | 'DX+CQz' | None (nothing needed)."""
    need_e = entity_id is not None and entity_id not in _MARATHON_ENT
    need_z = zone is not None and zone not in _MARATHON_ZONE
    if need_e and need_z:
        return "DX+CQz"
    if need_e:
        return "DXCC"
    if need_z:
        return "CQz"
    return None


_WAE_WORKED: set = set()      # WAE country keys ever worked (lifetime)
_WAE_CONFIRMED: set = set()   # WAE country keys confirmed


def _rebuild_wae():
    """Rebuild lifetime WAE worked/confirmed country-key sets from the logbook,
    so the roster WAE pill stays in lockstep with the Scores-tab WAE standing.
    Resolves dxcc=False so the WAE split entities (Sicily, Shetland, ...) count."""
    global _WAE_WORKED, _WAE_CONFIRMED
    if not (_worked and _cty):
        return
    keys = _wae_entity_keys()
    worked, confirmed = set(), set()
    for q in getattr(_worked, "qsos", []):
        k = _wae_key(_cty.lookup(q.get("call", "") or "", dxcc=False))
        if k is None or k not in keys:
            continue
        worked.add(k)
        if ((q.get("lotw_qsl_rcvd") or "").upper() in ("Y", "V")
                or (q.get("qsl_rcvd") or "").upper() in ("Y", "V")
                or (q.get("eqsl_qsl_rcvd") or "").upper() in ("Y", "V")):
            confirmed.add(k)
    _WAE_WORKED, _WAE_CONFIRMED = worked, confirmed


def _wae_spot_status(call):
    """WAE status for a spotted call: ('new'|'worked'|'confirmed', country_name),
    or (None, None) if the call isn't a WAE country. dxcc=False so splits resolve."""
    if not _cty:
        return None, None
    k = _wae_key(_cty.lookup(call or "", dxcc=False))
    keys = _wae_entity_keys()
    if k is None or k not in keys:
        return None, None
    name = keys.get(k, "")
    if k in _WAE_CONFIRMED:
        return "confirmed", name
    if k in _WAE_WORKED:
        return "worked", name
    return "new", name


# ============== Pushover alerts (per-band × per-mode, award-aware) ==============
# Fire a Pushover push when a spot matters — gated by a per-band×per-mode matrix
# the operator configures AND the existing per-band award scope ("needed" = an
# unworked "new" DXCC band-slot or grid band-slot, so it respects the per-band
# scope automatically). Two flavors per enabled cell: "needed" (a wanted
# entity/grid) and "open" (any local activity = the band's alive). Geographic
# scope is MODE-AWARE: Es/tropo modes gate on local-spotter distance; meteor
# scatter (MSK144) gates on DX-within-meteor-range (~1300 mi) since an MS
# report's spotter location is irrelevant. Send is ported from GridTracker2
# (BSD-3-Clause) sendAlerts.js::sendPushOverAlert — credited in NOTICE.
ALERT_BANDS = ["160m", "80m", "40m", "30m", "20m", "17m", "15m", "12m", "10m",
               "6m", "2m", "1.25m", "70cm", "23cm", "3cm"]
ALERT_MODES = ["CW", "Phone", "Digital", "MSK144"]   # Q65 when GoCluster ingests it
_MS_RANGE_MI = 1300
_ALERTS_PATH = _BASE_DIR / "alerts.json"
_alert_cooldown: dict = {}   # cooldown key -> last-sent epoch


def _load_alerts() -> dict:
    try:
        cfg = json.loads(_ALERTS_PATH.read_text())
    except Exception:
        cfg = {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("cooldown_min", 30)
    cfg.setdefault("cells", {})   # {band: {mode: {"needed": bool, "open": bool}}}
    cfg.setdefault("local_only", True)   # alert only on MY OWN RX decodes (*-LOCAL), not others' spots
    return cfg


_ALERTS = _load_alerts()


def _save_alerts(cfg: dict):
    global _ALERTS
    cfg.setdefault("enabled", False)
    cfg.setdefault("cooldown_min", 30)
    cfg.setdefault("cells", {})
    cfg.setdefault("local_only", True)
    _ALERTS = cfg
    tmp = _ALERTS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=1))
    tmp.replace(_ALERTS_PATH)


def _pushover_creds() -> tuple[str, str]:
    """Read fresh each time so creds can be added to secrets.json without a restart."""
    try:
        sec = json.loads((_BASE_DIR / "secrets.json").read_text())
        return sec.get("pushover_token", "") or "", sec.get("pushover_user", "") or ""
    except Exception:
        return "", ""


def _send_pushover(title: str, message: str, priority: int = 0) -> bool:
    token, user = _pushover_creds()
    if not token or not user:
        return False
    data = urllib.parse.urlencode({
        "token": token, "user": user,
        "title": title[:250], "message": message[:1024], "priority": priority,
    }).encode()
    try:
        req = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data)
        with urllib.request.urlopen(req, timeout=8, context=ssl_ctx.context()) as r:
            r.read()
        return True
    except Exception as e:
        log.warning("pushover send failed: %s", e)
        return False


def _alert_mode_token(mode: str) -> str:
    m = (mode or "").strip().upper()
    if m in ("MSK144", "Q65"):
        return m
    return mode_class(mode)   # CW / Phone / Digital / Other


def _within_ms_range(grid: str) -> bool:
    if not HOME_LATLON or not grid:
        return False
    c = maidenhead_to_latlon(grid)
    return bool(c) and haversine_miles(HOME_LATLON[0], HOME_LATLON[1], c[0], c[1]) <= _MS_RANGE_MI


def _spot_is_needed(s: dict) -> bool:
    # "new" = unworked DXCC band-slot OR grid band-slot. BUT both statuses default to
    # "new" *before* resolution, so a spot with NO grid (Field Day class+section
    # exchange, no QRZ grid) — or NO resolved entity — would otherwise fire a phantom
    # "needed" alert with nothing to chase (the push literally says "needed" and no
    # grid). Require the underlying datum to actually exist before trusting "new" —
    # this mirrors the live view's `&& s.grid` guard so an alert never fires for
    # something the spot table shows as nothing.
    dxcc_needed = s.get("dxcc_band_status") == "new" and bool(s.get("dxcc"))
    grid_needed = s.get("grid_band_status") == "new" and bool(s.get("grid"))
    return dxcc_needed or grid_needed


def _fire_alert(s: dict, reason: str, priority: int = 0):
    call = s.get("dx_call", "?")
    band = s.get("band", "")
    mode = s.get("mode", "")
    parts = [call]
    if s.get("grid"):
        parts.append(s["grid"])
    if s.get("country") and s["country"] != "United States":
        parts.append(s["country"])
    bm = f"{band} {mode}".strip()
    if bm:
        parts.append(bm)
    freq = s.get("freq_khz") or s.get("freq") or 0
    try:
        fk = float(freq)
        if fk:
            parts.append(f"{fk/1000:.3f}" if fk > 1000 else f"{fk}")
    except (TypeError, ValueError):
        pass
    # Run the HTTP POST off the ingest/event-loop thread so a slow Pushover
    # call never stalls spot processing.
    threading.Thread(target=_send_pushover,
                     args=(f"Grayline — {reason}", "  ".join(p for p in parts if p), priority),
                     daemon=True).start()


def _maybe_alert(s: dict, calling_me: bool = False):
    if not s:
        return
    band = s.get("band", "")
    call = s.get("dx_call", "")
    mt = _alert_mode_token(s.get("mode", ""))
    now = time.time()
    # Calls-you bypass: someone sending YOUR call always pings (any band/mode),
    # short cooldown so a pileup answering you doesn't spam.
    if calling_me:
        ck = ("callsme", call)
        if now - _alert_cooldown.get(ck, 0) >= 300:
            _alert_cooldown[ck] = now
            _fire_alert(s, "CALLS YOU", priority=1)
        return
    cfg = _ALERTS
    if not cfg.get("enabled"):
        return
    # TOP-WANTED "scream": a top-N most-wanted FFMA grid we still NEED pings at
    # high priority independent of the per-cell config — rarest grids on the board,
    # brutally narrow window. Scope = my own decode, or a nearby spotter within band
    # radius (so it fires even before I decode it myself and I can aim the beam).
    if s.get("ffma_scream"):
        src_local = (s.get("source") or "").endswith("-LOCAL")
        d = s.get("distance_mi")
        near = d is not None and d <= _telnet_feed_radius_mi(band)
        if src_local or near:
            ck = ("scream", (s.get("grid") or "")[:4])
            sc_cd = max(1, int(cfg.get("cooldown_min", 30))) * 60
            if now - _alert_cooldown.get(ck, 0) >= sc_cd:
                _alert_cooldown[ck] = now
                _p = (s.get("ffma_rarity") or {}).get("pct_needed")
                _fire_alert(s, "\U0001F3C6 MOST-WANTED" + (f" {round(_p)}%" if _p is not None else ""), priority=1)
        return
    cell = cfg.get("cells", {}).get(band, {}).get(mt)
    if not cell or not (cell.get("needed") or cell.get("open")):
        return
    # Scope. The gold-standard "I can actually work this" signal is MY OWN
    # receiver decoding it (source *-LOCAL) — not a nearby spotter, because a
    # local BIG GUN (Jim's 130ft Long Lines superstation 6mi away) hears DX a
    # modest yard antenna can't, and the spotter-distance filter wrongly passes
    # those as "local/workable." So local_only (default) fires ONLY on my own
    # decodes; if I heard it, it's workable regardless of band/mode/range.
    if cfg.get("local_only", True):
        if not (s.get("source") or "").endswith("-LOCAL"):
            return
        in_scope = True
    elif mt == "MSK144":
        in_scope = _within_ms_range(s.get("grid", ""))      # MS: DX within meteor range
    else:
        d = s.get("distance_mi")                            # else: nearby-spotter proxy
        in_scope = d is not None and d <= _telnet_feed_radius_mi(band)
    if not in_scope:
        return
    cooldown = max(1, int(cfg.get("cooldown_min", 30))) * 60
    if cell.get("needed") and _spot_is_needed(s):
        ck = ("need", call, band)
        if now - _alert_cooldown.get(ck, 0) >= cooldown:
            _alert_cooldown[ck] = now
            _fire_alert(s, "needed")
        return
    if cell.get("open"):
        ck = ("open", band, mt)   # band-open is band/mode-level, not per-call
        if now - _alert_cooldown.get(ck, 0) >= cooldown:
            _alert_cooldown[ck] = now
            _fire_alert(s, f"{band} {mt} active")


# Per-CALL last-known grid — freq-INDEPENDENT bearing memory. The prev-cache
# grid backfill inside add_spot is keyed by (band,mode,FREQ,call), so a gridless
# decode landing on a different audio offset than the station's CQ misses it. This
# keeps a station's radar dot alive through gridless (report/RR73) decodes instead
# of flickering off, for anything we've EVER seen a grid for this session.
_LAST_GRID: dict[str, str] = {}


_CARD_ONLY_CACHE: dict = {"mtime": object()}  # {mtime, dxcc_band, grid_band} — card→LoTW upgrade targets


def _card_only_slots() -> dict:
    """Band-slots held by paper CARD (QRZ QSL_RCVD=Y) but NOT LoTW-credited — the
    pending 'submit for a card-check' slots, which double as the card→LoTW upgrade
    targets (a LoTW op there earns the credit for free). Cached on worked_state
    mtime. A card isn't ARRL credit until checked and QRZ's flag is unverified, so
    these never count toward the confirmed total — they're pending only."""
    mt = getattr(_worked, "_mtime", None) if _worked else None
    if _CARD_ONLY_CACHE.get("mtime") != mt:
        dxcc_b, grid_b = set(), set()
        if _worked:
            conf_d = getattr(_worked, "confirmed_dxcc_band", set())   # LoTW-credited
            conf_g = getattr(_worked, "confirmed_grid_band", set())
            for q in getattr(_worked, "qsos", []):
                if (q.get("qsl_rcvd", "").upper() not in ("Y", "V")
                        or q.get("lotw_qsl_rcvd", "").upper() in ("Y", "V")):
                    continue
                b = (q.get("band") or "").strip().lower()
                if not b:
                    continue
                d = (q.get("dxcc") or "").strip()
                if d and (d, b) not in conf_d:
                    dxcc_b.add((d, b))
                g = (q.get("grid") or "")[:4].upper()
                if g and (g, b) not in conf_g:
                    grid_b.add((g, b))
        _CARD_ONLY_CACHE.update({"mtime": mt, "dxcc_band": dxcc_b, "grid_band": grid_b})
    return _CARD_ONLY_CACHE


def add_spot(spot, cluster_name, calling_me=False):
    band = dxcluster.freq_to_band(spot.freq_khz)
    if not band:
        return
    # Drop spots from misconfigured-skimmer placeholder callsigns. N0CALL is the
    # convention-standard "I forgot to set my callsign" string. Anything containing
    # it is unverifiable — no real grid, no real location, no way to filter on distance.
    if "N0CALL" in (spot.spotter or "").upper():
        return
    # Suppress our own home skimmer's cluster spots (contest junk). Scoped to
    # non-WSJTX-LOCAL sources so genuine local WSJT-X decodes are never dropped.
    if (EXCLUDE_LOCAL_SKIMMER and cluster_name != "WSJTX-LOCAL"
            and (spot.spotter or "").upper() in LOCAL_SKIMMER_SPOTTERS):
        return
    mode = spot.mode or dxcluster.infer_mode(spot.freq_khz, REGION) or "UNK"
    key = _spot_dedup_key(band, mode, spot.freq_khz, spot.dx_call)

    # Source-precedence dedup. If we already have this spot from a higher-priority
    # source (our own WSJT-X or SparkGap), don't overwrite it with a lower-priority
    # external one. Local-source spots are higher fidelity (no propagation hop, no
    # third-party decoding) and the operator should always see those instead of
    # cluster duplicates. SOURCE_PRIORITY is defined at the top of this module.
    new_priority = SOURCE_PRIORITY.get(cluster_name, SOURCE_PRIORITY_DEFAULT)
    with _lock:
        existing = _cache.get(key)
        if existing is not None:
            existing_priority = SOURCE_PRIORITY.get(
                existing.get("source", ""), SOURCE_PRIORITY_DEFAULT)
            if new_priority < existing_priority:
                # A higher-priority source (e.g. our local WSJT-X) owns this entry.
                # Keep it ONLY while that source is genuinely still producing it —
                # otherwise its freq / audio offset / click-to-tune match data are
                # frozen at the last real local decode while the station moved or
                # faded, leaving a "fresh-looking" zombie that points stale.
                #
                # Authoritative iff BOTH:
                #   (a) updated by its own source within LOCAL_SPOT_FRESH_SEC, and
                #   (b) for WSJTX-LOCAL, a WSJT-X instance is still on this band
                #       (a retuned slice — SliceB 17m -> 20m — stops decoding its
                #       old band, so those entries must hand off).
                # Note we do NOT refresh ts here: ts must track the entry's own
                # source so staleness is detectable. If it goes stale, fall through
                # and let the lower-priority spot overwrite — demoting to the
                # cluster's live freq + honest source instead of a zombie local.
                fresh = (time.time() - existing.get("ts", 0)) < LOCAL_SPOT_FRESH_SEC
                band_live = (
                    existing.get("source") != "WSJTX-LOCAL"
                    or _wsjtx_state_for_band(existing.get("band", "")) is not None
                )
                if fresh and band_live:
                    return

    # Distance is computed against the SPOTTER's QTH (where the listener is),
    # not the DX's QTH (where the rare station is). If a spotter near you
    # hears it, propagation suggests you might too — that's the useful filter
    # for "what can I work right now."
    #
    # If we can't verify the spotter's grid (not in QRZ cache, no grid set
    # in their QRZ profile, etc.), drop the spot at ingest. We can't filter
    # what we can't measure, and unverifiable spotters correlate with junk
    # (FG1G/4/30 spotting EU on 2m, etc.). spotter_distance_mi() queues the
    # callsign for active QRZ lookup as a side effect, so subsequent spots
    # from a real-but-unresolved spotter will pass once the lookup completes.
    #
    # *-LOCAL sources bypass this check — those are us by definition, the
    # "spotter" field is a slice label or skimmer ID rather than a QRZ-resolvable
    # callsign, and distance is always 0 (we're at our own QTH).
    if cluster_name.endswith("-LOCAL"):
        distance_mi = 0
    else:
        distance_mi = spotter_distance_mi(spot.spotter)
        # distance_mi is None when the spotter has no resolvable grid (cold QRZ
        # cache, no creds, or no home grid set). Only drop on that in strict mode;
        # otherwise keep the spot with unknown distance so a fresh install still
        # shows a populated roster.
        if distance_mi is None and REQUIRE_SPOTTER_GRID:
            return

    # cty.dat enrichment for the DX call (entity name doubles as the
    # bridge to your logbook's `country` field)
    country = continent = cq_zone = itu_zone = dxcc_num = ""
    if _cty:
        e = _cty.lookup(spot.dx_call)
        if e:
            country = e.entity or ""
            continent = e.continent or ""
            cq_zone = str(e.cq_zone) if e.cq_zone is not None else ""
            itu_zone = str(e.itu_zone) if e.itu_zone is not None else ""
            dxcc_num = str(e.dxcc) if e.dxcc else ""

    # CQ DX Marathon need (WAE-aware entity + zone vs this year's worked sets)
    marathon = _marathon_status(dxmarathon.entity_id(spot.dx_call, _cty) if _cty else None,
                                dxmarathon.zone(spot.dx_call, _cty) if _cty else None)

    # WAE (Worked All Europe) need — only pills when NOT yet confirmed (high-signal).
    wae_status, wae_name = _wae_spot_status(spot.dx_call)

    # Effective grid — never REGRESS to blank. FT8 carries the grid only in a
    # CQ / grid-reply; mid-QSO messages (reports, R-15, RR73, 73) have none, so a
    # later decode of the same station (same cache key) would otherwise wipe the
    # grid we already deduced from its CQ. Precedence: this decode's grid → the
    # grid we already cached for this call (a prior grid-bearing decode) → the
    # QRZ-cached grid (covers cluster spots that never carry one).
    # The grid a station actually TRANSMITTED must beat any QRZ home-grid lookup,
    # so a rover who drops out of his CQ into report exchanges keeps showing the
    # grid he's really in (e.g. N7PHY in DN38) instead of "reverting" to his QRZ
    # home grid. Precedence: this decode's grid → grid cached for this exact dedup
    # key → last grid we EVER decoded for this call (his real, last-spotted grid) →
    # QRZ home grid (last resort, and NEVER for portables where it's just wrong).
    _dxc = (spot.dx_call or "").upper()
    eff_grid = _clean_grid(spot.grid)
    if not eff_grid:
        with _lock:
            prev = _cache.get(key)
            if prev:
                eff_grid = _clean_grid(prev.get("grid", ""))
    if not eff_grid and _dxc:
        eff_grid = _LAST_GRID.get(_dxc, "")          # last grid actually decoded — beats QRZ for rovers
    if not eff_grid and "/" not in _dxc:             # QRZ home grid only for non-portables
        with _qrz_cache_lock:
            eff_grid = _clean_grid(_qrz_cache.get(spot.dx_call, ""))
    if eff_grid and _dxc:
        _LAST_GRID[_dxc] = eff_grid

    # Worked/needed status (against your QRZ logbook)
    call_status = "new"
    dxcc_band_status = "new"
    dxcc_band_mode_status = "new"
    dxcc_band_modeclass_status = "new"
    dxcc_modeclass_status = "new"
    modeclass = mode_class(mode) if mode else ""
    grid_band_status = "new"
    if _worked:
        call_status = _worked.call_band_status(spot.dx_call, band)
        if country:
            # Number-keyed (LoTW ground truth, collapses WAE splits) UNION name.
            dxcc_band_status = _worked.entity_band_status(dxcc_num, country, band)
            if mode:
                dxcc_band_mode_status = _worked.country_band_mode_status(country, band, mode)
                dxcc_band_modeclass_status = _worked.country_band_modeclass_status(country, band, modeclass)
                dxcc_modeclass_status = _worked.country_modeclass_status(country, modeclass)
        if eff_grid:
            grid_band_status = _worked.grid_band_status(eff_grid, band)

    # WAJA (JARL) — advisory prefecture pill for JA stations. Prefecture is
    # resolved best-effort from QRZ addr2 (cached/looked-up async); unknown or
    # unresolvable -> waja_status None -> no pill. The award itself is credited
    # from the logged QSO's STATE/CNTY, not from this.
    waja_pref, waja_status = ("", None)
    if country == "Japan":
        waja_pref, waja_status = _ja_pref_for_spot(spot.dx_call)

    with _lock:
        # Nearest-spotter-wins. The local-spotter radius filter asks "did a
        # spotter NEAR me hear this?" — and once one did, that's a sticky fact for
        # the spot's life. A DX station (e.g. JA) is reported by many spotters at
        # different distances; without this, each re-spot overwrote distance_mi
        # with the latest spotter's distance, so a far re-spot would bump a
        # near-spotted station back outside the radius and it would vanish from
        # view mid-life. So: on a same-tier re-spot by a FARTHER spotter, keep the
        # nearer spotter's view (distance/spotter/snr) and just refresh recency —
        # the station is still active. A nearer (or higher-priority, i.e. local)
        # re-spot falls through and replaces the entry as before.
        existing = _cache.get(key)
        if existing is not None:
            ep = SOURCE_PRIORITY.get(existing.get("source", ""), SOURCE_PRIORITY_DEFAULT)
            ed = existing.get("distance_mi")
            if new_priority == ep and ed is not None and (distance_mi is None or distance_mi > ed):
                existing["ts"] = time.time()
                _cache.move_to_end(key)
                return
        # FFMA grid rarity (Tier 0, global): only meaningful on 6m (FFMA is a 6m award).
        ffma_rarity = _FFMA_RARITY.get(eff_grid[:4].upper()) if (band == "6m" and eff_grid) else None
        ffma_rank = _FFMA_RANK.get(eff_grid[:4].upper()) if (band == "6m" and eff_grid) else None
        # "Scream" = a top-N most-wanted grid we still NEED. Rank drives the trigger
        # only; the badge/push show just the trophy + the raw pct_needed — no rank,
        # no tier (FFMA rarity is source-dependent, so any exact position overclaims).
        _scream = bool(ffma_rank and ffma_rank <= SCREAM_TOP_N and grid_band_status == "new")
        heard_me = psk_heard.heard(spot.dx_call)   # this station reported decoding ME to PSKReporter
        # Card→LoTW upgrade: this slot is confirmed by paper card ONLY (no LoTW) AND
        # this op is a LoTW user → working them earns LoTW credit for free, sparing a
        # card-check. Quiet 📇 badge; counts as a "want" in show-wanted mode.
        _lotw_days = lotw_activity.days_since_upload(spot.dx_call)
        _co = _card_only_slots()
        _card_upgrade = bool(_lotw_days is not None and band and (
            (dxcc_num and (dxcc_num, band) in _co["dxcc_band"])
            or (eff_grid and band in VUCC_BANDS  # grid awards (FFMA/VUCC) are VHF+ only
                and (eff_grid[:4].upper(), band) in _co["grid_band"])))
        # Beacon spot? /B callsign, or an RBN/skimmer BEACON-tagged comment
        # (catches NCDXF beacons like KH6RS/NS9RC that don't carry a /B). Just
        # a flag — nothing downstream drops it; the live view's Beacons toggle
        # decides whether to show them.
        _is_beacon = (spot.dx_call or "").upper().endswith("/B") \
            or "BEACON" in (spot.comment or "").upper()
        _cache[key] = {
            "ts": time.time(),
            "band": band,
            "mode": mode,
            "freq_khz": spot.freq_khz,
            "dx_call": spot.dx_call,
            "spotter": spot.spotter or "",
            "snr": spot.snr,
            "grid": eff_grid,
            "distance_mi": distance_mi,
            "bearing": bearing_to_grid(eff_grid),           # great-circle heading HOME->DX grid (deg true) — for the beam/rotor; None if no grid

            "country": country,
            "dxcc": dxcc_num,
            "dxcc_rank": (_DXCC_RARITY.get(dxcc_num) if dxcc_num else None),  # Club Log Most Wanted rank (lower=rarer) or None
            "lotw_days": _lotw_days,                         # days since last LoTW upload, or None if not a LoTW user
            "card_upgrade": _card_upgrade,                   # slot held by paper card only + this op uses LoTW → work them to upgrade card→LoTW (quiet 📇 badge)
            "calling_me": calling_me,                       # this station is transmitting MY callsign right now (directed at me) — bypasses filters, red highlight
            "marathon": marathon,                           # CQ DX Marathon need this year: 'DXCC'|'CQz'|'DX+CQz'|None
            "wae_status": wae_status,                        # WAE need: 'new'|'worked'|'confirmed'|None
            "wae_name": wae_name,                            # WAE country name (pill tooltip)
            "ffma_rarity": ffma_rarity,                     # FFMA grid rarity (6m only): {pct_needed,leaders_needing,tier} or None
            "ffma_rank": ffma_rank,                          # FFMA most-wanted rank (source-dependent; kept for sorting/debug, NOT shown as an exact position)
            "ffma_scream": _scream,                          # top-N most-wanted AND still needed → high-priority scream (trophy + % badge/push)
            "ffma_tier": _ffma_rework_tier(band, eff_grid, spot.dx_call),  # 6m re-work flag: 'dead'/'ghost' worked-but-unconfirmed FFMA grid, else None
            "heard_me": heard_me,                           # this station reported decoding ME to PSKReporter (eye badge) or None
            "continent": continent,
            "cq_zone": cq_zone,
            "itu_zone": itu_zone,
            "call_status": call_status,                     # 'new' | 'worked' | 'confirmed'
            "dxcc_band_status": dxcc_band_status,           # same enum, scoped to country+band (mixed-mode, ARRL Challenge / DXCC-Mixed)
            "dxcc_band_mode_status": dxcc_band_mode_status, # scoped to country+band+literal-mode (e.g. country+band+FT8)
            "dxcc_band_modeclass_status": dxcc_band_modeclass_status,  # country+band+ARRL-class — personal goal (entity×band×mode), off by default
            "dxcc_modeclass_status": dxcc_modeclass_status,  # country+ARRL-class, ANY band — the real ARRL mode DXCC (CW/Phone/Digital)
            "modeclass": modeclass,                         # CW | Phone | Digital | Other — derived from mode_class(mode)
            "grid_band_status": grid_band_status,           # scoped to grid×band (FFMA on 6m, VUCC on 2m+)
            "waja_pref": waja_pref,                          # JA prefecture code ("01".."47") or "" — for the WAJA pill
            "waja_status": waja_status,                      # 'new'|'worked'|'confirmed' or None (no pill)
            "comment": spot.comment[:60] if spot.comment else "",
            "is_beacon": _is_beacon,                         # /B call or BEACON-tagged — hidden unless the Beacons toggle is on
            "time_utc": spot.time_utc,
            "source": cluster_name,                         # WSJTX-LOCAL / SPARKGAP-LOCAL / GOCLUSTER / external — drives precedence dedup
            "audio_offset_hz": getattr(spot, "audio_offset", 0) or 0,  # baseband audio offset (set for WSJT-X-sourced FT8 spots)
        }
        # keep newest, drop oldest if over cap
        _cache.move_to_end(key)
        while len(_cache) > MAX_SPOTS:
            _cache.popitem(last=False)

    # Phase 2 Flex integration: queue this spot for panadapter injection if
    # the band has an active slice and the mode isn't FT8/FT4. The worker
    # drains the queue at a rate limit that keeps SmartSDR's API channel
    # well clear of the saturation point that caused the original audio
    # dropouts in GTBridge.
    _maybe_queue_flex_inject(_cache[key])

    # Pushover: evaluate this finalized spot against the alert matrix (no-op
    # unless configured + creds present; sends off-thread).
    _maybe_alert(_cache.get(key), calling_me)

    # Re-broadcast to the SDC / DX-cluster telnet feed, applying the same tiered
    # local-spotter radius as the browser's "Local spotters only" toggle. By
    # this point distance_mi is always numeric — 0 for *-LOCAL sources, verified
    # miles otherwise (unverifiable/too-far spotters were dropped at ingest
    # above) — so a single <= comparison reproduces the UI filter exactly.
    # Runs on the event-loop thread (add_spot is driven by the async on_spot /
    # WSJT-X paths), so the non-blocking writer.write() calls are loop-safe.
    if _telnet_feed is not None and distance_mi <= _telnet_feed_radius_mi(band):
        _telnet_feed.broadcast_spot(spot)


def _persist_peer_group():
    """Write PEER_GROUP back to config.json so live edits from /peers survive a
    restart. Read-modify-write to leave the rest of the config untouched."""
    try:
        cfg = json.loads(_CONFIG_PATH.read_text())
        cfg["peer_group"] = sorted(PEER_GROUP)
        _CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
    except Exception as e:
        log.warning("peer_group persist failed: %s", e)


def _add_peer(call):
    call = (call or "").strip().upper()
    if not call or not _looks_like_call(call):
        return {"ok": False, "error": "not a valid callsign"}
    with _peer_group_lock:
        PEER_GROUP.add(call)
        _persist_peer_group()
    return {"ok": True, "peer_group": sorted(PEER_GROUP)}


def _remove_peer(call):
    call = (call or "").strip().upper()
    with _peer_group_lock:
        PEER_GROUP.discard(call)
        _persist_peer_group()
    with _peer_activity_lock:
        _peer_activity.pop(call, None)
    return {"ok": True, "peer_group": sorted(PEER_GROUP)}


def _update_peer_activity(message, freq_khz, snr, glyph):
    """If this decode was TRANSMITTED by a tracked peer (FROM-call in PEER_GROUP),
    record what they're doing for the /peers page. FT8 form is "TO FROM exch" (or
    "CQ FROM grid"): sender is token 2, who they're working is token 1. Works for
    any peer you can hear — no cooperation or Grayline install on their end, it's
    your own RX."""
    if not PEER_GROUP:
        return
    mp = message.strip().split()
    if len(mp) < 2:
        return
    to_call = mp[0].upper()               # "CQ"/"QRZ" or the station they're working
    sender = mp[1].upper()                # the FROM-call = the peer
    if sender not in PEER_GROUP:
        return
    with _peer_activity_lock:
        _peer_activity[sender] = {
            "working": to_call,
            "exchange": mp[2].upper() if len(mp) >= 3 else "",
            "message": message.strip(),
            "freq_khz": round(freq_khz, 1), "snr": snr,
            "mode": {"~": "FT8", "+": "FT4"}.get(glyph or "", "FT8"),
            "band": dxcluster.freq_to_band(freq_khz) or "", "ts": time.time(),
        }


def _synthesize_peer_spots():
    """Turn local-peer PSKReporter receptions into Live-view spots. Each DX a
    peer hears becomes a DXSpot with the CLOSEST peer as the spotter (source
    "PEER"), fed through the SAME add_spot() dedup as cluster spots. So it slots
    into the local-spotter view (a peer is local by construction), loses to our
    own WSJT-X decode, beats a far cluster re-spot for display, and falls back
    gracefully when the peer stops hearing it — the peer entry ages out of
    all_heard, synthesis stops re-adding, and the spot expires on the normal
    digital TTL. Each cycle re-adds only on a genuinely fresh reception (<=
    SPOT_TTL_DIGITAL), so it is a real re-observation, NOT the ts-refresh
    anti-pattern the dedup warns against."""
    hhmm = time.strftime("%H%M", time.gmtime())
    for h in peer_copies.all_heard(max_age_sec=SPOT_TTL_DIGITAL):
        if not h.get("freq_khz"):
            continue  # no freq -> no click-to-tune; not a useful spot
        snr = h.get("snr")
        via = h["spotter"]
        spot = dxcluster.DXSpot(
            spotter=via,
            freq_khz=h["freq_khz"],
            dx_call=h["dx_call"],
            comment=(f"peer-copy {snr}dB via {via}" if snr is not None
                     else f"peer-copy via {via}"),
            time_utc=hhmm,
            mode=(h.get("mode") or None),
            snr=snr,
            grid=(h.get("dx_grid") or None),
        )
        add_spot(spot, "PEER")


def _peer_spot_loop():
    while True:
        try:
            _synthesize_peer_spots()
        except Exception as e:
            log.warning("peer-spot synthesis error: %s", e)
        time.sleep(20)


def purge_loop():
    while True:
        time.sleep(PURGE_INTERVAL)
        now = time.time()
        with _lock:
            stale = [
                k for k, v in _cache.items()
                if now - v["ts"] > (SPOT_TTL_DIGITAL if v.get("modeclass") == "Digital" else SPOT_TTL)
            ]
            for k in stale:
                del _cache[k]


def psk_heard_loop():
    """Poll PSKReporter for 'who heard MY_CALL' every ~5 min and refresh the eye on
    every cached spot. Only lights up while you've been transmitting and decoded."""
    while True:
        try:
            psk_heard.refresh(CALLSIGN)
            with _lock:
                for s in _cache.values():
                    s["heard_me"] = psk_heard.heard(s["dx_call"])
        except Exception as e:
            log.warning("psk_heard_loop error: %s", e)
        time.sleep(psk_heard.POLL_SEC)


def snapshot():
    with _lock:
        rows = list(_cache.values())
    return rows


# ---------------- FFMA grid list (CONUS-48, ARRL canonical) ----------------
def _load_ffma_grids() -> list[str]:
    try:
        path = Path(__file__).parent / "data" / "ffma_grids.json"
        return json.loads(path.read_text())["grids"]
    except Exception as e:
        log.warning("FFMA grid list unavailable (%s); FFMA scope will not function", e)
        return []


_FFMA_GRIDS = _load_ffma_grids()
_FFMA_GRID_SET = frozenset(g.upper() for g in _FFMA_GRIDS)
log.info("FFMA grid list loaded: %d grids", len(_FFMA_GRIDS))


def _load_ffma_rarity() -> dict:
    """Per-grid FFMA rarity (Tier 0): {GRID: {pct_needed, leaders_needing, tier}}.
    Authoritative source = N7PHY's FFMA Leader Board (% of 400+-confirmed leaders
    who still need each grid). Location-AGNOSTIC global rarity — the universal
    default everyone ships with; the HOME_GRID reachability overlay is Tier 1."""
    try:
        path = Path(__file__).parent / "data" / "ffma_rarity.json"
        return json.loads(path.read_text()).get("grids", {})
    except Exception as e:
        log.warning("FFMA rarity data unavailable (%s); rarity badge disabled", e)
        return {}


_FFMA_RARITY = {k.upper(): v for k, v in _load_ffma_rarity().items()}
log.info("FFMA rarity loaded: %d grids (%d rare, %d uncommon)",
         len(_FFMA_RARITY),
         sum(1 for v in _FFMA_RARITY.values() if v.get("tier") == "rare"),
         sum(1 for v in _FFMA_RARITY.values() if v.get("tier") == "uncommon"))

# --- TOP-WANTED "scream" ranking ---------------------------------------------
# Rank every FFMA grid by global rarity (pct_needed, desc) so rank 1 = the single
# most-wanted grid in the award. The top SCREAM_TOP_N most-wanted grids we still
# NEED earn a high-priority phone push + a distinct pulsing badge — rarest grids
# on the board, brutally narrow window (CN75 = #2, worked via a 100 W Moxon at
# -24 dB and gone in minutes). Recomputed on every rarity reload.
SCREAM_TOP_N = int(CONFIG.get("scream_top_n", 25))


def _compute_ffma_ranks(rarity: dict) -> dict:
    ordered = sorted(
        (g for g, v in rarity.items() if v.get("pct_needed") is not None),
        key=lambda g: rarity[g].get("pct_needed") or 0.0, reverse=True)
    return {g: i + 1 for i, g in enumerate(ordered)}


_FFMA_RANK = _compute_ffma_ranks(_FFMA_RARITY)

# mtime of data/ffma_rarity.json when last loaded, so the reload loop can pick up
# the daily gridzilla_ffma_fetch.py cron rewrite without a server restart.
try:
    _FFMA_RARITY_MTIME = (Path(__file__).parent / "data" / "ffma_rarity.json").stat().st_mtime
except OSError:
    _FFMA_RARITY_MTIME = 0.0


def _maybe_reload_ffma_rarity() -> bool:
    """If the daily cron (gridzilla_ffma_fetch.py) rewrote data/ffma_rarity.json,
    reload the in-memory map and recompute the HOME_GRID reachability overlay.
    mtime-gated, so a no-change tick is one stat() call. Returns True on reload."""
    global _FFMA_RARITY, _FFMA_RARITY_MTIME, _FFMA_RANK
    path = Path(__file__).parent / "data" / "ffma_rarity.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return False
    if mtime == _FFMA_RARITY_MTIME:
        return False
    _FFMA_RARITY = {k.upper(): v for k, v in _load_ffma_rarity().items()}
    _FFMA_RANK = _compute_ffma_ranks(_FFMA_RARITY)
    _augment_ffma_reachability()   # re-overlay distance/es_band/personal_tier
    _FFMA_RARITY_MTIME = mtime
    log.info("FFMA rarity reloaded from disk: %d grids (%d rare, %d uncommon)",
             len(_FFMA_RARITY),
             sum(1 for v in _FFMA_RARITY.values() if v.get("tier") == "rare"),
             sum(1 for v in _FFMA_RARITY.values() if v.get("tier") == "uncommon"))
    return True


def _es_reach(distance_mi):
    """6m Es reachability for a distance from HOME_GRID -> (band, factor).
    Single-hop Es is the easy bread-and-butter (~450-1400mi); too-close grids the
    Es SKIPS (need scatter -> harder); far needs double/multi-hop (rarer geometry).
    factor <1 = easier than the global number for your QTH, >1 = harder."""
    d = distance_mi
    if d < 450:    return ("scatter (too close)", 1.4)   # Es overshoots; scatter only
    if d <= 1400:  return ("single-hop Es", 0.7)          # the sweet spot
    if d <= 1700:  return ("single-hop edge", 1.0)
    if d <= 2600:  return ("double-hop Es", 1.4)
    return ("multi-hop", 1.8)


def _augment_ffma_reachability():
    """Tier 1: overlay HOME_GRID reachability onto the global rarity. Computed from
    CONFIG['home_grid'] (NOT hardcoded) so it personalizes for any user. Adds
    distance_mi / es_band / personal_pct / personal_tier to each grid's record."""
    if not HOME_LATLON:
        return
    hlat, hlon = HOME_LATLON
    for grid, rec in _FFMA_RARITY.items():
        c = maidenhead_to_latlon(grid)
        if not c:
            continue
        d = round(haversine_miles(hlat, hlon, c[0], c[1]))
        band, factor = _es_reach(d)
        pp = min(100.0, round((rec.get("pct_needed") or 0) * factor, 1))
        rec["distance_mi"] = d
        rec["es_band"] = band
        rec["personal_pct"] = pp
        rec["personal_tier"] = "rare" if pp >= 30 else ("uncommon" if pp >= 10 else "common")


_augment_ffma_reachability()
log.info("FFMA reachability overlay computed from %s", HOME_GRID or "(no home grid)")


def _load_dxcc_rarity() -> dict:
    """{dxcc_number(str): most-wanted rank(int)} from Club Log's public Most
    Wanted list (cached in data/dxcc_rarity.json as {rank: dxcc#}). Lower rank
    = rarer. Keyed by ARRL DXCC number so it joins straight onto spot['dxcc']."""
    try:
        path = Path(__file__).parent / "data" / "dxcc_rarity.json"
        rank2num = json.loads(path.read_text())
        return {str(num): int(rank) for rank, num in rank2num.items()}
    except Exception as e:
        log.warning("DXCC rarity list unavailable (%s); rarity badges off", e)
        return {}


_DXCC_RARITY = _load_dxcc_rarity()
log.info("DXCC rarity list loaded: %d entities", len(_DXCC_RARITY))


def _load_dxcc_names() -> dict:
    """{dxcc_number(str): entity name} from cty.csv (col0=prefix, col1=name,
    col2=dxcc code). Skips '*'-prefixed WAE/non-DXCC rows so the real DXCC
    entity name wins (Asiatic Turkey, not European Turkey, for 390)."""
    names = {}
    try:
        path = Path(__file__).parent / "cty.csv"
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            p = line.split(",")
            if len(p) >= 3 and not p[0].startswith("*"):
                try:
                    names[str(int(p[2]))] = p[1].strip()
                except ValueError:
                    pass
    except Exception as e:
        log.warning("cty.csv entity names unavailable (%s)", e)
    return names


_DXCC_NAME = _load_dxcc_names()


# ---------------- Award dashboard (band × award × mode drill-down) ----------------
# Generalizes the FFMA tab: one config table + one /api/award endpoint reading the
# pre-computed worked_state classification API. See docs/award_dashboard_spec.md.
_AWARD_DEFS = {
    "dxcc": {"name": "DXCC", "family": "entity", "bands": "all", "modes": True,  "target": 100},
    "was":  {"name": "WAS",  "family": "state",  "bands": "all", "modes": False, "target": 50},
    "vucc": {"name": "VUCC", "family": "grid",   "bands": "vhf", "modes": False, "target": 100},
    "ffma": {"name": "FFMA", "family": "grid",   "bands": "6m",  "modes": False, "target": 488,
             "overlay": "ffma"},
}
_AWARD_BANDS = ["160m", "80m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "2m", "70cm"]
_AWARD_VHF = {"6m", "4m", "2m", "1.25m", "70cm", "33cm", "23cm", "13cm", "9cm", "6cm", "3cm"}
_AWARD_MODECLASS = {"all": "Mixed", "cw": "CW", "digital": "Digital", "phone": "Phone"}
_AWARD_STATES_50 = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV",
    "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX",
    "UT", "VT", "VA", "WA", "WV", "WI", "WY"]


def _award_applies(award, band):
    cfg = _AWARD_DEFS.get(award)
    if not cfg:
        return False
    b = cfg["bands"]
    return b == "all" or (b == "vhf" and band in _AWARD_VHF) or b == band


def _award_config_json():
    """Award list + per-award applicable bands, for the page's dropdowns."""
    awards = {}
    for a, cfg in _AWARD_DEFS.items():
        awards[a] = {"name": cfg["name"], "family": cfg["family"], "modes": cfg["modes"],
                     "target": cfg["target"], "overlay": cfg.get("overlay"),
                     "bands": [b for b in _AWARD_BANDS if _award_applies(a, b)],
                     "rollup": cfg["family"] == "entity"}  # entity awards get an all-band rollup
    return json.dumps({"awards": awards, "bands": _AWARD_BANDS})


def _pending_card_slots(fam, band):
    """slot-id → (label, call, qso_date) for card-in-hand (QRZ QSL_RCVD=Y) QSOs on
    this band whose slot is NOT LoTW-credited — the cards to turn in for a card-check.
    A card isn't ARRL credit until checked, and QRZ's flag is unverified, so this is a
    verify/submit list, NOT part of the confirmed count. Keyed like the award items."""
    out = {}
    if not _worked:
        return out
    conf = {"entity": getattr(_worked, "confirmed_dxcc_band", set()),
            "state":  getattr(_worked, "confirmed_state_band", set()),
            "grid":   getattr(_worked, "confirmed_grid_band", set())}.get(fam, set())
    for q in getattr(_worked, "qsos", []):
        if (q.get("band") or "").strip().lower() != band:
            continue
        if (q.get("qsl_rcvd", "").upper() not in ("Y", "V")
                or q.get("lotw_qsl_rcvd", "").upper() in ("Y", "V")):
            continue
        if fam == "entity":
            sid = (q.get("dxcc") or "").strip()
        elif fam == "state":
            sid = (q.get("state") or "").strip().upper()
        else:
            sid = (q.get("grid") or "")[:4].upper()
        if not sid or sid in out or (sid, band) in conf:
            continue   # blank, dup, or the slot is already LoTW-credited (no card needed)
        label = _DXCC_NAME.get(sid, sid) if fam == "entity" else sid
        out[sid] = (label, q.get("call", "") or "", q.get("qso_date", "") or "")
    return out


def _award_payload(band, award, mode):
    cfg = _AWARD_DEFS.get(award)
    band = (band or "").strip().lower()
    mode = (mode or "all").strip().lower()
    if not cfg:
        return {"error": "unknown award"}
    if not _worked:
        return {"error": "not ready", "items": [], "counts": {}}
    fam = cfg["family"]
    modeclass = _AWARD_MODECLASS.get(mode, "Mixed") if cfg["modes"] else "Mixed"

    # All-band rollup for entity awards = the 10-band DXCC grail cockpit.
    if band in ("all", "") and fam == "entity":
        rows = []
        for b in _AWARD_BANDS:
            if modeclass == "Mixed":
                n = sum(1 for num, nm in _DXCC_NAME.items()
                        if _worked.entity_band_status(num, nm, b) == "confirmed")
            else:
                n = sum(1 for nm in _DXCC_NAME.values()
                        if _worked.country_band_modeclass_status(nm, b, modeclass) == "confirmed")
            rows.append({"band": b, "confirmed": n})
        # POOLED total = the REAL award grain: distinct entities on this mode, ANY band
        # (DXCC / DXCC-CW / DXCC-Phone / DXCC-Digital), target 100.
        if modeclass == "Mixed":
            pooled = len(getattr(_worked, "confirmed_dxcc", set()))
        else:
            _names = set(_DXCC_NAME.values())
            pooled = sum(1 for nm in _names if _worked.country_modeclass_status(nm, modeclass) == "confirmed")
        return {"award": award, "band": "all", "mode": mode, "family": "rollup",
                "target": cfg["target"], "name": cfg["name"], "rows": rows,
                "pooled": pooled, "modeclass": modeclass}

    counts = {"confirmed": 0, "worked": 0, "new": 0}
    items = []

    def add(iid, label, status, extra=None):
        counts[status] = counts.get(status, 0) + 1
        d = {"id": iid, "label": label, "status": status}
        if extra:
            d.update(extra)
        items.append(d)

    if fam == "entity":
        for num, name in sorted(_DXCC_NAME.items(), key=lambda kv: kv[1]):
            st = (_worked.entity_band_status(num, name, band) if modeclass == "Mixed"
                  else _worked.country_band_modeclass_status(name, band, modeclass))
            add(num, name, st)
    elif fam == "state":
        cs, ws = _worked.confirmed_state_band, _worked.worked_state_band
        for s in _AWARD_STATES_50:
            k = (s, band)
            st = "confirmed" if k in cs else ("worked" if k in ws else "new")
            add(s, s, st)
    elif award == "ffma":
        for g in _FFMA_GRIDS:
            st = _worked.grid_band_status(g, band)
            rr = _FFMA_RARITY.get(g.upper()) or {}
            add(g, g, st, {"tier": rr.get("tier", "common"), "pct": rr.get("pct_needed", 0)})
    else:  # VUCC — grids seen on this band (no fixed universe; you only show what you have)
        seen = {}
        for (g, b) in _worked.confirmed_grid_band:
            if b == band:
                seen[g] = "confirmed"
        for (g, b) in _worked.worked_grid_band:
            if b == band and g not in seen:
                seen[g] = "worked"
        for g in sorted(seen):
            add(g, g, seen[g])
    out = {"award": award, "band": band, "mode": mode, "family": fam,
           "target": cfg["target"], "name": cfg["name"], "overlay": cfg.get("overlay"),
           "counts": counts, "items": items,
           # per-band + a SPECIFIC mode is NOT a sanctioned award (no per-band-mode DXCC) →
           # show a bare count, not an N/100 with a progress bar toward a fake finish line.
           "no_target": (fam == "entity" and modeclass != "Mixed")}
    out.update(_award_panels(cfg, award, band, modeclass, items))
    out.update(_award_chase(cfg, award, band, modeclass))   # rich pending/ATNO/rares (LoTW forensics)
    if fam == "grid":                                       # rover TQSL grid mismatches — grid-award only
        out["discrepancies"] = [d for d in _build_grid_discrepancies().get("items", [])
                                if d.get("band") == band]
    # Confirmation-source split (ARRL credit provenance): tag each confirmed item
    # ✅LoTW or 📇card, and list cards-to-submit — card-confirmed but NOT yet on
    # LoTW, i.e. the ones needing a physical card-check for DXCC/WAS/VUCC credit.
    # (eQSL is already excluded upstream.) Skipped for per-band+specific-mode,
    # which isn't a sanctioned band slot.
    if not out["no_target"]:
        # Confirmed count is LoTW-only (credited). Cards in hand are NOT ARRL credit
        # until card-checked (and QRZ's qsl_rcvd flag is unverified), so they're a
        # separate pending list — never counted in the confirmed total.
        counts["confirmed_lotw"] = counts.get("confirmed", 0)
        counts["confirmed_card"] = 0
        pend = _pending_card_slots(fam, band)
        out["cards_to_submit"] = [{"id": sid, "label": lbl, "call": cl, "date": dt}
                                  for sid, (lbl, cl, dt) in sorted(pend.items())]
    return out


def _award_item_rarity(fam, award, item_id):
    """(tier, display, sort) — higher sort = rarer. FFMA: %-needed; DXCC: Club Log rank."""
    if award == "ffma":
        info = _FFMA_RARITY.get(item_id) or {}
        p = float(info.get("pct_needed", 0))
        return info.get("tier", "common"), (str(round(p, 1)) + "%" if p else ""), p
    if fam == "entity":
        rk = _DXCC_RARITY.get(item_id)
        if rk:
            return ("rare" if rk <= 100 else "uncommon" if rk <= 250 else "common"), "#" + str(rk), 1e6 - rk
    return "common", "", 0.0


def _award_chase(cfg, award, band, modeclass):
    """Generic version of the FFMA chase for ANY award: pending (with the
    hot/warm/ghost/dead LoTW-forensics prognosis + who-to-nudge + odds), recent
    ATNOs, and rares worked. Reuses the award-agnostic _ffma_conf_tier /
    _ffma_call_tier classifiers; groups the QSO log by the family's item key."""
    fam = cfg["family"]
    conf_grid, conf_dxcc, conf_state = (_worked.confirmed_grid_band,
                                        _worked.confirmed_dxcc_band, _worked.confirmed_state_band)
    states = set(_AWARD_STATES_50)
    item_qsos: dict = {}
    first_ever: dict = {}   # item -> earliest qso_date ACROSS ALL BANDS (for the true-ATNO flag)
    for q in _worked.qsos:
        if (q.get("prop_mode") or "").strip().upper() == "SAT":
            continue
        if fam == "grid":
            key = (q.get("grid") or "").strip().upper()[:4]
            if not key or (award == "ffma" and key not in _FFMA_GRID_SET):
                continue
        elif fam == "state":
            key = (q.get("state") or "").strip().upper()
            if key not in states:
                continue
        else:
            key = (q.get("dxcc") or "").strip()
            if not key:
                continue
        qd = q.get("qso_date", "")
        if qd and (key not in first_ever or qd < first_ever[key]):
            first_ever[key] = qd          # first-ever any band = when this became an ATNO
        b = (q.get("band") or "").strip().lower()
        if b != band:
            continue
        if cfg["modes"] and modeclass != "Mixed" and mode_class(q.get("mode") or "") != modeclass:
            continue
        confirmed = ((key, b) in conf_grid if fam == "grid"
                     else (key, b) in conf_state if fam == "state" else (key, b) in conf_dxcc)
        item_qsos.setdefault(key, []).append((
            qd, (q.get("time_on") or "").zfill(6),
            (q.get("call") or "").strip().upper(), confirmed))

    def lbl(k):
        return _DXCC_NAME.get(k, k) if fam == "entity" else k

    pending, rares, atnos = [], [], []
    for k, recs in item_qsos.items():
        confirmed = any(r[3] for r in recs)
        tier, rdisp, rsort = _award_item_rarity(fam, award, k)
        fd = min(r[0] for r in recs)
        first_call = sorted(recs)[0][2]
        if not confirmed:
            by_call: dict = {}
            for r in recs:
                if r[2]:
                    by_call.setdefault(r[2], []).append(r)
            calls = []
            for c in sorted(by_call, key=lambda cc: max(r[0] for r in by_call[cc]), reverse=True):
                ct, up = _ffma_call_tier(c, by_call[c])
                calls.append({"call": c, "tier": ct, "up": up})
            pending.append({"item": lbl(k), "date": max(r[0] for r in recs), "calls": calls,
                            "multi_op": len(calls) > 1, "tier": tier, "rarity": rdisp,
                            "rsort": rsort, "conf_tier": _ffma_conf_tier(recs)})
        if tier in ("rare", "uncommon"):
            rep = sorted([r for r in recs if r[3]] or recs)[0]
            rares.append({"item": lbl(k), "tier": tier, "rarity": rdisp, "rsort": rsort,
                          "confirmed": confirmed, "call": rep[2], "date": rep[0]})
        atnos.append({"item": lbl(k), "date": fd, "call": first_call, "confirmed": confirmed,
                      "tier": tier, "rarity": rdisp, "rsort": rsort,
                      "ever": fd == first_ever.get(k)})   # true ATNO = first band-slot WAS first-ever
    _ctp = {"dead": 0, "ghost": 1, "warm": 2, "hot": 3}
    pending.sort(key=lambda p: (_ctp.get(p["conf_tier"], 9), -p["rsort"], -int(p["date"] or 0)))
    rares.sort(key=lambda r: -r["rsort"])
    atnos.sort(key=lambda a: a["date"], reverse=True)
    cc = {"hot": 0, "warm": 0, "ghost": 0, "dead": 0}
    for p in pending:
        cc[p["conf_tier"]] = cc.get(p["conf_tier"], 0) + 1
    return {"pending": pending[:40], "rares": rares[:20], "atnos": atnos[:16], "prognosis": cc}


def _award_panels(cfg, award, band, modeclass, items):
    """Latest confirmations, recent ATNOs, and rares-worked for the selected
    award+band+mode — reuses the cached confirmations feed + rarity data."""
    fam = cfg["family"]
    recs = _build_all_confirmations()
    states = set(_AWARD_STATES_50)

    def mode_ok(r):
        return (not cfg["modes"] or modeclass == "Mixed"
                or mode_class(r.get("mode", "")) == modeclass)

    def label(r):
        return (r.get("grid", "") if fam == "grid"
                else r.get("state", "") if fam == "state" else r.get("country", ""))

    def relevant(r):
        if r.get("band") != band or not mode_ok(r):
            return False
        if fam == "grid":
            g = r.get("grid", "")
            return (g.upper() in _FFMA_GRID_SET) if award == "ffma" else bool(g)
        if fam == "state":
            return r.get("state", "") in states
        return bool(r.get("country"))

    rel = [r for r in recs if relevant(r)]
    if fam == "state":                       # state ATNO = earliest confirm per state on this band
        earliest = {}
        for r in rel:                        # feed is newest-first → last write per state = earliest
            earliest[r["state"]] = r["ts"]
        for r in rel:
            r["_new_state"] = earliest.get(r["state"]) == r["ts"]

    def newflag(r):
        return (r.get("new_grid") if fam == "grid"
                else r.get("_new_state") if fam == "state"
                else (r.get("new_band") or r.get("new_dxcc")))

    def kind(r):
        if fam == "grid":
            return "new-grid" if r.get("new_grid") else ""
        if fam == "state":
            return "new-state" if r.get("_new_state") else ""
        return "new-entity" if r.get("new_dxcc") else "new-band" if r.get("new_band") else ""

    confs = [{"label": label(r), "call": r["call"], "date": r["confirm_date"],
              "atno": bool(newflag(r)), "kind": kind(r)} for r in rel[:14]]
    atnos = [{"label": label(r), "call": r["call"], "date": r["confirm_date"], "kind": kind(r)}
             for r in rel if newflag(r)][:14]

    have = [i for i in items if i["status"] in ("confirmed", "worked")]
    rares = []
    if award == "ffma":
        for i in sorted([i for i in have if i.get("pct")], key=lambda x: -x["pct"])[:16]:
            rares.append({"label": i["label"], "rarity": str(i["pct"]) + "%", "status": i["status"]})
    elif fam == "entity":
        for i, rank in sorted([(i, _DXCC_RARITY[i["id"]]) for i in have if i["id"] in _DXCC_RARITY],
                              key=lambda t: t[1])[:16]:
            rares.append({"label": i["label"], "rarity": "#" + str(rank), "status": i["status"]})
    return {"confirmations": confs, "atnos": atnos, "rares": rares}


_AWARDS_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Award Dashboard</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{background:#0b0b0b;color:#ccc;font-family:system-ui,-apple-system,sans-serif;margin:0 auto;padding:12px;max-width:760px}
 a{color:#3fc7e0;text-decoration:none}
 .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:4px 0}
 select{background:#141414;border:1px solid #2a2a2a;border-radius:5px;color:#eee;padding:6px 9px;font:15px inherit}
 .modes{display:flex;border:1px solid #2a2a2a;border-radius:5px;overflow:hidden}
 .modes button{background:#141414;border:0;color:#aaa;padding:6px 11px;cursor:pointer;font:13px inherit}
 .modes button.on{background:#3a3313;color:#f5d76e}
 .modes.off{opacity:.3;pointer-events:none}
 .ff-standing{text-align:center;padding:.5em 0 1em}
 .ff-big{font-size:3.4em;font-weight:800;color:#d4af37;line-height:1;font-variant-numeric:tabular-nums;text-shadow:0 0 12px rgba(212,175,55,.35)}
 .ff-of{font-size:.4em;color:#888;font-weight:600}
 .ff-sub{color:#aaa;font-size:.95em;margin-top:.3em}
 .ff-sub b{color:#f5d76e}
 .ff-src{color:#9a9a9a;font-size:.82em;margin-top:.25em}
 .ff-src b{color:#7fd18a}.ff-src .ff-cardn{color:#e0a83c}
 .ff-bar{height:8px;background:#1a1a1a;border-radius:4px;margin:.7em auto .3em;max-width:34em;overflow:hidden}
 .ff-fill{height:100%;background:linear-gradient(90deg,#6b5a1a,#d4af37);border-radius:4px}
 .ff-pctlabel{color:#777;font-size:.75em}
 .score-card{background:#0a0a0a;border:1px solid #1a1a1a;padding:.4em .6em;margin:0 0 .7em;border-radius:4px}
 .ff-collapse>summary{margin:0;font-size:.85em;color:#ff0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;cursor:pointer;border-bottom:1px solid #222;padding-bottom:.2em;list-style:none}
 .ff-collapse[open]>summary{margin-bottom:.4em}
 .ff-count{float:right;color:#888;font-weight:400;text-transform:none;letter-spacing:0}
 table.ff-table{width:100%;border-collapse:collapse;font-size:.95em;font-variant-numeric:tabular-nums}
 table.ff-table th{font-weight:normal;color:#888;font-size:.78em;text-align:left;border-bottom:1px solid #222;padding:.15em .4em}
 table.ff-table td{padding:.2em .4em;border-bottom:1px solid #141414;text-align:left;vertical-align:baseline}
 .ff-g{font-weight:700;color:#d4af37}
 .ff-when{color:#888;white-space:nowrap}
 .ff-who{color:#ccc}
 .ff-tier{display:inline-block;padding:0 .35em;border-radius:3px;font-size:.72em;font-weight:800}
 .ff-rare{background:#d4af37;color:#1a1a1a}.ff-unc{background:#6b5a1a;color:#f5d76e}.ff-common{background:#1f1f1f;color:#777}
 .ff-conf{color:#4caf50;font-weight:700;font-size:.82em}.ff-pend{color:#e0a83c;font-weight:700;font-size:.82em}
 .ff-newdxcc{color:#7ec8ff;font-weight:700;font-size:.8em}.ff-newffma{color:#8bc34a;font-weight:700;font-size:.8em}.ff-reconf{color:#777;font-size:.8em}
 .ff-odds-good{color:#4caf50;font-size:.8em;font-weight:700;cursor:help}.ff-odds-one{color:#888;font-size:.8em}
 tr.ct-dead td{background:#2a1410}tr.ct-ghost td{background:#241a2a}tr.ct-warm td{background:#241f10}
 .brk{font-weight:600;color:#aaa}
 .ff-empty{color:#6a8d6a;padding:.5em 0;font-size:.9em}
 .rr{display:flex;align-items:center;gap:10px;padding:3px 0}
 .rr .b{width:46px;color:#ccc;font-weight:700}
 .rr .p{flex:1;max-width:400px;height:12px;background:#1a1a1a;border-radius:6px;overflow:hidden}
 .rr .p i{display:block;height:100%;background:linear-gradient(90deg,#6b5a1a,#d4af37)}
 .rr .p i.done{background:#4caf50}
 .rr .n{width:78px;color:#aaa;font-size:12px;font-variant-numeric:tabular-nums}
</style></head>
<body>
<div class="bar">
 <select id="band"></select><select id="award"></select>
 <div class="modes" id="modes"><button data-m="all" class="on">All</button><button data-m="cw">CW</button><button data-m="digital">Digital</button><button data-m="phone">Phone</button></div>
 <a href="/">&larr; spots</a>
</div>
<div id="standing"></div>
<div id="rollup"></div>
<div id="cards"></div>
<script>
let CFG=null, MODE='all', DATA=null;
function opt(v,t){const o=document.createElement('option');o.value=v;o.textContent=t;return o;}
function fillBands(){const s=document.getElementById('band'),cur=s.value;s.innerHTML='';CFG.bands.forEach(b=>s.appendChild(opt(b,b)));s.appendChild(opt('all','All bands (10BDXCC)'));if(cur)s.value=cur;}
function fillAwards(){const band=document.getElementById('band').value,s=document.getElementById('award'),cur=s.value;s.innerHTML='';Object.entries(CFG.awards).forEach(([a,c])=>{const ok=(band==='all')?c.rollup:c.bands.includes(band);if(ok)s.appendChild(opt(a,c.name));});if(cur&&[...s.options].some(o=>o.value===cur))s.value=cur;}
function syncModes(){const a=CFG.awards[document.getElementById('award').value];document.getElementById('modes').classList.toggle('off',!(a&&a.modes));}
function tierBadge(t,r){if(!r)return '';const c=t==='rare'?'ff-rare':t==='uncommon'?'ff-unc':'ff-common';return '<span class="ff-tier '+c+'">'+r+'</span>';}
function sym(t){return ({dead:'\u{1F480}',ghost:'\u{1F47B}',hot:'\u{1F525}',warm:'\u{1F312}'})[t]||'';}
function fmtQ(d){return d&&d.length>=8?(d.slice(4,6)+'-'+d.slice(6,8)):(d||'');}
function fmtISO(d){return d?d.slice(5):'';}
function render(){
  const st=document.getElementById('standing'),rl=document.getElementById('rollup'),cd=document.getElementById('cards');
  st.innerHTML='';rl.innerHTML='';cd.innerHTML='';
  if(!DATA)return;
  if(DATA.family==='rollup'){
    const isMode=(DATA.mode&&DATA.mode!=='all'),ml=isMode?('-'+DATA.mode.toUpperCase()):'';
    const pooled=DATA.pooled||0,done=pooled>=100;
    st.innerHTML='<div class="ff-standing"><div class="ff-big">'+pooled+'<span class="ff-of"> / 100</span></div>'+
      '<div class="ff-sub">DXCC'+ml+' &middot; distinct entities on '+(isMode?DATA.mode.toUpperCase():'any mode')+', <b>any band</b></div>'+
      '<div class="ff-bar"><div class="ff-fill" style="width:'+Math.min(100,pooled)+'%"></div></div>'+
      '<div class="ff-pctlabel">'+(done?'complete ✅ &mdash; the DXCC'+ml+' award':(100-pooled)+' to go')+'</div></div>';
    rl.innerHTML='<div class="ff-sub" style="text-align:center;padding:.3em 0 .5em;color:#666">per-band breakdown '+(isMode?'&mdash; informational (no per-band-'+DATA.mode.toUpperCase()+' award; band slots are any-mode)':'&mdash; the 10-band / Challenge picture, target '+DATA.target+' each')+'</div>'+
      DATA.rows.map(r=>{const st2=!isMode;const p=Math.min(100,Math.round(100*r.confirmed/DATA.target)),dn=r.confirmed>=DATA.target;return '<div class="rr"><span class="b">'+r.band+'</span><span class="p"><i class="'+((dn&&st2)?'done':'')+'" style="width:'+(st2?p:Math.min(100,r.confirmed))+'%"></i></span><span class="n">'+r.confirmed+(st2?(dn?' ✅':' / '+DATA.target):'')+'</span></div>';}).join('');
    return;
  }
  const c=DATA.counts||{},tot=DATA.target||0,have=c.confirmed||0;
  if(DATA.no_target){
    st.innerHTML='<div class="ff-standing"><div class="ff-big">'+have+'</div>'+
      '<div class="ff-sub">'+DATA.name+'-'+DATA.mode.toUpperCase()+' on '+DATA.band+' &middot; '+(c.worked||0)+' worked &middot; confirmed entities</div>'+
      '<div class="ff-pctlabel">count only &mdash; no per-band-'+DATA.mode.toUpperCase()+' award (band slots are any-mode; the real DXCC-'+DATA.mode.toUpperCase()+' is any-band, see "All bands")</div></div>';
  } else {
    const p=(tot?100*have/tot:0),done=have>=tot;
    const cl=c.confirmed_lotw,pc=(DATA.cards_to_submit||[]).length;
    const srcLine=(cl===undefined)?'':'<div class="ff-src">all <b>'+cl+'</b> ✅ LoTW-credited'+(pc>0?(' &middot; <span class="ff-cardn">'+pc+' \u{1F4C7} card'+(pc>1?'s':'')+' pending</span>'):'')+'</div>';
    st.innerHTML='<div class="ff-standing"><div class="ff-big">'+have+'<span class="ff-of"> / '+tot+'</span></div>'+
      '<div class="ff-sub">'+DATA.name+' on '+DATA.band+' &middot; '+(c.worked||0)+' worked &middot; <b>'+Math.max(0,tot-have)+' to go</b></div>'+srcLine+
      '<div class="ff-bar"><div class="ff-fill" style="width:'+Math.min(100,p).toFixed(1)+'%"></div></div>'+
      '<div class="ff-pctlabel">'+p.toFixed(1)+(done?'% &mdash; complete ✅':'% of '+DATA.name)+'</div></div>';
  }
  const cards=[];
  const cf=DATA.confirmations||[];
  if(cf.length){
    const rows=cf.map(c=>'<tr><td class="ff-g">'+c.label+'</td><td class="ff-who">'+c.call+'</td><td>'+(c.kind?'<span class="ff-'+(c.kind==='new-entity'?'newdxcc':'newffma')+'">NEW '+c.kind.replace('new-','').toUpperCase()+'</span>':'<span class="ff-reconf">dupe</span>')+'</td><td class="ff-when">'+fmtISO(c.date)+'</td></tr>').join('');
    cards.push('<details class="score-card ff-collapse"><summary>✅ Latest confirmations <span class="ff-count">last '+cf.length+'</span></summary><table class="ff-table"><tr><th></th><th>via</th><th>what</th><th>when</th></tr>'+rows+'</table></details>');
  }
  const ct=DATA.cards_to_submit||[];
  if(ct.length){
    const rows=ct.map(x=>'<tr><td class="ff-g">'+x.label+'</td><td class="ff-who">'+(x.call||'')+'</td><td class="ff-when">'+(x.date?fmtQ(x.date):'')+'</td></tr>').join('');
    cards.push('<details class="score-card ff-collapse" open><summary>\u{1F4C7} Cards to submit <span class="ff-count">'+ct.length+' pending</span></summary><table class="ff-table"><tr><th></th><th>worked</th><th>when</th></tr>'+rows+'</table><div class="ff-pctlabel" style="margin-top:.3em">Flagged QSL-received in QRZ but NOT on LoTW &mdash; NOT counted in the total (a card isn’t ARRL credit until card-checked). Verify you hold the card, then turn it in. (eQSL excluded.)</div></details>');
  }
  const at=DATA.atnos||[];
  if(at.length){
    const grid=(DATA.family==='grid');
    const title=grid?'\u{1F195} Recent ATNOs':'\u{1F195} New band slots';
    const rows=at.map(a=>'<tr><td class="ff-g">'+a.item+((!grid&&a.ever)?' <span class="ff-newdxcc" title="all-time-new — first EVER on any band">🌍 ATNO</span>':'')+'</td><td>'+tierBadge(a.tier,a.rarity)+'</td><td class="ff-who">'+(a.call||'')+'</td><td class="ff-when">'+fmtQ(a.date)+'</td><td>'+(a.confirmed?'<span class="ff-conf">✅</span>':'<span class="ff-pend">pending</span>')+'</td></tr>').join('');
    cards.push('<details class="score-card ff-collapse"><summary>'+title+' <span class="ff-count">last '+at.length+'</span></summary><table class="ff-table"><tr><th></th><th>rarity</th><th>via</th><th>worked</th><th></th></tr>'+rows+'</table>'+(grid?'':'<div class="ff-pctlabel" style="margin-top:.3em">First worked on '+DATA.band+' (a new band slot). 🌍 ATNO = it was also a brand-new entity on any band.</div>')+'</details>');
  }
  const pd=DATA.pending||[],pr=DATA.prognosis||{};
  if(pd.length){
    const brk='<span class="brk">\u{1F525}'+(pr.hot||0)+' \u{1F312}'+(pr.warm||0)+' \u{1F47B}'+(pr.ghost||0)+' \u{1F480}'+(pr.dead||0)+'</span>';
    const rows=pd.map(x=>{const who=x.calls.map(cc=>sym(cc.tier)+' '+cc.call).join(', ');
      const odds=x.multi_op?'<span class="ff-odds-good" title="any one op uploading confirms it">'+x.calls.length+' ops ✓</span>':'<span class="ff-odds-one">1 op</span>';
      return '<tr class="ct-'+x.conf_tier+'"><td class="ff-g">'+x.item+'</td><td>'+tierBadge(x.tier,x.rarity)+'</td><td class="ff-when">'+fmtQ(x.date)+'</td><td class="ff-who">'+who+'</td><td>'+odds+'</td></tr>';}).join('');
    cards.push('<details class="score-card ff-collapse" open><summary>⏳ Worked &mdash; awaiting confirmation <span class="ff-count">'+pd.length+' &middot; '+brk+'</span></summary><table class="ff-table"><tr><th></th><th>rarity</th><th>last</th><th>who to nudge</th><th>odds</th></tr>'+rows+'</table></details>');
  }
  const rr=DATA.rares||[];
  if(rr.length){
    const rows=rr.map(r=>'<tr><td class="ff-g">'+r.item+'</td><td>'+tierBadge(r.tier,r.rarity)+'</td><td class="ff-who">'+(r.call||'')+'</td><td>'+(r.confirmed?'<span class="ff-conf">✅</span>':'<span class="ff-pend">worked</span>')+'</td></tr>').join('');
    cards.push('<details class="score-card ff-collapse" open><summary>\u{1F3C6} Rares worked <span class="ff-count">'+rr.length+'</span></summary><table class="ff-table"><tr><th></th><th>rarity</th><th>via</th><th></th></tr>'+rows+'</table></details>');
  }
  const gd=DATA.discrepancies||[];
  if(gd.length){
    const rows=gd.map(d=>'<tr class="ff-disc-hot"><td class="ff-g">'+d.logged+'</td><td>'+tierBadge(d.tier,d.pct?(Math.round(d.pct*10)/10+'%'):'')+'</td><td class="ff-who">'+d.call+'</td><td class="ff-when">'+fmtQ(d.date)+'</td><td class="ff-who">credited '+(d.credited||'&mdash;')+'</td></tr>').join('');
    cards.push('<details class="score-card ff-collapse" open><summary>⚠️ Log discrepancies <span class="ff-count">'+gd.length+'</span></summary><table class="ff-table"><tr><th>logged</th><th>rarity</th><th>via</th><th>when</th><th>LoTW credited</th></tr>'+rows+'</table><div class="ff-pctlabel" style="margin-top:.3em">You logged this grid but LoTW credited a DIFFERENT one (rover TQSL mismatch) &mdash; and you don\'t hold the logged grid another way, so it silently costs the award. Ask them to fix &amp; re-upload.</div></details>');
  }
  cd.innerHTML=cards.join('')||'<div class="ff-empty">No detail for this selection yet.</div>';
}
function load(){const band=document.getElementById('band').value,award=document.getElementById('award').value;if(!award)return;const a=CFG.awards[award],m=(a&&a.modes)?MODE:'all';fetch('/api/award?band='+encodeURIComponent(band)+'&award='+encodeURIComponent(award)+'&mode='+m).then(r=>r.json()).then(d=>{DATA=d;render();}).catch(e=>{});}
document.getElementById('band').addEventListener('change',()=>{fillAwards();syncModes();load();});
document.getElementById('award').addEventListener('change',()=>{syncModes();load();});
document.querySelectorAll('#modes button').forEach(b=>b.addEventListener('click',()=>{MODE=b.dataset.m;document.querySelectorAll('#modes button').forEach(x=>x.classList.toggle('on',x===b));load();}));
fetch('/api/award?meta=1').then(r=>r.json()).then(c=>{CFG=c;fillBands();document.getElementById('band').value='6m';fillAwards();document.getElementById('award').value='ffma';syncModes();load();}).catch(e=>{document.getElementById('cards').innerHTML='<div class="ff-empty">Load failed.</div>';});
</script>
</body></html>"""


# ---- Club Log log/OQRS matches (weekly) -> claimable + discrepancy detection ----
# getmatches.php returns QSOs validated against uploaded logs (log search + OQRS).
# A worked-not-confirmed slot that IS matched = claimable (do OQRS). Suspect is
# keyed on the *callsign*, not the entity: a slot is suspect only when the very
# station you logged there appears in getmatches on some OTHER band but not this
# one ("you logged TT1GD on 10m, but TT1GD's own log only has you on 40m"). It is
# NOT suspect just because a *different* station of the same entity matched —
# e.g. a real TT8XX DXpedition QSO must not be flagged because TT1GD matched.
_MATCHED_SLOTS: dict = {}        # (dxcc_str, band_str) -> matched DX callsign
_MATCHED_CALL_SLOTS: set = set() # (call, band_str) confirmed in the DX's own log
_MATCHED_CALLS: set = set()      # callsigns that appear anywhere in getmatches


def _band_from_clublog(bn) -> str:
    return {"70": "70cm", "23": "23cm"}.get(str(bn), str(bn) + "m")


def _process_clublog_matches(matches) -> tuple:
    slots, call_slots, calls = {}, set(), set()
    for m in matches:
        try:
            call = str(m[0]).strip().upper(); dxcc = str(m[1]); band = _band_from_clublog(m[3])
        except (IndexError, TypeError):
            continue
        slots[(dxcc, band)] = m[0]
        call_slots.add((call, band))
        calls.add(call)
    return slots, call_slots, calls


def _load_clublog_matches():
    global _MATCHED_SLOTS, _MATCHED_CALL_SLOTS, _MATCHED_CALLS
    try:
        path = Path(__file__).parent / "data" / "clublog_matches.json"
        _MATCHED_SLOTS, _MATCHED_CALL_SLOTS, _MATCHED_CALLS = _process_clublog_matches(json.loads(path.read_text()))
    except Exception as e:
        log.warning("Club Log matches cache unavailable (%s)", e)
        _MATCHED_SLOTS, _MATCHED_CALL_SLOTS, _MATCHED_CALLS = {}, set(), set()


_load_clublog_matches()
log.info("Club Log matches loaded: %d slots, %d calls", len(_MATCHED_SLOTS), len(_MATCHED_CALLS))


# ---- M0OXO OQRS matches (manual paste) — entity-level confirmation pointer ----
# M0OXO (m0oxo.com) manages QSLs/OQRS for many DXpeditions, entirely separate
# from Club Log, and exposes no public match API — so this is hand-maintained:
# search your call at m0oxo.com OQRS and drop the DX callsigns into
# data/m0oxo_matches.json. We resolve each to an entity and flag it as
# "confirmable on M0OXO." Bands aren't available (the search returns calls only),
# so this is entity-level only — it just says "look here to confirm this one."
_M0OXO_CALLS: list = []


def _load_m0oxo_calls() -> list:
    try:
        path = Path(__file__).parent / "data" / "m0oxo_matches.json"
        d = json.loads(path.read_text())
        return [str(c).strip().upper() for c in d.get("calls", []) if str(c).strip()]
    except Exception as e:
        log.warning("M0OXO matches unavailable (%s)", e)
        return []


_M0OXO_CALLS = _load_m0oxo_calls()
log.info("M0OXO matches loaded: %d DX logs", len(_M0OXO_CALLS))


def clublog_matches_refresh_loop():
    """Weekly: fetch getmatches.php (log + OQRS matches), atomically cache, reload.
    Reuses the ClubLog 403 breaker (repeated 403s firewall the IP), skips without
    creds, keeps the last cache on any failure. Checks daily, refetches at >=7d."""
    global _MATCHED_SLOTS, _MATCHED_CALL_SLOTS, _MATCHED_CALLS
    path = Path(__file__).parent / "data" / "clublog_matches.json"
    INTERVAL = 7 * 86400
    while True:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            age = INTERVAL + 1
        if age >= INTERVAL:
            sec = logbook_uploads._load_secrets()
            email = sec.get("clublog_email", ""); pw = sec.get("clublog_password", "")
            api = sec.get("clublog_api_key", "")
            cs = sec.get("clublog_callsign", "") or sec.get("qrz_user", "").upper()
            if not (email and pw and api and cs):
                log.info("Club Log matches: creds incomplete, skipping refresh")
            else:
                ch = logbook_uploads._clublog_creds_hash(email, pw, api)
                if logbook_uploads._clublog_blocked(ch):
                    log.warning("Club Log matches: breaker tripped, skipping until creds change")
                else:
                    try:
                        q = urllib.parse.urlencode({"api": api, "email": email,
                                                    "password": pw, "callsign": cs})
                        with urllib.request.urlopen("https://clublog.org/getmatches.php?" + q,
                                                    timeout=60, context=ssl_ctx.context()) as r:
                            data = r.read().decode("utf-8")
                        matches = json.loads(data)
                        if isinstance(matches, list):
                            tmp = path.with_suffix(".json.tmp"); tmp.write_text(data); tmp.replace(path)
                            _MATCHED_SLOTS, _MATCHED_CALL_SLOTS, _MATCHED_CALLS = _process_clublog_matches(matches)
                            log.info("Club Log matches refreshed: %d slots", len(_MATCHED_SLOTS))
                    except Exception as e:
                        code = getattr(e, "code", None)
                        if code in (401, 403):
                            logbook_uploads._trip_clublog_breaker(ch, "getmatches HTTP " + str(code))
                        log.warning("Club Log matches refresh failed (kept cache): %s", e)
        time.sleep(86400)


def dxcc_rarity_refresh_loop():
    """Re-fetch Club Log's public Most Wanted ranking every 2 weeks and atomically
    rewrite data/dxcc_rarity.json + reload the in-memory map. Public endpoint, no
    API key. Club Log re-ranks ~monthly, so a fortnightly poll catches it with
    margin. Checks daily but only re-fetches when the cache is >=14 days old, so
    it survives restarts (refreshes on boot if stale) without polling needlessly."""
    global _DXCC_RARITY
    url = "https://clublog.org/mostwanted.php?api=1"
    path = Path(__file__).parent / "data" / "dxcc_rarity.json"
    INTERVAL = 14 * 86400
    while True:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            age = INTERVAL + 1  # missing cache -> fetch now
        if age >= INTERVAL:
            try:
                with urllib.request.urlopen(url, timeout=30, context=ssl_ctx.context()) as r:
                    data = r.read().decode("utf-8")
                rank2num = json.loads(data)
                if isinstance(rank2num, dict) and len(rank2num) > 100:
                    tmp = path.with_suffix(".json.tmp")
                    tmp.write_text(data)
                    tmp.replace(path)
                    _DXCC_RARITY = {str(num): int(rank) for rank, num in rank2num.items()}
                    log.info("DXCC rarity refreshed: %d entities", len(_DXCC_RARITY))
                else:
                    log.warning("DXCC rarity refresh: unexpected payload, kept cache")
            except Exception as e:
                log.warning("DXCC rarity refresh failed (kept cache): %s", e)
        time.sleep(86400)  # re-check daily; refetch only when cache >= 14 days old


# ---------------- Announced DX Operations (NG3K ADXO) ----------------
# A daily-parsed calendar of announced DXpeditions, cross-referenced against the
# live worked/confirmed state so the DXpedition-watch tab shows only the entities
# and band-slots WF8Z still needs. The source is HTML-only (no CSV/RSS), so we
# fetch + parse once a day and cache last-good; the needs-match recomputes per
# request off _worked, so it tracks the current log without waiting for a fetch.
ADXO_URL = CONFIG.get("adxo_url", "https://www.ng3k.com/Misc/adxoplain.html")
ADXO_REFRESH_HRS = float(CONFIG.get("adxo_refresh_hrs", 24))
_ADXO_UA = "grayline-adxo/1.0 (+https://github.com/hotairfred/grayline)"
_ADXO_CACHE = Path(__file__).parent / "data" / "adxo.json"
_ADXO_OPS: list = []          # last parsed op list (raw, pre-needs-match)
_ADXO_STAMP: float = 0.0      # epoch of last successful parse
_ADXO_LOCK = threading.Lock()

# Band chain for expanding spans like "160-10m"/"80-6m". 60m is NOT in the chain:
# ADXO writes "incl 60m" explicitly, so a bare span must not over-claim it.
_ADXO_BAND_CHAIN = [160, 80, 40, 30, 20, 17, 15, 12, 10, 6, 4, 2]
_ADXO_HF = [160, 80, 40, 30, 20, 17, 15, 12, 10]   # what a bare "HF" implies
_ADXO_MODES = ["FT8", "FT4", "RTTY", "PSK", "JS8", "SSTV", "MSK144", "Q65",
               "CW", "SSB", "AM", "USB", "LSB"]
_ADXO_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
_ADXO_TAG_RE = re.compile(r"<[^>]+>")


def _adxo_strip(s: str) -> str:
    import html as _html
    return _html.unescape(_ADXO_TAG_RE.sub("", s)).strip()


def _adxo_dates(raw: str):
    """(start_iso, end_iso) or (None, None). Handles same-month, cross-month,
    cross-year, and single-day ADXO date strings."""
    raw = raw.strip()

    def _iso(y, mo, d):
        try:
            return datetime.date(y, _ADXO_MONTHS[mo], int(d)).isoformat()
        except (KeyError, ValueError):
            return None
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2})(?:,\s*(\d{4}))?\s*-\s*"
                 r"([A-Z][a-z]{2}) (\d{1,2}),\s*(\d{4})", raw)
    if m:
        sm, sd, sy, em, ed, ey = m.groups()
        return _iso(int(sy or ey), sm, sd), _iso(int(ey), em, ed)
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2})\s*-\s*(\d{1,2}),\s*(\d{4})", raw)
    if m:
        mo, sd, ed, yr = m.groups()
        return _iso(int(yr), mo, sd), _iso(int(yr), mo, ed)
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}),\s*(\d{4})", raw)
    if m:
        mo, d, yr = m.groups()
        s = _iso(int(yr), mo, d)
        return s, s
    return None, None


def _adxo_bands(info: str):
    """Expand band tokens: spans (160-10m), bare HF, and shorthand runs that
    share one trailing 'm' (40 20 15 10m). Whitelist guards stray numbers."""
    bands = set()
    for a, b in re.findall(r"(\d{1,3})\s*-\s*(\d{1,3})m", info):
        a, b = int(a), int(b)
        if a in _ADXO_BAND_CHAIN and b in _ADXO_BAND_CHAIN:
            i, j = _ADXO_BAND_CHAIN.index(a), _ADXO_BAND_CHAIN.index(b)
            bands.update(_ADXO_BAND_CHAIN[min(i, j):max(i, j) + 1])
    if re.search(r"\bHF\b", info):
        bands.update(_ADXO_HF)
    for run in re.findall(r"((?:\d{1,3}[ ,]+)*\d{1,3})\s*m\b", info):
        for n in re.findall(r"\d{1,3}", run):
            n = int(n)
            if n in _ADXO_BAND_CHAIN or n == 60:
                bands.add(n)
    return sorted(bands, reverse=True)


def _adxo_parse(html_text: str):
    """Parse the ADXO plain-text HTML into structured op records."""
    ops = []
    for m in re.finditer(r"<p>(.*?)</p>", html_text, re.IGNORECASE | re.DOTALL):
        block = m.group(1)
        if "DXCC:" not in block or "Callsign:" not in block:
            continue
        head, _, rest = block.partition("<br>")
        date_raw = _adxo_strip(head)
        active = "<strong>" in block.split("Callsign:")[1].split("<br>")[0]
        fields = {}
        for chunk in re.split(r"<br\s*/?>", rest, flags=re.IGNORECASE):
            lm = re.match(r"(DXCC|Callsign|QSL|Source|Info):\s*(.*)",
                          _adxo_strip(chunk), re.DOTALL)
            if lm:
                fields[lm.group(1).lower()] = lm.group(2).strip()
        call = fields.get("callsign", "")
        if not call:
            continue
        info = fields.get("info", "")
        src = fields.get("source", "")
        sm = re.match(r"(.*?)\s*\(([^)]+)\)\s*$", src)
        start, end = _adxo_dates(date_raw)
        ops.append({
            "callsign": call, "entity": fields.get("dxcc", ""),
            "date_raw": date_raw, "start": start, "end": end,
            "adxo_active": active, "qsl": fields.get("qsl", ""),
            "source": (sm.group(1) if sm else src).strip(),
            "source_date": sm.group(2) if sm else "",
            "bands": _adxo_bands(info),
            "modes": [t for t in _ADXO_MODES
                      if re.search(r"\b" + re.escape(t) + r"\b", info)],
            "info": info,
        })
    return ops


def _adxo_load_cache():
    global _ADXO_OPS, _ADXO_STAMP
    try:
        d = json.loads(_ADXO_CACHE.read_text())
        _ADXO_OPS = d.get("ops", [])
        _ADXO_STAMP = d.get("stamp", 0.0)
        return True
    except Exception:
        return False


def _adxo_band_int(b):
    m = re.match(r"(\d+)m$", (b or "").strip().lower())
    return int(m.group(1)) if m else None


def _adxo_match():
    """Cross-reference parsed ops against live worked/confirmed state AND the live
    global spot cache. Returns only ops with >=1 needed band, each tagged
    needed/pending/done, new_entity, in_window (announced calendar) and spotted
    (actually being heard now) + the recent spots showing WHERE. Recomputed per
    request so it tracks both the log and the spot stream."""
    today = time.strftime("%Y-%m-%d")
    conf_slot = getattr(_worked, "confirmed_dxcc_band", set()) if _worked else set()
    work_slot = getattr(_worked, "worked_dxcc_band", set()) if _worked else set()
    work_ent = getattr(_worked, "worked_dxcc", set()) if _worked else set()
    conf_ent = getattr(_worked, "confirmed_dxcc", set()) if _worked else set()
    with _ADXO_LOCK:
        ops = list(_ADXO_OPS)
    if not _cty:
        return {"ops": [], "stamp": _ADXO_STAMP, "ready": False, "total": len(ops)}
    # Index the live global spot cache by DXCC entity so each op can show WHERE
    # it's being heard right now — any spotter, pre-radius (the whole point: a
    # DXpedition spotted anywhere is worth surfacing). Entity-matched, so a bare
    # ADXO prefix like "4K" catches 4K/DL4XT and any other resolved-Azerbaijan.
    now = time.time()
    by_ent: dict = {}
    for s in snapshot():
        d = str(s.get("dxcc") or "")
        if d:
            by_ent.setdefault(d, []).append(s)
    out = []
    for op in ops:
        e = _cty.lookup(op["callsign"])
        dxcc = str(e.dxcc) if e and e.dxcc else ""
        if not dxcc:
            continue
        needed, pending, done = [], [], []
        for b in op["bands"]:
            key = (dxcc, "%dm" % b)
            if key in conf_slot:
                done.append(b)
            elif key in work_slot:
                pending.append(b)
            else:
                needed.append(b)
        if not needed:
            continue
        need_set = set(needed)
        spots = [{
            "call": s.get("dx_call", ""),
            "freq": round(s.get("freq_khz") or 0, 1),
            "band": s.get("band", ""), "mode": s.get("mode", ""),
            "spotter": s.get("spotter", ""), "snr": s.get("snr"),
            "src": s.get("source", ""),
            "age": int(now - (s.get("ts") or now)),
            "need": _adxo_band_int(s.get("band", "")) in need_set,
        } for s in sorted(by_ent.get(dxcc, []),
                          key=lambda r: r.get("ts", 0), reverse=True)[:10]]
        in_window = bool(op["adxo_active"] or (op["start"] and op["end"]
                                               and op["start"] <= today <= op["end"]))
        out.append({
            "call": op["callsign"], "entity": e.entity, "dxcc": dxcc,
            "start": op["start"], "end": op["end"], "date_raw": op["date_raw"],
            "needed": needed, "pending": pending, "done": done,
            "modes": op["modes"], "qsl": op["qsl"], "source": op["source"],
            "new_entity": dxcc not in work_ent,
            "unconfirmed_entity": dxcc not in conf_ent,
            "need6": 6 in needed,
            "in_window": in_window, "spotted": bool(spots), "spots": spots,
        })
    out.sort(key=lambda a: (not a["spotted"], not a["in_window"], a["start"] or "9999"))
    return {"ops": out, "stamp": _ADXO_STAMP, "ready": True, "total": len(ops)}


# ---------------- DXpedition needed-spot roster injection ----------------
# Fred's refinement over the top-of-page slice: don't show a "what's on" board —
# inject NEEDED-band DXpedition spots straight into the main roster, UNFILTERABLE
# (bypass radius/band/mode/wanted, same path as CALLS-YOU) and STICKY for a short
# window so they don't blink out between the many spots a DXpedition draws. Heard
# by ANY spotter globally counts (the spot cache is pre-radius).
DXP_STICKY_SECS = float(CONFIG.get("dxp_sticky_min", 10)) * 60
_dxp_active: dict = {}          # (dxcc,band) -> {"spot": copy, "last": heard-ts}
_DXP_ACTIVE_LOCK = threading.Lock()
_DXP_SLOTS_CACHE: dict = {}
_DXP_SLOTS_TS: float = 0.0


def _dxp_needed_slots():
    """{(dxcc, band): {entity, six}} for every NEEDED announced slot — never
    worked (excludes confirmed AND worked-pending). 60s TTL cache; self-updates
    when ADXO refreshes or the worked state reloads (working a slot drops it)."""
    global _DXP_SLOTS_CACHE, _DXP_SLOTS_TS
    now = time.time()
    if _DXP_SLOTS_CACHE and now - _DXP_SLOTS_TS < 60:
        return _DXP_SLOTS_CACHE
    slots: dict = {}
    if _cty:
        conf = getattr(_worked, "confirmed_dxcc_band", set()) if _worked else set()
        work = getattr(_worked, "worked_dxcc_band", set()) if _worked else set()
        with _ADXO_LOCK:
            ops = list(_ADXO_OPS)
        for op in ops:
            e = _cty.lookup(op["callsign"])
            dxcc = str(e.dxcc) if e and e.dxcc else ""
            if not dxcc:
                continue
            for b in op["bands"]:
                key = (dxcc, "%dm" % b)
                if key in conf or key in work:
                    continue
                slots[key] = {"entity": e.entity, "six": b == 6}
    _DXP_SLOTS_CACHE, _DXP_SLOTS_TS = slots, now
    return slots


def _dxp_annotate_and_merge(spots):
    """Tag live needed-DXpedition spots (dxp_needed) and append sticky ones that
    were heard within DXP_STICKY_SECS, are still needed, and aren't currently
    live. Capture happens here (path-independent) so any spot passing through the
    roster refreshes its sticky timer. dxp_needed makes the frontend never hide it."""
    now = time.time()
    slots = _dxp_needed_slots()
    live_keys = set()
    out = []
    for s in spots:
        key = (str(s.get("dxcc") or ""), s.get("band") or "")
        if key in slots:
            info = slots[key]
            s = {**s, "dxp_needed": True, "dxp_entity": info["entity"], "dxp_six": info["six"]}
            live_keys.add(key)
            with _DXP_ACTIVE_LOCK:
                _dxp_active[key] = {
                    "spot": {k: v for k, v in s.items() if k != "peer_copies"},
                    "last": s.get("ts", now)}
        out.append(s)
    with _DXP_ACTIVE_LOCK:
        items = list(_dxp_active.items())
    expired = []
    for key, entry in items:
        if now - entry["last"] > DXP_STICKY_SECS or key not in slots:
            expired.append(key)
            continue
        if key in live_keys:
            continue
        sp = dict(entry["spot"])
        sp["dxp_needed"] = True
        sp["dxp_sticky"] = True
        out.append(sp)
    if expired:
        with _DXP_ACTIVE_LOCK:
            for k in expired:
                _dxp_active.pop(k, None)
    return out


def adxo_refresh_loop():
    """Fetch + parse NG3K ADXO every ADXO_REFRESH_HRS, cache last-good. Loads the
    cache on boot so the tab is populated instantly; a failed fetch keeps the
    prior list (windows are multi-day, so a day-stale list is still usable)."""
    global _ADXO_OPS, _ADXO_STAMP
    _adxo_load_cache()
    interval = ADXO_REFRESH_HRS * 3600
    while True:
        if (time.time() - _ADXO_STAMP) >= interval:
            try:
                req = urllib.request.Request(ADXO_URL, headers={"User-Agent": _ADXO_UA})
                with urllib.request.urlopen(req, timeout=30, context=ssl_ctx.context()) as r:
                    html_text = r.read().decode("iso-8859-1", errors="replace")
                ops = _adxo_parse(html_text)
                if len(ops) >= 5:
                    with _ADXO_LOCK:
                        _ADXO_OPS = ops
                    _ADXO_STAMP = time.time()
                    tmp = _ADXO_CACHE.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps({"ops": ops, "stamp": _ADXO_STAMP}))
                    tmp.replace(_ADXO_CACHE)
                    log.info("ADXO refreshed: %d announced operations", len(ops))
                else:
                    log.warning("ADXO refresh: only %d ops parsed, kept cache", len(ops))
            except Exception as e:
                log.warning("ADXO refresh failed (kept cache): %s", e)
        time.sleep(min(interval, 6 * 3600))   # re-check periodically; fetch when stale


_DXPEDITION_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>DXpedition Watch</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{background:#0b0f14;color:#cdd6e0;font:14px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:12px}
 h1{font-size:15px;color:#8fb7ff;margin:0 0 4px;font-weight:600}
 .sub{color:#5f7085;font-size:12px;margin:0 0 10px}
 .sub a{color:#8fb7ff;text-decoration:none}
 .bar{display:flex;gap:14px;flex-wrap:wrap;margin:0 0 10px;font-size:13px}
 .bar label{color:#9fb2c8;cursor:pointer;user-select:none}
 .legend{color:#5f7085;font-size:11.5px;margin:0 0 12px;line-height:1.6}
 .op{background:#141b24;border:1px solid #1f2b38;border-radius:8px;padding:9px 12px;margin:7px 0}
 .op.live{border-color:#2f5a41;box-shadow:0 0 0 1px #2f5a41 inset}
 .r1{display:flex;align-items:baseline;gap:9px;flex-wrap:wrap}
 .call{font-weight:700;font-size:16px;color:#e6edf5}
 .ent{color:#cdd6e0;font-size:14px}
 .flags{font-size:13px}
 .win{color:#9fb2c8;font-size:12px;margin-left:auto}
 .win.now{color:#7ee0a8;font-weight:600}
 .chips{margin-top:6px;display:flex;gap:5px;flex-wrap:wrap;align-items:center}
 .chip{border-radius:5px;padding:1px 7px;font-size:12px;font-weight:600}
 .need{background:#3a1f24;border:1px solid #6a2f38;color:#ff9aa6}
 .need.six{background:#5a2f1f;border-color:#8a4f2f;color:#ffcf9a}
 .pend{background:#2a2413;border:1px solid #5a4f2f;color:#e6cf7e;font-weight:500}
 .lab{color:#5f7085;font-size:11.5px;margin-right:2px}
 .qsl{color:#7ee0a8;font-size:12px;margin-left:4px}
 .qsl.paper{color:#e6cf7e}
 .meta{color:#5f7085;font-size:11.5px;margin-top:5px}
 .spots{margin-top:7px;border-top:1px solid #1f2b38;padding-top:5px}
 .sp{font-size:12px;color:#8fa0b3;padding:1.5px 0;font-variant-numeric:tabular-nums;display:flex;gap:7px;flex-wrap:wrap;align-items:baseline}
 .sp.spneed{color:#e6edf5}
 .spf{color:#cdd6e0;font-weight:600;min-width:64px}
 .sp.spneed .spf{color:#ffcf9a}
 .spb{color:#7fa8d8}
 .spc{color:#b7c4d4}
 .spby{color:#5f7085;margin-left:auto}
 .spage{color:#5f7085}
 .spsnr{color:#6b7d90}
 .nospot{color:#5f7085;font-size:11.5px;font-style:italic;margin-top:6px}
 .empty{color:#5f7085;font-style:italic;padding:24px 0;text-align:center}
</style></head>
<body>
<h1>&#x1F30D; DXpedition Watch</h1>
<div class="sub"><a href="/">&larr; spots</a> &middot; <span id="count">loading&hellip;</span> &middot; <span id="stamp"></span> &middot; <a href="#" id="reload">reload</a></div>
<div class="bar">
 <label><input type="checkbox" id="f6"> &#x2B50; 6m needs only</label>
 <label><input type="checkbox" id="flive"> &#x25B6; on the air now only</label>
 <label><input type="checkbox" id="fnew"> &#x1F534; new entities only</label>
</div>
<div class="legend">&#x25B6; on the air now &middot; &#x1F534; never worked (any band) &middot; &#x1F7E1; worked but never confirmed &middot; &#x2B50; needs 6m<br>Red chip = needed slot &middot; amber chip = worked-pending (waiting on confirm) &middot; green QSL = LoTW route</div>
<div id="list"></div>
<script>
let OPS=[];
function ago(ts){if(!ts)return"";const s=Date.now()/1000-ts;if(s<3600)return Math.round(s/60)+"m ago";if(s<86400)return Math.round(s/3600)+"h ago";return Math.round(s/86400)+"d ago";}
function bandChips(o){
 let h="";
 o.needed.forEach(b=>{h+='<span class="chip need'+(b==6?' six':'')+'">'+b+'m</span>';});
 if(o.pending.length){h+='<span class="lab">pend</span>';o.pending.forEach(b=>{h+='<span class="chip pend">'+b+'m</span>';});}
 return h;
}
function fmtAge(s){if(s<90)return s+'s';if(s<5400)return Math.round(s/60)+'m';if(s<172800)return Math.round(s/3600)+'h';return Math.round(s/86400)+'d';}
function spotLines(o){
 if(o.spots&&o.spots.length){
  return '<div class="spots">'+o.spots.map(s=>
   '<div class="sp'+(s.need?' spneed':'')+'">'+
   '<span class="spf">'+(s.freq||'?')+'</span>'+
   '<span class="spb">'+s.band+(s.mode?' '+s.mode:'')+'</span>'+
   '<span class="spc">'+s.call+'</span>'+
   (s.snr!=null?'<span class="spsnr">'+(s.snr>0?'+':'')+s.snr+'</span>':'')+
   '<span class="spby">'+(s.spotter?('de '+s.spotter):(s.src||''))+'</span>'+
   '<span class="spage">'+fmtAge(s.age)+'</span></div>').join('')+'</div>';
 }
 if(o.in_window)return '<div class="nospot">in announced window &mdash; not spotted right now</div>';
 return '';
}
function render(){
 const f6=document.getElementById('f6').checked,fl=document.getElementById('flive').checked,fn=document.getElementById('fnew').checked;
 const ops=OPS.filter(o=>(!f6||o.need6)&&(!fl||o.spotted)&&(!fn||o.new_entity));
 const L=document.getElementById('list');
 if(!ops.length){L.innerHTML='<div class="empty">Nothing matches these filters right now.</div>';return;}
 L.innerHTML=ops.map(o=>{
  const flags=(o.spotted?'&#x25B6; ':'')+(o.new_entity?'&#x1F534; ':(o.unconfirmed_entity?'&#x1F7E1; ':''))+(o.need6?'&#x2B50;':'');
  const win=o.start?(o.start+' &rarr; '+o.end):o.date_raw;
  const paper=/lotw/i.test(o.qsl)?'':'paper';
  return '<div class="op'+(o.spotted?' live':'')+'">'+
   '<div class="r1"><span class="call">'+o.call+'</span><span class="ent">'+o.entity+'</span>'+
   '<span class="flags">'+flags+'</span>'+
   '<span class="win'+(o.spotted?' now':'')+'">'+win+'</span></div>'+
   '<div class="chips">'+bandChips(o)+'<span class="qsl '+paper+'">QSL: '+(o.qsl||'?')+'</span></div>'+
   '<div class="meta">'+(o.modes.join(' ')||'')+(o.source?' &middot; '+o.source:'')+'</div>'+
   spotLines(o)+
  '</div>';
 }).join('');
}
function load(){
 fetch('/api/dxpedition').then(r=>r.json()).then(d=>{
  OPS=d.ops||[];
  const air=OPS.filter(o=>o.spotted).length;
  document.getElementById('count').textContent=OPS.length+' of '+(d.total||0)+' needed'+(air?(' · '+air+' on the air now'):'');
  document.getElementById('stamp').textContent=d.stamp?('list '+ago(d.stamp)):'';
  render();
 }).catch(e=>{document.getElementById('list').innerHTML='<div class="empty">Load failed.</div>';});
}
['f6','flive','fnew'].forEach(id=>document.getElementById(id).addEventListener('change',render));
document.getElementById('reload').addEventListener('click',e=>{e.preventDefault();load();});
load();
setInterval(load,45000);   // keep the on-air spots fresh
</script>
</body></html>"""


# ---------------- HTML ----------------
HTML_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grayline — live spots</title>
<style>
:root { color-scheme: dark; }
body { font-family: -apple-system, system-ui, sans-serif; margin: 0.8em; background: #000; color: #eee; }
h1 { font-size: 1.1em; margin: 0 0 0.3em; color: #0f0; }
.status { color: #888; font-size: 0.85em; margin-bottom: 0.8em; }
.status .count { color: #ff0; font-weight: bold; }
.status .wanted { color: #ff5; font-weight: bold; }
/* Legacy band-container styles deleted in Stage 8 — the <div class="band">
   layout was replaced by the flat-table-with-band-column layout. The .band
   class now applies to a <td>; styling lives further down with the rest of
   the cell rules. */
table { border-collapse: collapse; width: 100%; font-size: 0.78em; font-variant-numeric: tabular-nums; }
th, td { padding: 1px 6px; text-align: left; border-bottom: 1px dotted #1a1a1a; white-space: nowrap; }
th { color: #ff0; font-weight: normal; font-size: 0.75em; background: #1a1a00; }
th.sortable { cursor: pointer; user-select: none; }
th.sortable:hover { color: #fff; background: #2a2a00; }
/* GT-style call status colors. Apply to <td> directly so cell heights stay even. */
.dx { font-weight: 600; }
.dx.new { color: #f0f; }              /* magenta — never worked */
.dx.worked { color: #ff5; }           /* yellow text — worked, not confirmed */
.dx.confirmed { color: #5c5; }        /* dim green — confirmed */
.spotter { color: #999; font-size: 0.85em; }
.spotter.us { color: #5f5; font-weight: 600; }       /* spotter is us — we definitely heard it */
tr.us-spotted { box-shadow: inset 3px 0 0 #5f5; }     /* subtle green left edge on the row */
tr.clickable { cursor: pointer; -webkit-user-select: none; user-select: none; }
tr.clickable:hover { background: #1a2a3a; }
/* Bigger vertical hit target for click-to-tune — the global 1px row padding made
   the live rows a thin sliver to land on. Scoped to the live table only. */
.band-content td, .band-content th { padding-top: 3px; padding-bottom: 3px; }
td.beam { text-align: right; white-space: nowrap; }
td.beam .bearing { color: #7a8aa0; }
button.aim {
  background: #1f3340; color: #7cf; border: 1px solid #2f5266;
  border-radius: 3px; padding: 0 5px; font: inherit; font-size: 0.9em;
  line-height: 1.5; cursor: pointer;
}
button.aim:hover { background: #2f5266; color: #aef; border-color: #6ad; }
button.aim.aiming { background: #6ad; color: #021; border-color: #6ad; }
tr.tuning { background: #2a4a6a !important; transition: background 0.6s; }
.snr { text-align: right; }
.snr.neg { color: #f99; }
.snr.pos { color: #9f9; }
.freq { color: #8fc; text-align: right; }
.age { color: #555; font-size: 0.75em; text-align: right; }
.grid { color: #bda; font-size: 0.85em; }
.country { font-size: 0.85em; }
td.country.new {                                     /* needed DXCC on this band — orange cell fill, black text */
  background: #ffa500; color: #000; font-weight: 700;
}
td.country.worked {                                  /* worked the entity, not confirmed on this band — orange outline on cell */
  box-shadow: inset 0 0 0 1.5px #ffa500;
  color: #fb6;
}
.country.confirmed { color: #888; }                  /* confirmed on this band — dim */
/* Grid×band highlighting for VHF+ (FFMA on 6m, VUCC on 2m+) — same orange convention as DXCC */
td.grid.gnew {
  background: #ffa500; color: #000; font-weight: 700;
}
td.grid.gworked {
  box-shadow: inset 0 0 0 1.5px #ffa500;
  color: #fb6;
}
.grid.gconfirmed { color: #888; }
.cont { color: #5cf; font-size: 0.78em; text-align: center; }
.band { color: #ff0; font-size: 0.85em; text-align: center; font-weight: 600; }
.mode { color: #bcf; font-size: 0.8em; text-align: center; }
.dist { color: #fa9; font-size: 0.85em; text-align: right; }
.dist.far { color: #555; }
.controls { margin-bottom: 0.8em; font-size: 0.85em; }
.controls label { color: #ccc; cursor: pointer; user-select: none; }
.controls input { margin-right: 0.4em; }
details { margin: 0; }
details > summary { cursor: pointer; user-select: none; list-style: none; outline: none; }
details > summary::-webkit-details-marker { display: none; }
details > summary::before { content: "▶ "; color: #555; font-size: 0.7em; display: inline-block; transition: transform 0.1s; }
details[open] > summary::before { transform: rotate(90deg); }
.mode-block > details > summary { font-size: 0.8em; color: #bcf; margin: 0.4em 0 0.1em; }
.legend { font-size: 0.75em; color: #666; margin-left: 2em; }
.legend span { padding: 0 0.4em; }

/* Tab strip — one tab per active band */
.tab-strip { display: flex; gap: 0.15em; flex-wrap: wrap; margin-bottom: 0.6em; }
.tab-strip button {
  background: #1a1a1a; color: #aaa; border: 1px solid #333;
  padding: 0.35em 0.8em; cursor: pointer; font-size: 0.85em;
  font-family: inherit; outline: none;
}
.tab-strip button:hover { background: #2a2a2a; color: #eee; }
.tab-strip button.active {
  background: #ff0; color: #000; font-weight: 700; border-color: #ff0;
}
.tab-strip button.active:hover { background: #ff0; color: #000; }
.tab-strip .count { opacity: 0.7; margin-left: 0.5em; }
.tab-strip .count .wanted { color: #ff5050; font-weight: 700; }   /* red wanted-count, neutral total */
.tab-strip .count .sep { color: #555; }
.tab-strip button.active .count { opacity: 1; }
.tab-strip button.active .count .wanted { color: #c00; }          /* darker red on yellow active-tab background */
.tab-strip button.active .count .sep { color: #333; }
.tab-strip .empty { color: #555; }

/* Award column — one pill per applicable scope (DXCC-Mixed / DXCC-CW etc., Grid). */
.awards { font-size: 0.7em; line-height: 1.4; }
.awards .pill {
  display: inline-block; padding: 0px 4px; margin-right: 2px;
  border-radius: 3px; border: 1px solid transparent;
  font-weight: 600; letter-spacing: 0.02em;
}
.awards .pill.new {                                                /* this scope is needed — orange fill */
  background: #ffa500; color: #000;
}
.awards .pill.worked {                                             /* worked, not confirmed — orange outline */
  border-color: #ffa500; color: #fb6;
}
.awards .pill.confirmed {                                          /* already confirmed for this scope — dim */
  color: #666; border-color: #2a2a2a;
}
/* Club Log Most Wanted rarity badge in the entity cell — lower rank = rarer. */
.mw {
  font-size: 0.72em; font-weight: 700; padding: 0 0.3em; border-radius: 3px;
  margin-left: 0.35em; vertical-align: middle; letter-spacing: 0.02em;
}
.mw-hot  { background: #c0392b; color: #fff; }     /* top 10  — grail */
.mw-warm { background: #d68910; color: #111; }     /* top 50  */
.mw-cool { background: #5d4a0a; color: #f5d76e; }  /* top 150 */
/* "CQ" tag — digital spot whose latest decode is a CQ (actively soliciting). */
.cqtag { display: inline-block; padding: 0 0.3em; margin-left: 0.35em; border-radius: 3px;
  background: #1c5c2e; color: #9f9; font-size: 0.72em; font-weight: 700;
  letter-spacing: 0.03em; vertical-align: middle; }
/* LoTW-user badge — fresh uploader (good confirm bet) vs stale. Blue (LoTW's own
   brand hue): the one strong color free on the roster — green is the CQ tag, red
   is rarity, orange is the award pills. Bold blue = fresh, muted slate = stale. */
.lotw { display: inline-block; padding: 0 0.3em; margin-left: 0.35em; border-radius: 3px;
  font-size: 0.72em; font-weight: 700; letter-spacing: 0.02em; vertical-align: middle; }
.lotw-fresh { background: #2f81f7; color: #fff; }                  /* uploaded within threshold — work it */
.lotw-stale { background: #2a3f55; color: #8fb3d9; opacity: 0.85; } /* LoTW user but quiet for a while */
/* CQ DX Marathon badge — needed entity/zone this year. Purple: a free hue, distinct
   from rarity-red, CQ-green, LoTW-blue, award-orange. */
/* FFMA grid-rarity badge — gold = grail (FFMA's the gold award). In the grid cell,
   so it reads against grid-need color, not the country-cell rarity. */
/* "They can hear you" eye — PSKReporter reported this station decoding you. Cyan
   glow so it reads as a live signal-intel cue, not just an emoji. */
.heard-eye { margin-left: 0.3em; font-size: 0.92em; vertical-align: middle; cursor: help;
  filter: drop-shadow(0 0 2px #3ff) drop-shadow(0 0 4px #1cf); }
.peer-copies { margin-left: 0.35em; font-size: 0.72em; font-weight: 800; cursor: help;
  vertical-align: middle; color: #ffd24a; white-space: nowrap; }
.ffr { display: inline-block; padding: 0 0.3em; margin-left: 0.3em; border-radius: 3px;
  font-size: 0.66em; font-weight: 800; letter-spacing: 0.02em; vertical-align: middle; }
.ffr-rare { background: #d4af37; color: #1a1a1a; }   /* top-tier rare — grail gold */
.ffr-unc  { background: #6b5a1a; color: #f5d76e; }   /* uncommon — muted gold */
/* TOP-WANTED scream — a top-N most-wanted grid we still need. Pulsing red so it's
   unmissable against the gold rarity badges; pairs with the priority phone push. */
.ffr-scream { background: #ff3b30; color: #fff; font-weight: 800;
  box-shadow: 0 0 3px #ff3b30, 0 0 6px #ff6b00; animation: ffrScream 1.1s ease-in-out infinite; }
@keyframes ffrScream { 0%,100% { box-shadow: 0 0 3px #ff3b30, 0 0 6px #ff6b00; }
  50% { box-shadow: 0 0 7px #ff3b30, 0 0 15px #ffb000; } }
/* FFMA re-work flags. Live spot: skull = dead (op uploaded without you, re-work only),
   ghost = op not on LoTW / silent (re-work or card). Glow so they read as action cues. */
.rework { margin-left: 0.3em; font-size: 0.92em; vertical-align: middle; cursor: help; }
.rw-dead  { filter: drop-shadow(0 0 2px #f55) drop-shadow(0 0 5px #c0392b); }
.rw-ghost { filter: drop-shadow(0 0 2px #9cf) drop-shadow(0 0 4px #6af); opacity: 0.92; }
.rw-need  { filter: drop-shadow(0 0 2px #7f7) drop-shadow(0 0 4px #4c4); }  /* fresh op in a needed grid — go get it */
/* FFMA-tab confirmation-tier pills + row tint. */
.ff-ct { display: inline-block; padding: 0 0.3em; border-radius: 3px; font-size: 0.7em;
  font-weight: 700; letter-spacing: 0.02em; vertical-align: middle; white-space: nowrap; }
.ff-ct-dead  { background: #5a1a1a; color: #ff9a9a; }
.ff-ct-ghost { background: #243447; color: #9cc7f0; }
.ff-ct-warm  { background: #4a3a14; color: #f0cf8a; }
.ff-ct-hot   { background: #14401f; color: #8ff0a8; }
.ff-ctbreak { font-size: 0.8em; font-weight: 600; color: #aaa; margin-left: 0.5em; }
/* Per-op re-work status symbol next to each call under "who to nudge". */
.rwsym { font-size: 0.95em; margin-right: 0.1em; cursor: help; vertical-align: middle; }
.rwsym-dead  { filter: drop-shadow(0 0 2px #f55); }
.rwsym-ghost { filter: drop-shadow(0 0 2px #9cf); opacity: 0.95; }
tr.ff-ct-row-dead  .ff-g { color: #ff9a9a; }
tr.ff-ct-row-ghost .ff-g { color: #9cc7f0; }
/* ===== FFMA tab ===== */
#view_ffma { max-width: 56em; }
.ff-standing { text-align: center; padding: 0.8em 0 1.1em; }
.ff-big { font-size: 3.4em; font-weight: 800; color: #d4af37; line-height: 1;
  font-variant-numeric: tabular-nums; text-shadow: 0 0 12px rgba(212,175,55,0.35); }
.ff-of { font-size: 0.4em; color: #888; font-weight: 600; }
.ff-sub { color: #aaa; font-size: 0.95em; margin-top: 0.3em; }
.ff-sub b { color: #f5d76e; }
.ff-bar { height: 8px; background: #1a1a1a; border-radius: 4px; margin: 0.7em auto 0.3em;
  max-width: 34em; overflow: hidden; }
.ff-fill { height: 100%; background: linear-gradient(90deg, #6b5a1a, #d4af37); border-radius: 4px; }
.ff-pctlabel { color: #777; font-size: 0.75em; }
.ff-atno { border-color: #4a3d10; }
.ff-atno-row { display: flex; align-items: center; gap: 0.8em; }
.ff-atno-grid { font-size: 2em; font-weight: 800; color: #d4af37; font-variant-numeric: tabular-nums; }
.ff-atno-meta { font-size: 0.9em; color: #bbb; line-height: 1.5; }
.ff-newest { color: #d4af37; font-weight: 700; text-transform: uppercase; font-size: 0.85em; letter-spacing: 0.04em; }
table.ff-atno-tbl { margin-top: 0.55em; }
.ff-tier { display: inline-block; padding: 0 0.35em; border-radius: 3px;
  font-size: 0.72em; font-weight: 800; vertical-align: middle; }
.ff-rare { background: #d4af37; color: #1a1a1a; }
.ff-unc  { background: #6b5a1a; color: #f5d76e; }
.ff-common { background: #1f1f1f; color: #777; }
.ff-conf { color: #4caf50; font-weight: 700; font-size: 0.82em; }
.ff-pend { color: #e0a83c; font-weight: 700; font-size: 0.82em; }
.ff-newdxcc { color: #7ec8ff; font-weight: 700; font-size: 0.82em; }
.ff-newffma { color: #4caf50; font-weight: 700; font-size: 0.82em; }
.ff-newgrid { color: #8bc34a; font-weight: 600; font-size: 0.8em; }
.ff-reconf { color: #777; font-size: 0.8em; }
table.ff-table tr.ff-conf-new td { background: #10230f; }  /* a confirmation that was a new grid/entity */
.ff-rover { font-size: 0.9em; }
.ff-count { float: right; color: #888; font-weight: 400; }
/* selector qualified with `table.` so it outranks the later `.score-card th`
   rule (right-aligned, for Scores' numeric columns) — else headers right-align
   while data cells left-align and the columns don't line up. */
table.ff-table { width: 100%; border-collapse: collapse; font-size: 0.95em;
  font-variant-numeric: tabular-nums; }
table.ff-table th { font-weight: normal; color: #888; font-size: 0.78em; text-align: left;
  border-bottom: 1px solid #222; padding: 0.15em 0.4em; }
table.ff-table th:first-child { text-align: left; }
table.ff-table td { padding: 0.18em 0.4em; border-bottom: 1px solid #141414; text-align: left; }
table.ff-table tr.ff-disc-hot td { background: #2a1410; }  /* discrepancy that actually costs a needed grid */
.ff-g { font-weight: 700; color: #d4af37; }
.ff-when { color: #888; }
.ff-who { color: #ccc; }
.ff-odds-good { color: #4caf50; font-size: 0.8em; font-weight: 700; cursor: help; }
.ff-odds-one  { color: #888; font-size: 0.8em; cursor: help; }
.ff-empty { color: #6a8d6a; padding: 0.4em 0; font-size: 0.9em; }
/* WAS by band card */
.wasb-band { font-weight: 700; color: #ccc; }
.wasb-cnt { color: #888; font-variant-numeric: tabular-nums; }
.wasb-need { color: #aaa; font-size: 0.9em; }
.wasb-need b { color: #e0a83c; }
tr.wasb-done .wasb-band { color: #5c5; }
tr.wasb-close td { background: rgba(224,168,60,0.08); }
tr.wasb-close .wasb-band { color: #e0a83c; }
.wae-unworked { color: #e0a83c; }
.wae-leg { color: #666; font-size: 0.92em; }
.band-activity-link { margin-left: 1em; color: #3fc7e0; text-decoration: none; font-size: 0.9em;
  border: 1px solid #1f4a55; border-radius: 4px; padding: 0.1em 0.5em; white-space: nowrap; }
.band-activity-link:hover { background: #0f2a30; color: #7fe0f5; }
.mara { display: inline-block; padding: 0px 4px; margin-right: 2px; border-radius: 3px;
  border: 1px solid transparent; background: #7d3cc9; color: #fff;
  font-weight: 600; letter-spacing: 0.02em; vertical-align: middle; }
/* WAE pill — distinct sea-green so it reads apart from MARA (purple) / LoTW
   (blue). Filled = needed (not worked); outline = worked, awaiting QSL. */
.wae-pill { display: inline-block; padding: 0px 4px; margin-left: 3px; border-radius: 3px;
  font-weight: 700; font-size: 0.92em; letter-spacing: 0.02em; vertical-align: middle; }
.wae-new    { background: #2e8b57; color: #fff; }                   /* needed — solid green */
.wae-worked { background: transparent; color: #5cc98c; border: 1px solid #2e8b57; }  /* worked, unconfirmed */
/* "Calling you" — a station transmitting MY callsign right now. Red row, white
   text, floated to the top of the roster. The whole point is to not miss it. */
tr.calling-me td { background: #d11 !important; color: #fff !important; }
tr.calling-me td.dx { font-weight: 800; }
tr.calling-me:hover td { background: #e22 !important; }
.callsyou { display: inline-block; padding: 0 0.35em; margin-left: 0.4em; border-radius: 3px;
  background: #fff; color: #c0392b; font-size: 0.66em; font-weight: 800;
  letter-spacing: 0.04em; vertical-align: middle; animation: callsyou-pulse 1s ease-in-out infinite; }
@keyframes callsyou-pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.45; } }

/* Most Wanted progress matrix — full-width scoreboard below the score cards. */
.rare-matrix { margin: 1.2em 0 0; }
.rare-matrix > summary { cursor: pointer; color: #ff0; font-size: 0.85em; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.05em; padding: 0.3em 0; }
.rm-controls { margin: 0.5em 0; font-size: 0.8em; color: #888; }
.rm-controls button { background: #1a1a1a; color: #aaa; border: 1px solid #333; border-radius: 3px;
  padding: 0.15em 0.6em; margin-right: 0.3em; cursor: pointer; font-family: inherit; font-size: 0.95em; }
.rm-controls button.active { background: #ff0; color: #000; border-color: #ff0; font-weight: 700; }
.rm-scroll { max-height: 72vh; overflow: auto; border: 1px solid #1a1a1a; }
table.rm { border-collapse: collapse; width: auto; font-size: 0.85em; font-variant-numeric: tabular-nums; }
table.rm th { color: #888; font-weight: normal; padding: 0.15em 0.35em; background: #0a0a0a;
  position: sticky; top: 0; border-bottom: 1px solid #222; z-index: 1; }
table.rm td { padding: 0.05em 0.35em; border-bottom: 1px dotted #141414; white-space: nowrap; }
table.rm td.rk  { color: #777; text-align: right; }
table.rm td.ent { color: #ccc; max-width: 15em; overflow: hidden; text-overflow: ellipsis; }
table.rm td.s   { text-align: center; width: 1.6em; color: #333; }
/* Column zebra — alternating columns get a subtle gray so a center cell traces
   cleanly up to its header. Status colors below win on specificity, so the
   confirmed/claimable/etc cells stay vivid on top of the stripe. */
table.rm td:nth-child(even), table.rm th:nth-child(even) { background: #161616; }
table.rm td.s.confirmed { background: #1c5c2e; color: #9f9; }   /* confirmed — green */
table.rm td.s.worked    { background: #5c4a14; color: #fc6; }   /* worked, not confirmed — amber */
table.rm td.s.claimable { background: #0e5a5a; color: #6ff; }   /* matched on Club Log — do OQRS (cyan) */
table.rm td.s.suspect   { background: #6a1b2e; color: #f9a; }   /* logged but not in their log — verify (red) */
/* OQRS claimable / suspect punch-lists above the matrix */
.oqrs-box { margin: 0.6em 0; font-size: 0.85em; }
.oqrs-box > summary { cursor: pointer; font-weight: 600; padding: 0.25em 0; }
.oqrs-box.claim > summary { color: #6ff; }
.oqrs-box.susp  > summary { color: #f9a; }
.oqrs-box.m0oxo > summary { color: #c9f; }   /* M0OXO — separate OQRS channel (violet) */
.oqrs-box .mo-new { color: #1a1a1a; background: #fc6; font-weight: 700; padding: 0 0.35em; border-radius: 3px; font-size: 0.9em; }
.oqrs-box .mo-part { color: #6ff; font-size: 0.9em; }
.oqrs-box .mo-done { color: #6a6; font-size: 0.9em; }
.oqrs-box li.mo-done { opacity: 0.5; }   /* already confirmed — informational, no action */
.oqrs-box ul { margin: 0.3em 0 0.6em 1.2em; padding: 0; list-style: none; }
.oqrs-box li { padding: 0.12em 0; color: #ccc; }
.oqrs-box .rk { color: #777; display: inline-block; width: 3.2em; }
.oqrs-box .mwc { color: #6ad; font-weight: 600; }

/* Per-band mode toggles row */
.band-mode-toggles {
  background: #0a0a0a; padding: 0.4em 0.6em; margin-bottom: 0.4em;
  border-left: 3px solid #444; font-size: 0.85em;
}
.band-mode-toggles label {
  margin-right: 1em; cursor: pointer; user-select: none; color: #ccc;
}
.band-mode-toggles label input { margin-right: 0.3em; vertical-align: middle; }
.band-mode-toggles .empty { color: #666; }

/* Mode DXCC toggle chips (scores panel) */
.mode-chips { display: flex; gap: 0.4em; flex-wrap: wrap; margin: 0.2em 0; }
.mode-chip {
  font-size: 0.82em; padding: 0.15em 0.5em; border-radius: 0.4em;
  cursor: pointer; user-select: none; border: 1px solid #444;
}
.mode-chip.on { background: #1e3320; color: #cfc; border-color: #4a7a4a; }
.mode-chip.off { background: #1a1a1a; color: #888; }
.mode-chip input { margin-right: 0.3em; vertical-align: middle; }
.mode-hint { font-size: 0.72em; color: #777; margin-top: 0.3em; line-height: 1.3; }
.mode-hint .fb-done { color: #6c6; }
.mode-hint .fb-need { color: #c96; }
.aw-setup { cursor: default; }
.aw-setup summary { cursor: pointer; font-weight: 600; color: #cfcfcf; list-style: none; }
.aw-setup summary::-webkit-details-marker { display: none; }
.aw-setup[open] summary { margin-bottom: 0.5em; }
.aw-group { margin: 0.4em 0; }
.aw-cat { font-size: 0.7em; text-transform: uppercase; letter-spacing: 0.06em; color: #888; margin-bottom: 0.25em; }
.aw-boxes { display: flex; flex-wrap: wrap; gap: 0.25em 0.9em; }
.awtoggle { font-size: 0.8em; color: #bbb; white-space: nowrap; }
.awtoggle input { margin-right: 0.3em; vertical-align: middle; }
.waja-detail summary { cursor: pointer; font-weight: 600; color: #cfcfcf; list-style: none; }
.waja-detail summary::-webkit-details-marker { display: none; }
.waja-detail[open] summary { margin-bottom: 0.55em; }
.pref-grid { display: flex; flex-wrap: wrap; gap: 0.3em; }
.pref {
  font-size: 0.95em; padding: 0.16em 0.34em; border-radius: 3px;
  border: 1px solid transparent; line-height: 1.5; white-space: nowrap; cursor: default;
}
.pref-conf { background: #1e3320; color: #8de08d; border-color: #3f6b3f; }       /* confirmed */
.pref-work { background: #322a14; color: #e0c060; border-color: #6b5a2a; }       /* worked, unconfirmed */
.pref-new  { background: #1a1a1a; color: #5a5a5a; }                              /* needed */

/* Single-band content area */
.band-content { /* container for active band's tables */ }
.band-content .empty { color: #666; padding: 1em; }

/* Header row with gear */
.header-row { display: flex; justify-content: space-between; align-items: center; }
.gear-wrap { position: relative; }
.gear-icon {
  font-size: 1.4em; cursor: pointer; user-select: none;
  list-style: none; outline: none; padding: 0.2em 0.4em;
  color: #888;
}
.gear-icon::-webkit-details-marker { display: none; }
.gear-icon::before { content: ""; }
details[open] .gear-icon { color: #fff; }
.gear-panel {
  position: absolute; right: 0; top: 100%; z-index: 100;
  background: #0a0a0a; border: 1px solid #444; padding: 1em;
  min-width: 380px;
  box-shadow: 0 4px 20px rgba(0,0,0,0.7);
}
.gear-panel h3 { margin: 0 0 0.4em; font-size: 0.85em; color: #ff0; font-weight: normal; }
.gear-panel .group { margin-bottom: 1em; }
.gear-panel .checkbox-grid {
  display: grid; grid-template-columns: repeat(4, 1fr); gap: 0.3em 0.6em;
  font-size: 0.85em;
}
.gear-panel label { color: #ccc; cursor: pointer; user-select: none; white-space: nowrap; }
.gear-panel label input { margin-right: 0.3em; vertical-align: middle; }
.gear-panel .scope-grid {
  display: grid;
  grid-template-columns: 4em repeat(3, minmax(4.5em, auto));  /* overridden inline by renderScopeGrid (data-driven) */
  gap: 0.15em 0.6em;
  font-size: 0.78em;
  align-items: center;
}
.gear-panel .scope-grid .band-label { color: #ff0; font-weight: 600; text-align: right; }
.gear-panel .scope-grid .scope-hdr { color: #aaa; font-size: 0.85em; text-align: center; padding-bottom: 0.2em; border-bottom: 1px solid #333; }
.gear-panel .scope-grid .cell { text-align: center; }
.gear-panel .scope-grid .cell label { display: inline; }
.gear-panel .scope-grid .cell input { margin: 0; }
.gear-panel .scope-grid .cell.disabled { color: #333; }
.gear-panel .scope-help { font-size: 0.7em; color: #888; margin-top: 0.4em; max-width: 36em; }
.gear-panel .actions { font-size: 0.8em; margin-top: 0.5em; }
.gear-panel .actions button {
  background: #222; color: #ccc; border: 1px solid #444;
  padding: 0.2em 0.6em; cursor: pointer; margin-right: 0.4em; font-size: 1em;
}
.gear-panel .actions button:hover { background: #333; color: #fff; }
.gear-panel .sync-row { display: flex; align-items: center; gap: 0.6em; margin: 0.3em 0; }
.gear-panel .sync-row button { background: #1a1a1a; color: #ccc; border: 1px solid #444; padding: 0.2em 0.6em; cursor: pointer; font: inherit; }
.gear-panel .sync-row button:hover:not(:disabled) { background: #333; color: #fff; }
.gear-panel .sync-row button:disabled { opacity: 0.5; cursor: wait; }
.gear-panel .sync-status { font-size: 0.78em; color: #888; }
.gear-panel .sync-status.ok { color: #5c5; }
.gear-panel .sync-status.err { color: #f88; }

/* Top-level view tabs (Live / Scores / Log search) */
.view-tabs { display: flex; gap: 0.2em; margin-bottom: 0.6em; border-bottom: 1px solid #333; padding-bottom: 0.1em; }
.view-tabs button {
  background: #0a0a0a; color: #aaa; border: 1px solid #222; border-bottom: none;
  padding: 0.4em 1.2em; cursor: pointer; font-size: 0.95em; font-family: inherit;
  outline: none;
}
.view-tabs button:hover { background: #1a1a1a; color: #eee; }
.view-tabs button.active {
  background: #ff0; color: #000; font-weight: 700; border-color: #ff0;
}
.view-section { display: none; }
.view-section.active { display: block; }

/* Scores — multi-column GT-style W/C/Goal table */
.scores-grid {
  /* Masonry-style multi-column: cards keep natural height and pack vertically,
     so short cards don't leave dead space under tall ones (CSS grid forced
     equal row heights + equal widths). Column count adapts to width. */
  column-width: 20em;
  column-gap: 1.2em;
  font-size: 0.85em;
  font-variant-numeric: tabular-nums;
}
.score-card {
  background: #0a0a0a; border: 1px solid #1a1a1a; padding: 0.4em 0.6em;
  break-inside: avoid; -webkit-column-break-inside: avoid; page-break-inside: avoid;
  margin: 0 0 0.7em;   /* vertical gap between stacked cards (column-gap is horizontal only) */
}
.score-card h3 {
  margin: 0 0 0.3em; font-size: 0.85em; color: #ff0;
  font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em;
  border-bottom: 1px solid #222; padding-bottom: 0.2em;
}
/* Collapsible FFMA-tab section headers — styled like .score-card h3 so the
   look is unchanged, but the whole section folds away to anchor a long scroll. */
.ff-collapse > summary {
  margin: 0; font-size: 0.85em; color: #ff0; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.05em; cursor: pointer;
  border-bottom: 1px solid #222; padding-bottom: 0.2em; list-style: none;
}
.ff-collapse[open] > summary { margin-bottom: 0.4em; }
.score-card table { width: 100%; border-collapse: collapse; font-size: 0.95em; }
.score-card th {
  font-weight: normal; color: #888; font-size: 0.75em; text-align: right;
  padding: 0 0.4em 0.1em; border-bottom: 1px solid #1a1a1a; background: transparent;
}
.score-card th:first-child { text-align: left; }
.score-card td { padding: 0.05em 0.4em; border-bottom: 1px dotted #111; }
.score-card td.s-name  { color: #ccc; }
.score-card td.s-w, .score-card td.s-c, .score-card td.s-g { text-align: right; }
.score-card td.s-w     { color: #fb6; }       /* worked = orange (matches scope-needed accent) */
.score-card td.s-c.complete { color: #5c5; font-weight: 600; }
.score-card td.s-c.partial  { color: #ff5; font-weight: 600; }
.score-card td.s-c.empty    { color: #555; }
.score-card td.s-g     { color: #666; }
/* ATNO table has free-text columns (entity names) so its natural min-width is
   wide; pin it to the card width and let cells wrap, so it stays inside the box
   instead of overflowing when the column is narrow. */
.score-card table.atno-tbl { table-layout: fixed; }
.score-card table.atno-tbl th, .score-card table.atno-tbl td { overflow-wrap: anywhere; white-space: normal; }
/* Contacts-by-mode-by-year stacked bars (vanilla CSS, no charting lib) */
.score-card.mychart .mylegend { font-size: 0.72em; color: #aaa; margin: 0.1em 0 0.5em; }
.mychart .myl  { margin-right: 0.9em; white-space: nowrap; }
.mychart .mysw { display: inline-block; width: 0.7em; height: 0.7em; border-radius: 2px; margin-right: 0.3em; vertical-align: middle; }
.mychart .myrow { display: flex; align-items: center; gap: 0.5em; margin: 0.18em 0; font-size: 0.8em; }
.mychart .myyr  { width: 2.7em; color: #ccc; text-align: right; flex: 0 0 auto; }
.mychart .mybar { flex: 1 1 auto; display: flex; height: 1.2em; border-radius: 2px; overflow: hidden; background: #1a1a1a; }
.mychart .myseg { display: flex; align-items: center; justify-content: center; font-size: 0.8em; color: #111; font-weight: 600; overflow: hidden; min-width: 0; }
.mychart .mytot { width: 3.6em; text-align: right; color: #999; flex: 0 0 auto; }
.scores-totals { color: #888; font-size: 0.85em; margin-top: 1em; }

.log-search-input, .log-search-select {
  background: #1a1a1a; color: #eee; border: 1px solid #333;
  padding: 0.3em 0.5em; font-family: inherit; font-size: 0.9em;
}
.log-search-input { width: 9em; }
.log-search-input.wide { width: 13em; }
.log-search-input:focus, .log-search-select:focus { outline: none; border-color: #ff0; }
.log-search-filters {
  display: flex; gap: 0.4em; flex-wrap: wrap; align-items: center; margin-bottom: 0.4em;
}
.log-search-filters label { color: #888; font-size: 0.8em; }
.log-search-meta { color: #888; font-size: 0.85em; margin-left: 0.6em; flex: 1; }
.conf-date { color: #7fe0a0; font-variant-numeric: tabular-nums; white-space: nowrap; }
.conf-new { display: inline-block; padding: 0 0.4em; border-radius: 3px; font-size: 0.72em; font-weight: 800; letter-spacing: 0.02em; margin-right: 0.25em; }
.conf-new.nd { background: #2ecc71; color: #063a1a; }   /* new entity */
.conf-new.nb { background: #2a4a6a; color: #cfe6ff; }   /* new band-slot */
.conf-new.ng { background: #6b5a1a; color: #f5d76e; }   /* new grid */
.log-search-pager { display: flex; gap: 0.4em; align-items: center; font-size: 0.85em; color: #aaa; }
.log-search-pager button {
  background: #1a1a1a; color: #ccc; border: 1px solid #333;
  padding: 0.2em 0.7em; cursor: pointer; font-family: inherit; font-size: 0.9em;
}
.log-search-pager button:hover:not(:disabled) { background: #2a2a2a; color: #fff; }
.log-search-pager button:disabled { opacity: 0.3; cursor: default; }
.log-search-results { margin-top: 0.4em; border-top: 1px solid #1a1a1a; }
.log-search-results table { font-size: 0.82em; }
.log-search-results td.q-call { color: #5cf; font-weight: 600; }
.log-search-results td.q-conf.lotw { color: #5c5; }
.log-search-results td.q-conf.unconf { color: #777; }
.log-search-results .empty { color: #666; padding: 0.5em; }
.log-search-clear {
  color: #888; font-size: 0.8em; cursor: pointer; user-select: none;
  padding: 0.2em 0.5em;
}
.log-search-clear:hover { color: #ff0; }

/* ---- Mobile / narrow screens (iPhone over Tailscale, couch tablet) ---- */
@media (max-width: 640px) {
  body { margin: 0.45em; }
  h1 { font-size: 1.25em; }
  /* bump the dense desktop table sizes up to something readable on a phone */
  table { font-size: 0.92em; }
  th { font-size: 0.82em; }
  /* the wide spots table scrolls inside its own box instead of blowing out
     the page width (which otherwise makes the whole layout pan/zoom) */
  .band-content { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  /* view tabs wrap to multiple rows with finger-sized targets */
  .view-tabs { flex-wrap: wrap; gap: 0.3em; }
  .view-tabs button { flex: 1 0 auto; padding: 0.6em 0.5em; font-size: 1em; }
  .tab-strip button { padding: 0.5em 0.7em; font-size: 0.95em; }
  /* controls: stack the checkboxes (kill the inline margin-left) + bigger boxes */
  .controls label { display: block; margin: 0.7em 0 0 !important; line-height: 1.6; }
  .controls input[type="checkbox"] { transform: scale(1.3); margin-right: 0.5em; vertical-align: middle; }
  .cleartx { margin-left: 1em; font-size: 0.85em; color: #7fd7c0; opacity: 0.9; white-space: nowrap; }
  .cleartx.btn { cursor: pointer; background: #114433; border: 1px solid #22aa66; border-radius: 4px; padding: 2px 9px; color: #9fe6cc; }
  .cleartx.btn:hover { background: #1c9955; color: #012; }
  /* Persistent header Halt TX — a stop control must never live only inside a spot row
     that can age out mid-transmit. Dark-red when armed, bright-red while keying. */
  .halttx { margin-left: 0.8em; font-size: 0.85em; cursor: pointer; white-space: nowrap;
            font-weight: bold; border-radius: 4px; padding: 2px 11px;
            background: #2a1414; color: #ffb3ab; border: 1px solid #8a4b46; }
  .halttx:hover { background: #7a2018; color: #fff; }
  .halttx.keying { background: #c92a2a; color: #fff; border-color: #ff6b6b; }
  /* WSJT-X live TX-state readout */
  .wsjtxstat { margin-left: 0.8em; font-size: 0.82em; font-family: monospace; padding: 2px 8px; border-radius: 4px; white-space: nowrap; vertical-align: middle; }
  .wsjtxstat:empty { display: none; }
  .wsjtxstat.idle { color: #8792a0; border: 1px solid #2a3340; }
  .wsjtxstat.armed { color: #9fe6cc; border: 1px solid #22aa66; }
  .wsjtxstat.tx { color: #fff; background: #a11; border: 1px solid #f44; animation: txpulse 1s infinite; }
  @keyframes txpulse { 50% { background: #d22; } }
  /* Station explode-down */
  button.rowexpand { background: none; border: none; color: #5f8a72; cursor: pointer; font-size: 0.95em; padding: 0 5px; line-height: 1; }
  button.rowexpand:hover { color: #9fe6cc; }
  button.rowexpand.open { color: #ffd24a; }
  td.exp { width: 1.4em; text-align: center; padding: 0; }
  tr.detail-row > td { background: #0a1410; border-bottom: 2px solid #1c3a2c; padding: 8px 14px; }
  .stn-detail { font-size: 0.9em; display: flex; align-items: flex-start; gap: 1.2em; }
  .stn-thread { flex: 0 1 auto; min-width: 0; }
  /* Per-station control panel (MOCKUP — buttons not wired yet). */
  .stn-ctrls { margin-left: auto; display: flex; flex-direction: row; gap: 6px; flex: 0 0 auto; padding-top: 2px; align-items: flex-start; }
  .stnbtn { -webkit-appearance: none; appearance: none; border: 1px solid #3a5563; background: #17242b; color: #cfe3ee; font: inherit; font-size: 0.92em; padding: 5px 12px; border-radius: 5px; cursor: pointer; display: flex; align-items: center; justify-content: center; text-align: center; white-space: nowrap; transition: background .12s, border-color .12s; }
  .stnbtn:hover { background: #1e2f38; }
  /* Enable TX default = neutral (base .stnbtn). Green = armed toward THIS station,
     red = transmitting to it — both driven by live WSJT-X Status (dx_call match). */
  .stnbtn.tx-enable.armed { background: #2f9e44; border-color: #37b24d; color: #04210d; font-weight: bold; }
  .stnbtn.tx-enable.armed:hover { background: #33ab4a; }
  .stnbtn.tx-enable.tx { background: #c92a2a; border-color: #ff6b6b; color: #fff; font-weight: bold; }
  .stnbtn.tx-enable.tx:hover { background: #d63030; }
  .stnbtn.tx-halt { border-color: #8a4b46; color: #ffb3ab; }
  .stnbtn.tx-halt:hover { background: #34211f; }
  .stnbtn.tx-clear:hover { background: #1b2b3a; }
  .stn-state { display: inline-block; margin-bottom: 7px; padding: 2px 10px; border-radius: 10px; font-weight: bold; }
  .stn-state.cq { background: #123048; color: #7cf; }
  .stn-state.answering, .stn-state.report, .stn-state.roger, .stn-state.working { background: #143a24; color: #7f7; }
  .stn-state.finishing { background: #3a2a12; color: #fc7; }
  .stn-state.heard { background: #232323; color: #999; }
  /* Plain inline-block columns — NOT a table, so it can't inherit the global
     table{width:100%} and can't couple to / stretch the main live-view table. */
  .stn-thread { display: inline-block; font-size: 0.9em; margin: 4px 0 2px; }
  .stn-thread .ln { white-space: nowrap; line-height: 1.5; }
  .stn-thread .ln > span { display: inline-block; margin-right: 0.6em; vertical-align: baseline; }
  .stn-thread .c-t  { width: 4.6em; color: #6a90a8; }
  .stn-thread .c-db { width: 2.3em; text-align: right; font-variant-numeric: tabular-nums; color: #8fa8b4; }
  .stn-thread .c-dt { width: 2.5em; text-align: right; font-variant-numeric: tabular-nums; color: #8fa8b4; }
  .stn-thread .c-fq { width: 2.7em; text-align: right; font-variant-numeric: tabular-nums; color: #8fa8b4; }
  .stn-thread .c-m  { margin-right: 0; color: #d3e6f0; }
  .stn-thread .hdr > span { color: #56707e; border-bottom: 1px solid #1c3a2c; }
  .stn-thread .mine > span { color: #ffd24a; font-weight: bold; }
  .stn-mine { margin-top: 7px; padding-top: 6px; border-top: 1px dashed #244; color: #ffd24a; }
  .stn-empty { color: #667; }
  /* Spots table sized to content (not the global table{width:100%}) via an inline
     style="width:max-content" on the element — 'auto' didn't hold, max-content does.
     Black space to the right on wide windows; max-width:100% keeps it on a phone. */
  .band-activity-link { display: inline-block; margin: 0.7em 0 0 !important; padding: 0.4em 0; }
  .legend { flex-wrap: wrap; gap: 0.5em 1em; margin-top: 0.6em; }
  /* score cards: single full-width column */
  .scores-grid { columns: 1; column-width: auto; }
  /* log search: fixed-width inputs -> fill the row; pager wraps; results scroll */
  .log-search-input, .log-search-select {
    width: auto; flex: 1 1 8em; font-size: 1em; padding: 0.45em 0.5em;
  }
  .log-search-input.wide { flex: 1 1 100%; }      /* entity field = its own row */
  .log-search-meta { flex: 1 1 100%; margin-left: 0; }
  .log-search-pager { flex-wrap: wrap; gap: 0.45em; }
  .log-search-pager button { padding: 0.45em 0.8em; font-size: 0.95em; }
  .log-search-results { overflow-x: auto; -webkit-overflow-scrolling: touch; }
}

/* Push-alerts config panel */
.alerts-panel { margin: 0.4em 0 0.6em; border: 1px solid #1a1a1a; background: #080808; padding: 0.2em 0.6em; }
.alerts-panel > summary { cursor: pointer; color: #ff0; font-size: 0.85em; font-weight: 600; list-style: none; }
.alerts-panel > summary::-webkit-details-marker { display: none; }
.alerts-body { margin: 0.5em 0; font-size: 0.85em; }
.alerts-warn { color: #fb6; margin-bottom: 0.5em; }
.alerts-warn code { color: #ffd; }
.alerts-top { margin-bottom: 0.5em; }
.alerts-saved { color: #5c5; margin-left: 0.8em; font-size: 0.85em; }
.alerts-credrow { margin-bottom: 0.4em; }
.alerts-ok { color: #5c5; font-weight: 600; }
.alerts-credrow a { color: #6cf; }
.alerts-creds { margin-bottom: 0.6em; padding: 0.4em 0.5em; background: #0d0d0d; border: 1px solid #1a1a1a; }
.alerts-creds input { background: #1a1a1a; color: #eee; border: 1px solid #333; padding: 0.3em 0.5em; margin-right: 0.4em; font-family: inherit; font-size: 0.9em; width: 14em; max-width: 45%; }
.alerts-creds button { background: #1a1a1a; color: #ccc; border: 1px solid #333; padding: 0.3em 0.8em; cursor: pointer; font-family: inherit; }
.alerts-creds button:hover { background: #2a2a2a; color: #fff; }
table.alerts-matrix { border-collapse: collapse; font-variant-numeric: tabular-nums; }
table.alerts-matrix th, table.alerts-matrix td { padding: 0.1em 0.55em; text-align: center; border-bottom: 1px solid #141414; }
table.alerts-matrix th { color: #ff0; font-size: 0.78em; }
table.alerts-matrix th.alerts-sub { color: #888; font-weight: normal; font-size: 0.68em; }
table.alerts-matrix td.alerts-band, table.alerts-matrix th:first-child { text-align: right; color: #aaa; }
table.alerts-matrix input[type="checkbox"] { margin: 0; }
</style>
</head><body>
<div class="header-row">
  <h1>Grayline — live from GoCluster</h1>
  <span id="cleartx" class="cleartx" title="Clearest TX audio slot from live decodes"></span>
  <button id="halttx" class="halttx" type="button" onclick="haltTxMain()" style="display:none"
    title="Halt WSJT-X TX now — works even if the station's spot has scrolled off the list">⏹ Halt TX</button>
  <span id="wsjtxstat" class="wsjtxstat" title="WSJT-X TX state — what you're sending right now"></span>
  <details class="gear-wrap">
    <summary class="gear-icon">⚙</summary>
    <div class="gear-panel">
      <div class="group">
        <h3>Bands</h3>
        <div class="checkbox-grid" id="settings_bands"></div>
      </div>
      <div class="group">
        <h3>Modes</h3>
        <div class="checkbox-grid" id="settings_modes"></div>
      </div>
      <div class="group">
        <h3>Award scopes per band</h3>
        <div class="scope-grid" id="settings_scopes"></div>
        <div class="scope-help">
          ARRL-tracked award scopes only. Personal goals
          (DXCC-FT8-only, etc.) coming as a separate Custom Goals
          section.
        </div>
      </div>
      <div class="group">
        <h3>Spotter radius per band (mi)</h3>
        <div class="checkbox-grid" id="settings_radius"></div>
        <div class="scope-help">
          Applies when "Local spotters only" is checked. Blank = tiered
          default (HF 300, 6m+ 150); enter a value to override a band.
        </div>
      </div>
      <div class="group">
        <h3>Log Sync</h3>
        <div class="sync-row">
          <button id="sync_qrz">Sync QRZ Logbook</button>
          <span class="sync-status" id="sync_qrz_status">…</span>
        </div>
        <div class="sync-row">
          <button id="sync_lotw">Sync LoTW</button>
          <span class="sync-status" id="sync_lotw_status">…</span>
        </div>
        <div class="scope-help">QRZ is a full manual pull; LoTW also auto-syncs hourly. Pills refresh on sync.</div>
      </div>
      <div class="actions">
        <button id="settings_all_bands">All bands</button>
        <button id="settings_no_bands">No bands</button>
        <button id="settings_all_modes">All modes</button>
        <button id="settings_no_modes">No modes</button>
        <button id="settings_reset_scopes">Reset scopes to defaults</button>
        <button id="settings_reset_radii">Reset radii to defaults</button>
      </div>
    </div>
  </details>
</div>
<div class="status" id="status">Loading…</div>
<div class="view-tabs">
  <button data-view="live" class="active">Live</button>
  <button data-view="scores">Scores</button>
  <button data-view="ffma">FFMA</button>
  <button data-view="rares">Most Wanted</button>
  <button data-view="log">Log search</button>
</div>
<div class="view-section active" id="view_live">
  <div class="controls">
    <label><input type="checkbox" id="show_wanted"> Show wanted only</label>
    <label style="margin-left:1em" title="CQ DX Marathon — annual, worked-based: entities + CQ zones not yet worked this year. Official 346-entity / 40-zone list."><input type="checkbox" id="marathon_on"> DX Marathon needed (official 346/40)</label>
    <label style="margin-left:1em" title="WAE (Worked All Europe, DARC) — pill only when a spotted station is a WAE country you still NEED (unconfirmed). Silent on WAE countries you've already confirmed."><input type="checkbox" id="wae_on"> WAE needed</label>
    <label style="margin-left:1em" title="Re-weight FFMA grid rarity by reachability from your QTH (HOME_GRID): globally-rare grids in your single-hop Es sweet spot get discounted; far/double-hop ones amplified. Adds the Es-hop band (1H/2H) to the badge."><input type="checkbox" id="ffma_qth"> FFMA: rare for my QTH</label>
    <label style="margin-left:1em"><input type="checkbox" id="filter300"> Local spotters only (HF &le;300 mi, VHF+ &le;150 mi of __MY_GRID__)</label>
    <label style="margin-left:1em" title="Show beacon spots — /B callsigns and BEACON-tagged skimmer spots (incl. the NCDXF beacons). Off by default: beacons are propagation markers, not workable new stations."><input type="checkbox" id="show_beacons"> &#x1F4E1; Beacons</label>
    <a href="/bands" target="_blank" rel="noopener" class="band-activity-link" title="Open the Band Activity bar graph (CW/SSB/Digital × contest bands, local-filtered) in a new tab — a contest 'which band is hot' tool, kept off the main page">&#x1F4CA; Band Activity &#x2197;</a>
    <a href="/rotor" target="_blank" rel="noopener" class="band-activity-link" title="Manual beam control (HD-73 via rotctld) — compass buttons, degree entry, stop. Opens in a new tab.">&#x1F9ED; Rotor &#x2197;</a>
    <a href="/awards" target="_blank" rel="noopener" class="band-activity-link" title="Award Dashboard — band × award × mode drill-down (DXCC / WAS / VUCC / FFMA, per band, per mode) plus the 10-band DXCC rollup. Green=confirmed, amber=worked-pending, red=needed. The FFMA grid map is one selection here. Opens in a new tab.">&#x1F3C6; Awards &#x2197;</a>
    <a href="/ffma_map" target="_blank" rel="noopener" class="band-activity-link" title="The 488 FFMA grids as a wall map — green = confirmed (LoTW), amber = worked-pending, red = needed (brighter = rarer). Sourced from your LoTW mirror. Opens in a new tab.">&#x1F5FA; Grid Map &#x2197;</a>
    <a href="/peers" target="_blank" rel="noopener" class="band-activity-link" title="What your peer group is working — who each local is calling/working, from your own decodes (no tuning to their freq). Add/remove calls right on the page. Opens in a new tab.">&#x1F4E1; Peers &#x2197;</a>
    <a href="/dxpedition" target="_blank" rel="noopener" class="band-activity-link" title="Announced DXpeditions (NG3K ADXO) cross-referenced against your worked/confirmed log — only entities and band-slots you still need, with live ones flagged and QSL route shown. Opens in a new tab.">&#x1F30D; DXpeditions &#x2197;</a>
    <span class="legend">
      <span style="color:#f0f">callsign new</span> ·
      <span style="color:#ff5">worked</span> ·
      <span style="color:#5c5">confirmed</span> ·
      <span style="color:#000;background:#ffa500;padding:0 4px;border-radius:2px">scope needed</span>
    </span>
  </div>
  <details class="alerts-panel" id="alerts_panel">
    <summary>&#x1F514; Push alerts <span id="alerts_state" class="ff-count"></span></summary>
    <div id="alerts_body" class="alerts-body">Loading…</div>
  </details>
  <style>
  .dxp-badge{background:#1c3a2a;border:1px solid #2f5a41;border-radius:4px;color:#8ff0be;font-size:10px;font-weight:700;padding:1px 5px;margin-left:5px;letter-spacing:.3px;white-space:nowrap}
  .card-badge{background:#2a2314;border:1px solid #4a3d1c;border-radius:4px;color:#e0c078;font-size:10px;font-weight:700;padding:1px 5px;margin-left:5px;letter-spacing:.3px;white-space:nowrap}
  .dxp-badge.six{background:#5a2f1f;border-color:#8a4f2f;color:#ffcf9a}
  tr.dxp-row td{background:#111e18}
  tr.dxp-row.dxp-sticky td{background:#0e1a14}
  </style>
  <div class="tab-strip" id="tab_strip"></div>
  <div class="band-mode-toggles" id="band_mode_toggles"></div>
  <div class="band-content" id="band_content"></div>
</div>
<div class="view-section" id="view_scores">
  <div class="scores-grid" id="scores_grid">Loading…</div>
  <div class="scores-totals" id="scores_totals"></div>
</div>
<div class="view-section" id="view_ffma">
  <div id="ffma_panel">Loading…</div>
</div>
<div class="view-section" id="view_rares">
  <div id="rare_matrix">Loading…</div>
</div>
<div class="view-section" id="view_log">
  <div class="log-search-filters">
    <input type="text" id="lf_call" class="log-search-input" placeholder="callsign…" autocomplete="off">
    <select id="lf_band" class="log-search-select">
      <option value="">any band</option>
      <option value="160m">160m</option><option value="80m">80m</option>
      <option value="60m">60m</option><option value="40m">40m</option>
      <option value="30m">30m</option><option value="20m">20m</option>
      <option value="17m">17m</option><option value="15m">15m</option>
      <option value="12m">12m</option><option value="10m">10m</option>
      <option value="6m">6m</option><option value="2m">2m</option>
      <option value="1.25m">1.25m</option><option value="70cm">70cm</option>
      <option value="33cm">33cm</option><option value="23cm">23cm</option>
      <option value="13cm">13cm</option><option value="9cm">9cm</option>
      <option value="6cm">6cm</option><option value="3cm">3cm</option>
    </select>
    <select id="lf_mode" class="log-search-select">
      <option value="">any mode</option>
      <option value="CW">CW</option>
      <option value="FT8">FT8</option><option value="FT4">FT4</option>
      <option value="SSB">SSB</option><option value="USB">USB</option>
      <option value="LSB">LSB</option><option value="AM">AM</option>
      <option value="FM">FM</option>
      <option value="RTTY">RTTY</option><option value="PSK31">PSK31</option>
      <option value="MFSK">MFSK</option><option value="JT65">JT65</option>
      <option value="JT9">JT9</option><option value="MSK144">MSK144</option>
      <option value="Q65">Q65</option><option value="JS8">JS8</option>
    </select>
    <input type="text" id="lf_dxcc" class="log-search-input wide" placeholder="entity (e.g. Russia)" autocomplete="off">
    <input type="text" id="lf_grid" class="log-search-input" placeholder="grid (e.g. FN31)" autocomplete="off">
    <span class="log-search-clear" id="lf_clear">clear</span>
    <label id="lf_confirm_wrap" style="color:#aaa;font-size:0.82em;display:inline-flex;align-items:center;gap:4px;cursor:pointer;white-space:nowrap"><input type="checkbox" id="lf_confirmed"> &#x1F7E2; recent confirmations</label>
    <span class="log-search-meta" id="log_search_meta"></span>
  </div>
  <div class="log-search-pager">
    <label>per page</label>
    <select id="lf_pagesize" class="log-search-select">
      <option value="25">25</option>
      <option value="50">50</option>
      <option value="100" selected>100</option>
      <option value="200">200</option>
      <option value="500">500</option>
    </select>
    <button id="lf_first">«</button>
    <button id="lf_prev">‹ Prev</button>
    <span id="lf_pageinfo">page 1 / 1</span>
    <button id="lf_next">Next ›</button>
    <button id="lf_last">»</button>
  </div>
  <div class="log-search-results" id="log_search_results"></div>
</div>
<script>
// Operator identity, injected from config.json at serve time.
const MY_CALLSIGN = "__MY_CALLSIGN__".toUpperCase();
const PEER_RADIUS_MI = __PEER_RADIUS_MI__;
const BAND_ORDER = ["3cm","6cm","9cm","13cm","23cm","33cm","70cm","1.25m","2m","6m","10m","12m","15m","17m","20m","30m","40m","60m","80m","160m"];
// Per-band award scopes — drives which cells get the orange highlight treatment.
const DXCC_BANDS = new Set(["160m","80m","60m","40m","30m","20m","17m","15m","12m","10m","6m"]);
const GRID_BANDS = new Set(["6m","2m","1.25m","70cm","33cm","23cm","13cm","9cm","6cm","3cm"]);
// Per-band spotter radius. Tiered defaults: HF = 300 mi; 6m and up
// (VHF/UHF) = 150 mi (localized — nearer spotters are the signal).
// Unlisted bands fall back to 300. Any band can be overridden in the
// settings panel; overrides persist in localStorage and win over the
// tiered default.
const RADIUS_HF_MI = 300;
const RADIUS_VHF_MI = 150;
const VHF_PLUS_BANDS = new Set(
  ["6m","2m","1.25m","70cm","33cm","23cm","13cm","9cm","6cm","3cm","1.25cm"]);
function defaultRadiusForBand(band){
  return VHF_PLUS_BANDS.has(band) ? RADIUS_VHF_MI : RADIUS_HF_MI;
}
let bandRadiusOverride = {};
try {
  bandRadiusOverride =
    JSON.parse(localStorage.getItem("grayline_band_radius") || "{}") || {};
} catch (e) { bandRadiusOverride = {}; }
function saveBandRadius(){
  localStorage.setItem("grayline_band_radius",
    JSON.stringify(bandRadiusOverride));
}
function radiusForBand(band){
  const o = bandRadiusOverride[band];
  return (typeof o === "number" && o > 0) ? o : defaultRadiusForBand(band);
}
// Common ADIF modes — pre-seed the gear-panel "Modes" list so users can
// disable rare modes (WSPR, SSTV, etc.) BEFORE the first spot of that mode
// arrives, instead of having to wait for traffic to reveal the checkbox.
// Rare modes still appear dynamically when their spots land. Order is
// roughly: voice, CW, then digital from most-common to less. The actual
// display sort is alphabetical so this just controls which checkboxes are
// guaranteed to be present.
const COMMON_MODES = [
  "CW", "SSB", "USB", "LSB", "AM", "FM",
  "FT8", "FT4", "RTTY", "PSK31", "JS8", "MSK144",
  "JT65", "JT9", "Q65", "FST4", "WSPR"
];

// FFMA — Fred Fish Memorial Award. 488 CONUS-48 grid squares to be
// worked on 6m. The grid list is canonical from ARRL, injected at server
// render time from data/ffma_grids.json.
const FFMA_GRIDS = new Set([__FFMA_GRIDS_INJECT__]);
function isFfmaGrid(grid4) {
  if (!grid4) return false;
  return FFMA_GRIDS.has(grid4.toUpperCase().slice(0, 4));
}
function bandIdx(b) { const i = BAND_ORDER.indexOf(b); return i < 0 ? 99 : i; }
function fmtAge(s) {
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s/60) + "m";
  return Math.floor(s/3600) + "h";
}
function escapeHTML(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

// Persist the filter toggle in localStorage
const filterCB = document.getElementById("filter300");
filterCB.checked = localStorage.getItem("grayline_filter300") === "1";
filterCB.addEventListener("change", () => {
  localStorage.setItem("grayline_filter300", filterCB.checked ? "1" : "0");
  refresh();
});

// "Show wanted" filter — show only spots where any enabled scope status === 'new'
const showWantedCB = document.getElementById("show_wanted");
showWantedCB.checked = localStorage.getItem("grayline_show_wanted") === "1";
showWantedCB.addEventListener("change", () => {
  localStorage.setItem("grayline_show_wanted", showWantedCB.checked ? "1" : "0");
  refresh();
});

// DX Marathon (opt-in, CQ award — off by default like the other non-ARRL extras).
const marathonCB = document.getElementById("marathon_on");
marathonCB.checked = localStorage.getItem("grayline_marathon") === "1";
marathonCB.addEventListener("change", () => {
  localStorage.setItem("grayline_marathon", marathonCB.checked ? "1" : "0");
  refresh();
});

const waeCB = document.getElementById("wae_on");
waeCB.checked = localStorage.getItem("grayline_wae") === "1";
waeCB.addEventListener("change", () => {
  localStorage.setItem("grayline_wae", waeCB.checked ? "1" : "0");
  refresh();
});

// FFMA Tier 1: personalize grid rarity to HOME_GRID reachability (opt-in overlay).
const ffmaQthCB = document.getElementById("ffma_qth");
ffmaQthCB.checked = localStorage.getItem("grayline_ffma_qth") === "1";
ffmaQthCB.addEventListener("change", () => {
  localStorage.setItem("grayline_ffma_qth", ffmaQthCB.checked ? "1" : "0");
  refresh();
});

// Beacons: hide /B and BEACON-tagged spots by default (propagation markers, not
// workable new stuff). Toggle on to see them. Per-viewer localStorage pref.
const beaconsCB = document.getElementById("show_beacons");
beaconsCB.checked = localStorage.getItem("grayline_show_beacons") === "1";   // default OFF = beacons hidden
beaconsCB.addEventListener("change", () => {
  localStorage.setItem("grayline_show_beacons", beaconsCB.checked ? "1" : "0");
  refresh();
});

// ---- Per-band award scope settings (replaces mode_aware + needed_only) ----
//
// Each band has a set of available scopes; each scope is independently toggleable.
// Defaults follow the ARRL-tracked-only principle: only ship scopes ARRL actually
// issues as awards, with sane defaults that match what most operators chase out
// of the box. Personal goals (DXCC-FT8-only, etc.) live in a future Custom
// Goals section — not in default settings.
//
// Per-band scopes are band-slot awards only (one QSO per band, any mode):
//   HF (160m–10m):     DXCC-Mixed
//   6m:                DXCC-Mixed, VUCC
//   2m and above:      VUCC
// The mode DXCCs (CW/Phone/Digital) are entity-level GLOBAL awards (one QSO per
// mode, any band) — they live in the scores-panel Mode-DXCC toggles, not here.
//
// FFMA (6m CONUS-48 grids) is intentionally not yet exposed — needs the
// strict-grid-list constraint wired up first.
// Per-band grid = the band-slot award only (Challenge / 5BDXCC / DXCC-Mixed).
// "band slot is band slot" — one QSO per band, any mode, fills it.
const ALL_DXCC_SCOPES = ["DXCC-Mixed"];
// Mode DXCCs (CW/Phone/Digital) are ENTITY-level (any band) GLOBAL awards — one
// QSO per mode on any band earns the slot. They render as pills gated on the
// award still being active (<100 confirmed), not as per-band toggles. The
// entity×band×mode grain is a personal goal, off by default (the data lives in
// dxcc_band_modeclass_status, intentionally unused here).
const MODE_SCOPE_OF = {CW: "DXCC-CW", Phone: "DXCC-Phone", Digital: "DXCC-Digital"};
const MODE_DXCC_TARGET = 100;
// Grid-family scopes. FFMA is 6m only (CONUS-48 grids); VUCC is 6m+ (any grid).
const ALL_GRID_SCOPES = ["FFMA", "VUCC"];

function availableScopesForBand(band) {
  const scopes = [];
  if (DXCC_BANDS.has(band)) scopes.push(...ALL_DXCC_SCOPES);
  if (band === "6m") scopes.push("FFMA");
  if (GRID_BANDS.has(band)) scopes.push("VUCC");
  return scopes;
}

function defaultScopesForBand(band) {
  const out = {};
  if (DXCC_BANDS.has(band)) out["DXCC-Mixed"] = true;
  if (band === "6m") out["FFMA"] = true;
  if (GRID_BANDS.has(band)) out["VUCC"] = true;
  return out;
}

// Award scope storage uses explicit true/false per scope-band combo (rather
// than delete-on-off) so future scope additions can fill in defaults without
// clobbering user choices. A scope key not in stored prefs is treated as
// "never seen by this user," and gets its default state on next load.
function loadAwardScopes() {
  let stored = null;
  try {
    const raw = localStorage.getItem("grayline_award_scopes");
    if (raw) stored = JSON.parse(raw);
  } catch (e) { /* ignored */ }
  const out = {};
  for (const b of BAND_ORDER) {
    const defaults = defaultScopesForBand(b);
    const userPrefs = (stored && stored[b]) || {};
    out[b] = {};
    for (const sc of availableScopesForBand(b)) {
      if (sc in userPrefs) {
        out[b][sc] = !!userPrefs[sc];               // user has explicit choice
      } else {
        out[b][sc] = !!defaults[sc];                // new scope, take default state
      }
    }
  }
  return out;
}
function saveAwardScopes(scopes) {
  localStorage.setItem("grayline_award_scopes", JSON.stringify(scopes));
}
let awardScopes = loadAwardScopes();

// Mode DXCC (CW/Phone/Digital) — global, entity-level. Confirmed counts arrive
// from /api/scores (j.dxcc); a mode auto-retires (stops highlighting spots) at
// 100 confirmed. modeOverrides holds explicit user choices — re-arm to chase
// endorsements past 100, or mute a mode early; absent → automatic behavior.
let modeAwardConfirmed = {};   // {CW: 132, Phone: 65, Digital: 209}
function loadModeOverrides() {
  try { return JSON.parse(localStorage.getItem("grayline_mode_overrides") || "{}"); }
  catch (e) { return {}; }
}
let modeOverrides = loadModeOverrides();
function saveModeOverrides() {
  localStorage.setItem("grayline_mode_overrides", JSON.stringify(modeOverrides));
}

// Cross-tab / cross-window live sync. awardScopes + modeOverrides are read from
// localStorage ONCE at page load into these in-memory copies. When you change a
// scope in ANOTHER window (Fred runs several — per-band windows), that window
// writes localStorage but this tab's in-memory copy stays frozen — so an older
// tab silently renders with stale scopes (a needed entity un-highlighted, e.g.
// RI1FJL on 30m with DXCC-Mixed toggled on elsewhere but off here). The `storage`
// event fires in every OTHER tab of this origin on a localStorage write — re-read
// the affected copy and re-render so all open windows stay consistent.
window.addEventListener("storage", (e) => {
  if (e.key === "grayline_award_scopes") {
    awardScopes = loadAwardScopes();
    refresh();
  } else if (e.key === "grayline_mode_overrides") {
    modeOverrides = loadModeOverrides();
    refresh();
  }
});

function modeAwardActive(key) {
  if (key in modeOverrides) return !!modeOverrides[key];   // explicit user choice
  const c = modeAwardConfirmed[key];
  if (c == null) return true;                              // unknown until scores load → show
  return c < MODE_DXCC_TARGET;                             // auto-retire at target
}

// ===== Scores-panel award visibility (the "Scores setup" toggles) =====
// Which award rows appear in the Scores panel. ARRL-tracked awards are ON by
// default; JARL / CQ / personal awards are OPT-IN (off) — the ARRL-default +
// personal-extension rule. User choices persist in localStorage and win over
// the default. Grouped by issuing org for the settings UI.
const AWARD_DEFS = [
  // key,            label,              cat,     default-on
  ["dxcc_mixed",     "DXCC Mixed",       "ARRL",  true],
  ["dxcc_cw",        "DXCC CW",          "ARRL",  true],
  ["dxcc_phone",     "DXCC Phone",       "ARRL",  true],
  ["dxcc_digital",   "DXCC Digital",     "ARRL",  true],
  ["dxcc_satellite", "DXCC Satellite",   "ARRL",  true],
  ["dxcc_by_band",   "DXCC by Band",     "ARRL",  true],
  ["challenge",      "DXCC Challenge",   "ARRL",  true],
  ["nbdxcc",         "5BDXCC / NBDXCC",  "ARRL",  true],
  ["honor_roll",     "DXCC Honor Roll",  "ARRL",  true],
  ["was",            "WAS",              "ARRL",  true],
  ["5bwas",          "5BWAS",            "ARRL",  true],
  ["was_cw",         "WAS CW",           "ARRL",  true],
  ["was_phone",      "WAS Phone",        "ARRL",  true],
  ["was_digital",    "WAS Digital",      "ARRL",  true],
  ["was_band",       "WAS by Band",      "ARRL",  true],
  ["triple_play",    "Triple Play",      "ARRL",  true],
  ["wac",            "WAC",              "ARRL",  true],
  ["ffma",           "FFMA (6m)",        "ARRL",  true],
  ["vucc",           "VUCC by band",     "ARRL",  true],
  ["vucc_satellite", "VUCC Satellite",   "ARRL",  true],
  ["waz",            "WAZ",              "CQ",    false],
  ["wpx",            "WPX (prefixes)",   "CQ",    false],
  ["wae",            "WAE (Europe)",     "DARC",  false],
  ["waja",           "WAJA (Japan)",     "JARL",  false],
];
const AWARD_DEFAULT = Object.fromEntries(AWARD_DEFS.map(d => [d[0], d[3]]));
const AWARD_LABEL   = Object.fromEntries(AWARD_DEFS.map(d => [d[0], d[1]]));
function loadAwardVis() {
  try { return JSON.parse(localStorage.getItem("grayline_award_visibility") || "{}"); }
  catch (e) { return {}; }
}
let awardVis = loadAwardVis();
function saveAwardVis() {
  localStorage.setItem("grayline_award_visibility", JSON.stringify(awardVis));
}
function awardOn(key) {
  if (key in awardVis) return !!awardVis[key];             // explicit user choice
  return AWARD_DEFAULT[key] !== false;                     // default (ARRL on, else off)
}
let lastScores = null;          // most recent /api/scores payload — for instant re-render on toggle
let lastWorkedRev = null;       // server worked-state revision from /spots.json; change => re-fetch scores
let scoresSetupOpen = false;    // keep the "Scores setup" panel open across re-renders
let wajaGridOpen = false;       // keep the WAJA prefecture grid open across re-renders
let ffConfOpen = true;          // FFMA tab collapsible sections — default expanded,
let ffAtnoOpen = true;          // collapse state persists across re-renders so the
let ffPendOpen = true;          // headers act as anchors on a long scroll
let ffRaresOpen = true;
let ffDiscOpen = true;

// WAJA — the 47 Japanese prefectures by ADIF code → [kanji (with 都/道/府/県
// suffix), romaji]. Codes are the ADIF Primary-Subdivision scheme (Tokyo=10),
// joined to authoritative kanji by NAME (not ISO number). Used to render the
// kanji prefecture grid under the WAJA award row.
const JA_PREFECTURES = [
  ["01","北海道","Hokkaido"],["02","青森県","Aomori"],["03","岩手県","Iwate"],
  ["04","秋田県","Akita"],["05","山形県","Yamagata"],["06","宮城県","Miyagi"],
  ["07","福島県","Fukushima"],["08","新潟県","Niigata"],["09","長野県","Nagano"],
  ["10","東京都","Tokyo"],["11","神奈川県","Kanagawa"],["12","千葉県","Chiba"],
  ["13","埼玉県","Saitama"],["14","茨城県","Ibaraki"],["15","栃木県","Tochigi"],
  ["16","群馬県","Gunma"],["17","山梨県","Yamanashi"],["18","静岡県","Shizuoka"],
  ["19","岐阜県","Gifu"],["20","愛知県","Aichi"],["21","三重県","Mie"],
  ["22","京都府","Kyoto"],["23","滋賀県","Shiga"],["24","奈良県","Nara"],
  ["25","大阪府","Osaka"],["26","和歌山県","Wakayama"],["27","兵庫県","Hyogo"],
  ["28","富山県","Toyama"],["29","福井県","Fukui"],["30","石川県","Ishikawa"],
  ["31","岡山県","Okayama"],["32","島根県","Shimane"],["33","山口県","Yamaguchi"],
  ["34","鳥取県","Tottori"],["35","広島県","Hiroshima"],["36","香川県","Kagawa"],
  ["37","徳島県","Tokushima"],["38","愛媛県","Ehime"],["39","高知県","Kochi"],
  ["40","福岡県","Fukuoka"],["41","佐賀県","Saga"],["42","長崎県","Nagasaki"],
  ["43","熊本県","Kumamoto"],["44","大分県","Oita"],["45","宮崎県","Miyazaki"],
  ["46","鹿児島県","Kagoshima"],["47","沖縄県","Okinawa"],
];
// code -> {romaji, kanji} for WAJA pill tooltips (English name on hover).
const JA_PREF_BY_CODE = Object.fromEntries(
  JA_PREFECTURES.map(([code, kanji, romaji]) => [code, {romaji, kanji}]));

function isScopeEnabled(band, scope) {
  return !!(awardScopes[band] && awardScopes[band][scope] === true);
}

function setScopeEnabled(band, scope, enabled) {
  if (!awardScopes[band]) awardScopes[band] = {};
  awardScopes[band][scope] = !!enabled;             // explicit true OR false
  saveAwardScopes(awardScopes);
}

function resetAwardScopesToDefaults() {
  awardScopes = {};
  for (const b of BAND_ORDER) {
    awardScopes[b] = {};
    const defaults = defaultScopesForBand(b);
    for (const sc of availableScopesForBand(b)) {
      awardScopes[b][sc] = !!defaults[sc];
    }
  }
  saveAwardScopes(awardScopes);
}

// Status of a specific (spot, scope) pair, or null if the scope doesn't apply.
// A spot only contributes to a scope it can actually advance — a 17m FT8 spot
// can advance DXCC-Mixed and DXCC-Digital but NOT DXCC-CW (working FT8 doesn't
// earn DXCC-CW credit), so DXCC-CW returns null on it.
function scopeStatus(s, scope) {
  switch (scope) {
    case "DXCC-Mixed":
      return DXCC_BANDS.has(s.band) && s.country ? (s.dxcc_band_status || "new") : null;
    // Mode DXCCs are ENTITY-level (any band) and GLOBAL — they advance only on
    // a spot of their own mode, only while the award is still active (<100
    // confirmed), and use the entity-level status (have I had this entity on
    // this mode on ANY band), NOT the per-band-mode personal-goal status.
    case "DXCC-CW":
      return DXCC_BANDS.has(s.band) && s.country && s.modeclass === "CW" && modeAwardActive("CW")
        ? (s.dxcc_modeclass_status || "new") : null;
    case "DXCC-Phone":
      return DXCC_BANDS.has(s.band) && s.country && s.modeclass === "Phone" && modeAwardActive("Phone")
        ? (s.dxcc_modeclass_status || "new") : null;
    case "DXCC-Digital":
      return DXCC_BANDS.has(s.band) && s.country && s.modeclass === "Digital" && modeAwardActive("Digital")
        ? (s.dxcc_modeclass_status || "new") : null;
    case "VUCC":
      return GRID_BANDS.has(s.band) && s.grid ? (s.grid_band_status || "new") : null;
    case "FFMA":
      // FFMA is 6m only and counts only CONUS-48 grids. A 6m spot from a
      // ZL3 or EU grid is irrelevant to FFMA progress, so the scope returns
      // null for those — no FFMA pill on those rows.
      return s.band === "6m" && s.grid && isFfmaGrid(s.grid)
        ? (s.grid_band_status || "new") : null;
    default:
      return null;
  }
}

// Award pills for a spot. Returns only the scopes that (a) the user has
// enabled for this band AND (b) this spot can actually advance.
// Club Log Most Wanted rarity badge. Shows for entities in the top
// RARITY_MAX_RANK; tiered color so the true grails stand out. Rank rides on
// s.dxcc_rank (joined by DXCC number on the backend).
const RARITY_MAX_RANK = 150;
function rarityBadge(s) {
  const r = s.dxcc_rank;
  if (!r || r > RARITY_MAX_RANK) return "";
  const tier = r <= 10 ? "mw-hot" : (r <= 50 ? "mw-warm" : "mw-cool");
  return ` <span class="mw ${tier}" title="Club Log Most Wanted #${r}">#${r}</span>`;
}

// LoTW-user badge. s.lotw_days = days since this call's last LoTW upload (null if
// they don't use LoTW). Fresh uploader (<= LOTW_FRESH_DAYS) => good bet, the QSO
// will confirm; stale user => dimmed. Non-user => no badge. Threshold is injected
// from config so a recency slider can drive it later.
const LOTW_FRESH_DAYS = parseInt("__LOTW_FRESH_DAYS__", 10) || 365;
// CQ DX Marathon badge — shows only when the Marathon toggle is on AND this spot
// is a new entity and/or new zone for the current year. s.marathon is computed
// server-side against the official 346/40 list (WAE-aware).  'DXCC' | 'CQz' | 'DX+CQz'
function marathonBadge(s) {
  if (!marathonCB.checked || !s.marathon) return "";
  const label = s.marathon === "DX+CQz" ? "MARA DX+Z" : (s.marathon === "CQz" ? "MARA Z" : "MARA");
  const title = s.marathon === "DX+CQz" ? "DX Marathon: new entity AND new zone this year"
              : (s.marathon === "CQz" ? "DX Marathon: new CQ zone this year"
              : "DX Marathon: new entity this year");
  return ` <span class="mara" title="${title}">${label}</span>`;
}

// WAE (Worked All Europe) pill — HIGH-SIGNAL: shows only when a spotted station
// is a WAE country you still NEED (not confirmed). Silent on confirmed WAE
// countries (most EU spots), so when it lights up it actually means something.
// s.wae_status is 'new'|'worked'|'confirmed'|null (server-side, dxcc=False).
function waeBadge(s) {
  if (!waeCB.checked || !s.wae_status || s.wae_status === "confirmed") return "";
  const needNew = s.wae_status === "new";
  const label = needNew ? "WAE" : "WAE?";
  const title = needNew
    ? `WAE country you still NEED: ${s.wae_name || ""} (not worked)`
    : `WAE country worked but NOT confirmed: ${s.wae_name || ""} — chase the QSL`;
  return ` <span class="wae-pill ${needNew ? "wae-new" : "wae-worked"}" title="${title}">${label}</span>`;
}

// FFMA grid-rarity badge (Tier 0, global) — % of FFMA leaders who still need this
// grid, from N7PHY's Leader Board. Only badges uncommon+rare (the 369 common grids
// stay quiet). 6m only (set server-side). The grail tier when it's also a needed grid.
// "Eye" — this station reported decoding YOU to PSKReporter (heard_me set server-side
// from the who-heard-me poll). Means the path is open both ways: worth calling.
function heardEye(s) {
  const h = s.heard_me;
  if (!h) return "";
  const ago = (h.age != null) ? (h.age < 90 ? h.age + "s" : Math.round(h.age / 60) + "m") : "";
  const title = `${escapeHTML(s.dx_call)} decoded YOU and reported it to PSKReporter`
              + (ago ? ` ${ago} ago` : "") + (h.grid ? ` (from ${escapeHTML(h.grid)})` : "")
              + " — path is open both ways, worth calling.";
  return ` <span class="heard-eye" title="${title}">\u{1F441}</span>`;
}

// FFMA re-work flag — this 6m spot is a worked-but-UNCONFIRMED FFMA grid you still
// need a fresh QSO for. Skull = dead: the op already uploaded to LoTW without you in
// the batch (provably not in their log — re-work the only path). Ghost = op isn't on
// LoTW / has gone silent (re-work a LoTW op in-grid, or chase a card). HOT/WARM aren't
// flagged — they self-confirm, no point nagging. s.ffma_tier set server-side.
function ffmaReworkBadge(s) {
  const t = s.ffma_tier;
  if (t === "dead") return ` <span class="rework rw-dead" title="DEAD confirmation — you worked this FFMA grid, but the op already uploaded to LoTW without you in the batch. It will never self-confirm. Work them again and pray they hit Log QSO.">\u{1F480}</span>`;
  if (t === "ghost") return ` <span class="rework rw-ghost" title="GHOST — you worked THIS op in this FFMA grid, but they aren't on LoTW (or have gone silent). Re-work a LoTW op in this grid, or chase a card.">\u{1F47B}</span>`;
  if (t === "need") return ` <span class="rework rw-need" title="NEEDED grid — you've worked this FFMA grid but it's still unconfirmed, and you have NOT worked THIS station here. A fresh QSO can finally land it — work them, especially if the LoTW badge shows they upload.">\u{1F3AF}</span>`;
  return "";
}

// "Who near me ALSO copied this?" — count of local peers (within PEER_RADIUS_MI)
// who decoded this DX call, hover for their calls + signal reports. The control
// group for "is it me or the band?": neighbors hear it and you don't => your
// station; only one does => his path.
function peerCopiesBadge(s) {
  const pc = s.peer_copies;
  if (!pc || !pc.length) return "";
  const fmt = pc.map(p => {
    const snr = (p.snr === null || p.snr === undefined) ? "" : " " + (p.snr > 0 ? "+" : "") + p.snr;
    const band = (p.band && p.band !== s.band) ? " " + p.band : "";
    return p.peer + snr + band;
  }).join(", ");
  const title = `Also copied within ${PEER_RADIUS_MI} mi by ${pc.length}: ${fmt}`;
  return ` <span class="peer-copies" title="${escapeHTML(title)}">\u{1F442}${pc.length}</span>`;
}

function ffmaRarityBadge(s) {
  const r = s.ffma_rarity;
  if (!r) return "";
  // TOP-WANTED "scream": server flags top-N most-wanted grids we still NEED. Just the
  // trophy + the raw % — no rank, no tier (FFMA rarity is source-dependent, so any
  // exact position would overclaim). The pulsing red + 🏆 carry the "drop everything".
  if (s.ffma_scream) {
    const p = (r.pct_needed != null) ? Math.round(r.pct_needed) + "%" : "";
    return ` <span class="ffr ffr-scream" title="Top-wanted FFMA grid — ${r.pct_needed}% of leaders still need it (${r.leaders_needing}). Drop everything.">&#x1F3C6; ${p}</span>`;
  }
  // Tier 1 overlay: when "rare for my QTH" is on, color by the reachability-adjusted
  // personal tier and append the Es-hop band; otherwise the global Tier-0 view.
  const personal = ffmaQthCB.checked && r.personal_tier;
  const tier = personal ? r.personal_tier : r.tier;
  if (tier === "common") return "";
  const pct = (r.pct_needed != null) ? Math.round(r.pct_needed) + "%" : "";
  const cls = tier === "rare" ? "ffr ffr-rare" : "ffr ffr-unc";
  let label = pct;
  let title = `FFMA: ${r.pct_needed}% of leaders still need this grid (${r.leaders_needing})`;
  if (personal && r.distance_mi != null) {
    const code = {"single-hop Es":"1H","single-hop edge":"1H","double-hop Es":"2H","multi-hop":"3H+","scatter (too close)":"SC"}[r.es_band] || "";
    label = pct + (code ? " " + code : "");
    title += ` · ${r.distance_mi} mi from you — ${r.es_band}`;
  } else if (tier === "rare") {
    title += " — top-tier rare";
  }
  return ` <span class="${cls}" title="${title}">${label}</span>`;
}

function lotwBadge(s) {
  const d = s.lotw_days;
  if (d == null) return "";   // not a LoTW user
  const fresh = d <= LOTW_FRESH_DAYS;
  const cls = fresh ? "lotw lotw-fresh" : "lotw lotw-stale";
  const ago = d < 30 ? `${d}d` : (d < 365 ? `${Math.round(d / 30)}mo` : `${(d / 365).toFixed(1)}y`);
  const title = fresh
    ? `LoTW user — uploaded ${ago} ago (good bet to confirm)`
    : `LoTW user but stale — last upload ${ago} ago`;
  return ` <span class="${cls}" title="${title}">LoTW</span>`;
}

// "CQ" tag for digital spots whose latest decode is a CQ — i.e. the station is
// actively calling, not mid-QSO. Derived from the decode message in s.comment,
// which refreshes on every WSJT-X decode, so it clears when they stop CQing.
function cqTag(s) {
  if (s.modeclass !== "Digital") return "";
  const c = (s.comment || "").trim();
  return /^CQ\b/i.test(c)
    ? ` <span class="cqtag" title="Calling CQ — ${escapeHTML(c)}">CQ</span>` : "";
}

function scopeTags(s) {
  const out = [];
  for (const scope of availableScopesForBand(s.band)) {
    if (!isScopeEnabled(s.band, scope)) continue;
    const status = scopeStatus(s, scope);
    if (status === null) continue;
    out.push({ label: scope, status });
  }
  // Global mode DXCC (entity-level, any band) — gated on the award being active,
  // not on a per-band toggle. A spot can only advance its own mode's award.
  const ms = MODE_SCOPE_OF[s.modeclass];
  if (ms) {
    const status = scopeStatus(s, ms);
    if (status !== null) out.push({ label: ms, status, mode: true });
  }
  // WAJA (JARL) — global, any band, opt-in (off by default). The prefecture is
  // resolved best-effort from QRZ addr2 on the backend; waja_status is null when
  // it couldn't be placed, so the pill is silent rather than guessing.
  if (awardOn("waja") && s.waja_status) {
    const p = JA_PREF_BY_CODE[s.waja_pref];
    const title = p ? `WAJA — ${p.romaji} ${p.kanji} (${s.waja_status})` : "WAJA";
    out.push({ label: "WAJA", status: s.waja_status, title });
  }
  return out;
}

// True if any enabled scope for this spot is unconfirmed (still needed for
// the award). Both 'new' (never worked) and 'worked' (worked but not yet
// confirmed via LoTW/QRZ/QSL) count as needed — DXCC/FFMA/VUCC require
// confirmation, not just contact, so a worked-not-confirmed entity isn't
// earned yet. Drives the Show-wanted filter and the per-band wanted/total
// counter.
function anyScopeNeeded(s) {
  return scopeTags(s).some(t => t.status === "new" || t.status === "worked");
}

// Status enum order — used for picking the "weakest" (most-needed) status.
const STATUS_ORDER = { new: 0, worked: 1, confirmed: 2 };

// Cell color status — weakest enabled scope status in the relevant family.
// Drives the orange treatment of the Country and Grid cells. Returns null
// if no scope from that family is enabled (cell stays plain).
function effectiveDxccStatus(s) {
  // The Country cell = the BAND SLOT only (DXCC-Mixed / Challenge). "Band slot
  // is band slot": the cell reflects whether you need the entity on THIS band,
  // any mode. The mode DXCCs are entity-level and show as pills — they must NOT
  // color the band cell (an entity you still need on Phone shouldn't paint the
  // 20m cell orange when the 20m slot is already confirmed).
  for (const t of scopeTags(s)) {
    if (t.label === "DXCC-Mixed") return t.status;
  }
  return null;
}
function effectiveGridStatus(s) {
  let weakest = null;
  for (const t of scopeTags(s)) {
    if (t.label !== "VUCC" && t.label !== "FFMA") continue;
    if (weakest === null || STATUS_ORDER[t.status] < STATUS_ORDER[weakest]) {
      weakest = t.status;
    }
  }
  return weakest;
}

// ---- Settings gear: per-band and per-mode visibility ----
function loadDisabledSet(key) {
  try {
    const raw = localStorage.getItem(key);
    return new Set(raw ? JSON.parse(raw) : []);
  } catch (e) { return new Set(); }
}
function saveDisabledSet(key, set) {
  localStorage.setItem(key, JSON.stringify([...set]));
}
let disabledBands = loadDisabledSet("grayline_disabled_bands");
let disabledModes = loadDisabledSet("grayline_disabled_modes");

// Per-band mode disable: { band: [mode, mode, ...] }
function loadBandModeMap() {
  try {
    const raw = localStorage.getItem("grayline_band_modes_disabled");
    return raw ? JSON.parse(raw) : {};
  } catch (e) { return {}; }
}
function saveBandModeMap(map) {
  localStorage.setItem("grayline_band_modes_disabled", JSON.stringify(map));
}
let bandModesDisabled = loadBandModeMap();
function isBandModeDisabled(band, mode) {
  return (bandModesDisabled[band] || []).includes(mode);
}
function toggleBandMode(band, mode, enabled) {
  if (!bandModesDisabled[band]) bandModesDisabled[band] = [];
  const arr = bandModesDisabled[band];
  if (enabled) {
    bandModesDisabled[band] = arr.filter(m => m !== mode);
  } else if (!arr.includes(mode)) {
    arr.push(mode);
  }
  saveBandModeMap(bandModesDisabled);
}

// Active tab — which band is currently displayed.
// State lives in THIS tab's URL (?band=), not just localStorage, so each
// window/tab can hold a DIFFERENT band — open /?band=6m and /?band=20m side by
// side and they stay independent (localStorage is one shared bucket per browser,
// which is why every tab used to converge). localStorage is kept as the
// last-used default a fresh window inherits until you pick a band.
// NOTE: only the BAND is per-window here; the toggle prefs (wanted/marathon/WAE/
// radius/mode overrides) are still per-browser localStorage. Full per-window
// independence = push all of them into the URL — see the design note in memory
// (project: grayline live-view per-window state).
function getActiveBand() {
  const u = new URLSearchParams(location.search).get("band");
  if (u !== null) return u;                 // this tab's own choice ("*" = All) wins
  return localStorage.getItem("grayline_active_band") || "";
}
function setActiveBand(b) {
  // Pin THIS tab to the band via its own URL (independent across tabs; the view
  // becomes bookmarkable/shareable too). Once a tab has ?band= it no longer
  // follows the shared localStorage default, so tabs stop clobbering each other.
  const url = new URL(location.href);
  url.searchParams.set("band", b || "*");
  history.replaceState(null, "", url);
  localStorage.setItem("grayline_active_band", b);   // default for the NEXT new window
}

function renderSettingsPanel(spots) {
  // Bands: use canonical BAND_ORDER (consistent UI even if no spots yet on a band)
  const bandsBox = document.getElementById("settings_bands");
  bandsBox.innerHTML = BAND_ORDER.map(b =>
    `<label><input type="checkbox" data-band="${b}" ${disabledBands.has(b) ? "" : "checked"}>${b}</label>`
  ).join("");
  bandsBox.querySelectorAll("input[data-band]").forEach(el => {
    el.addEventListener("change", () => {
      const b = el.dataset.band;
      if (el.checked) disabledBands.delete(b); else disabledBands.add(b);
      saveDisabledSet("grayline_disabled_bands", disabledBands);
      refresh();
    });
  });

  // Modes: pre-seed COMMON_MODES so users can configure visibility before
  // any spot of that mode arrives, then merge in any modes from current
  // spots so rare modes (FELDHELL, OLIVIA, etc.) appear when traffic does.
  // Also include any modes already in disabledModes — so an unchecked rare
  // mode keeps its checkbox visible even after traffic dies down (otherwise
  // the user couldn't re-enable it).
  const modesSeen = new Set([...COMMON_MODES, ...spots.map(s => s.mode), ...disabledModes]);
  const sortedModes = [...modesSeen].sort();
  const modesBox = document.getElementById("settings_modes");
  modesBox.innerHTML = sortedModes.map(m =>
    `<label><input type="checkbox" data-mode="${m}" ${disabledModes.has(m) ? "" : "checked"}>${m}</label>`
  ).join("");
  modesBox.querySelectorAll("input[data-mode]").forEach(el => {
    el.addEventListener("change", () => {
      const m = el.dataset.mode;
      if (el.checked) disabledModes.delete(m); else disabledModes.add(m);
      saveDisabledSet("grayline_disabled_modes", disabledModes);
      refresh();
    });
  });

  // Award scopes: per-band grid, columns are scope keys, rows are bands.
  // Cells are checkboxes for scopes that apply to that band; cells are blank
  // (not just disabled) when the scope doesn't apply (e.g. DXCC-CW on 2m).
  renderScopeGrid();
  renderRadiusGrid();
}

function renderScopeGrid() {
  const grid = document.getElementById("settings_scopes");
  if (!grid) return;
  const allScopes = [...ALL_DXCC_SCOPES, ...ALL_GRID_SCOPES];
  // Column count is data-driven (1 band-label col + one per scope) so changing
  // the scope list can't desync the layout from a hardcoded CSS column count.
  grid.style.gridTemplateColumns = `4em repeat(${allScopes.length}, minmax(4.5em, auto))`;
  // Header row: blank corner + scope labels
  let html = `<div class="scope-hdr"></div>`;
  for (const sc of allScopes) {
    // Compress for display: drop the "DXCC-" prefix on DXCC scopes (column header
    // is implicitly DXCC, the four scopes there are Mixed/CW/Phone/Digital).
    const short = sc.startsWith("DXCC-") ? sc.slice(5) : sc;
    html += `<div class="scope-hdr">${short}</div>`;
  }
  // One row per band
  for (const b of BAND_ORDER) {
    const avail = new Set(availableScopesForBand(b));
    html += `<div class="band-label">${b}</div>`;
    for (const sc of allScopes) {
      if (!avail.has(sc)) {
        html += `<div class="cell disabled">·</div>`;
        continue;
      }
      const checked = isScopeEnabled(b, sc) ? "checked" : "";
      html += `<div class="cell"><input type="checkbox" data-band="${b}" data-scope="${sc}" ${checked}></div>`;
    }
  }
  grid.innerHTML = html;
  grid.querySelectorAll("input[data-band][data-scope]").forEach(el => {
    el.addEventListener("change", () => {
      setScopeEnabled(el.dataset.band, el.dataset.scope, el.checked);
      refresh();
    });
  });
}

function renderRadiusGrid() {
  const box = document.getElementById("settings_radius");
  // Build once: a 5s refresh re-runs renderSettingsPanel; rebuilding the
  // inputs each tick would wipe a value mid-typing. Overrides only change
  // via this grid / the reset button, so a one-time build stays correct.
  if (!box || box.children.length) return;
  box.innerHTML = BAND_ORDER.map(b => {
    const def = defaultRadiusForBand(b);
    const ov = bandRadiusOverride[b];
    const val = (typeof ov === "number" && ov > 0) ? ov : "";
    return `<label><input type="number" min="1" max="9999" step="10" `
      + `data-rband="${b}" value="${val}" placeholder="${def}" `
      + `style="width:4.5em">${b}</label>`;
  }).join("");
  box.querySelectorAll("input[data-rband]").forEach(el => {
    el.addEventListener("change", () => {
      const b = el.dataset.rband;
      const n = parseInt(el.value, 10);
      if (Number.isFinite(n) && n > 0) bandRadiusOverride[b] = n;
      else { delete bandRadiusOverride[b]; el.value = ""; }
      saveBandRadius();
      refresh();
    });
  });
}

document.getElementById("settings_reset_radii").addEventListener("click", () => {
  bandRadiusOverride = {};
  saveBandRadius();
  const box = document.getElementById("settings_radius");
  if (box) box.innerHTML = "";
  renderRadiusGrid();
  refresh();
});
document.getElementById("settings_all_bands").addEventListener("click", () => {
  disabledBands.clear();
  saveDisabledSet("grayline_disabled_bands", disabledBands);
  refresh();
});
document.getElementById("settings_no_bands").addEventListener("click", () => {
  BAND_ORDER.forEach(b => disabledBands.add(b));
  saveDisabledSet("grayline_disabled_bands", disabledBands);
  refresh();
});
document.getElementById("settings_all_modes").addEventListener("click", () => {
  disabledModes.clear();
  saveDisabledSet("grayline_disabled_modes", disabledModes);
  refresh();
});
document.getElementById("settings_no_modes").addEventListener("click", () => {
  // Find all modes currently visible in the panel and disable them
  document.querySelectorAll("#settings_modes input[data-mode]").forEach(el => {
    disabledModes.add(el.dataset.mode);
  });
  saveDisabledSet("grayline_disabled_modes", disabledModes);
  refresh();
});
document.getElementById("settings_reset_scopes").addEventListener("click", () => {
  resetAwardScopesToDefaults();
  refresh();
});

// ---- Live-view column sort: click a header to sort by it; click again to flip
// direction. Persists across the 5s poll. "Calling me" always pins to the top,
// and null / "-" values sort last regardless of direction. ----
let spotSort = { col: null, dir: 1 };
const SPOT_SORT_KEYS = {
  call:    s => s.dx_call || "",
  dxcc:    s => s.country || "",
  cont:    s => s.continent || "",
  grid:    s => s.grid || "",
  beam:    s => s.bearing,
  band:    s => bandIdx(s.band),
  mode:    s => s.mode || "",
  freq:    s => s.freq_khz,
  snr:     s => s.snr,
  spotter: s => s.spotter || "",
  dist:    s => s.distance_mi,
  age:     s => s.ts,
};
function spotIsMine(s) {
  // "Mine" = my own station's spot: a *-LOCAL source (my skimmer / WSJT-X
  // local decode) or my own callsign appearing as the spotter (own-station
  // infrastructure spots). Same test the row styling uses to mark "us".
  return (s.source || "").endsWith("-LOCAL")
      || (s.spotter || "").toUpperCase().startsWith(MY_CALLSIGN);
}
function spotCmp(x, y) {
  if (!!x.calling_me !== !!y.calling_me) return x.calling_me ? -1 : 1;
  if (!!x.dxp_needed !== !!y.dxp_needed) return x.dxp_needed ? -1 : 1;
  const k = SPOT_SORT_KEYS[spotSort.col];
  if (!k) {                                   // default: band then freq
    const bd = bandIdx(x.band) - bandIdx(y.band);
    return bd !== 0 ? bd : x.freq_khz - y.freq_khz;
  }
  let a = k(x), b = k(y);
  const an = a === null || a === undefined, bn = b === null || b === undefined;
  if (an && bn) return 0;
  if (an) return 1;                           // nulls always last
  if (bn) return -1;
  const c = (typeof a === "string") ? a.localeCompare(b) : a - b;
  if (c !== 0) return c * spotSort.dir;
  // Tie-break on a distance sort: my own spots come first. A same-subsquare
  // peer resolves to the same 0 mi as my own station (grid-center math can't
  // tell us apart), but "my spots" means MINE on top. Direction-independent,
  // like the calling_me / dxp priority rows above.
  if (spotSort.col === "dist") {
    const mx = spotIsMine(x), my = spotIsMine(y);
    if (mx !== my) return mx ? -1 : 1;
  }
  return 0;
}
function setSpotSort(col) {
  if (spotSort.col === col) spotSort.dir = -spotSort.dir;
  else { spotSort.col = col; spotSort.dir = 1; }
  spotsFreezeUntil = 0;                        // an explicit click applies now
  refresh();
}

async function setClearTx(){
  const el = document.getElementById("cleartx");
  el.innerHTML = "… setting";
  try {
    const r = await (await fetch("/api/pick_clear_tx", {cache:"no-store"})).json();
    el.innerHTML = r.ok ? ("✓ TX → " + r.hz + " Hz") : ("✗ " + (r.helper || r.error || "failed"));
  } catch(e){ el.innerHTML = "✗ " + e.message; }
}

// Persistent header Halt TX — pure-UDP stop (/api/wsjtx_halt), independent of any spot row.
async function haltTxMain(){
  const el = document.getElementById("halttx");
  const orig = el.innerHTML;
  el.innerHTML = "… halting";
  try {
    const r = await (await fetch("/api/wsjtx_halt", {cache:"no-store"})).json();
    el.innerHTML = r.ok ? "✓ halted" : ("✗ " + (r.error || "failed"));
  } catch(e){ el.innerHTML = "✗ " + e.message; }
  setTimeout(() => { el.innerHTML = orig; }, 1800);
}

async function refresh() {
  let data;
  try {
    const r = await fetch("/spots.json", { cache: "no-store" });
    data = await r.json();
  } catch (e) {
    document.getElementById("status").textContent = "fetch error: " + e.message;
    return;
  }
  let spots = data.spots, now = data.now;
  lastWsjtx = data.wsjtx || null;   // stash for the per-station Enable-TX button state
  txControls = !!data.station_tx_controls;   // whether to show the per-station TX buttons
  // Clearest-TX indicator: a readout for everyone; a one-tap set only if the helper's on.
  { const el = document.getElementById("cleartx");
    if (el) {
      if (!data.clear_tx_hz) { el.innerHTML = ""; el.onclick = null; }
      else if (data.txhelper_on) {
        el.className = "cleartx btn";
        el.innerHTML = "🎯 Clear TX " + data.clear_tx_hz + " Hz";
        el.title = "Click to set your WSJT-X TX offset here (" + (data.clear_tx_reason||"") + ")";
        el.onclick = setClearTx;
      } else {
        el.className = "cleartx";
        el.innerHTML = "🎯 Clearest TX: " + data.clear_tx_hz + " Hz";
        el.title = "Clearest slot to call on (" + (data.clear_tx_reason||"") + "). Install the helper to one-tap set it.";
        el.onclick = null;
      }
    } }
  // WSJT-X live TX-state readout: what you're sending right now (or armed / idle).
  { const el = document.getElementById("wsjtxstat"); const w = data.wsjtx;
    if (el) {
      if (!w) { el.className = "wsjtxstat"; el.innerHTML = ""; }
      else if (w.transmitting) {
        el.className = "wsjtxstat tx";
        el.innerHTML = "▲ TX " + (w.tx_df ? w.tx_df + "Hz " : "") + escapeHTML(w.tx_message || "(sending)");
      } else if (w.tx_enabled) {
        el.className = "wsjtxstat armed";
        el.innerHTML = "◦ armed" + (w.dx_call ? " → " + escapeHTML(w.dx_call) : "")
          + (w.tx_message ? " : " + escapeHTML(w.tx_message) : "");
      } else {
        el.className = "wsjtxstat idle";
        el.innerHTML = "TX idle" + (w.dx_call ? " (last: " + escapeHTML(w.dx_call) + ")" : "");
      }
    } }
  // Persistent Halt TX button: ALWAYS visible whenever WSJT-X is connected (a panic button
  // you can always find, independent of the spot list — the per-station Halt vanishes when a
  // spot ages out, this one never does). Bright-red while actually transmitting. Gated with
  // the other TX controls. Halting when idle is a harmless no-op.
  { const el = document.getElementById("halttx"); const w = data.wsjtx;
    if (el) {
      const show = txControls && !!w;
      el.style.display = show ? "" : "none";
      el.className = "halttx" + (w && w.transmitting ? " keying" : "");
    } }
  // Worked-state changed server-side (QSO logged, LoTW/QRZ pull, N1MM mutation)?
  // Pull fresh scores so the FFMA/award scorecard tracks the liveview instead of
  // waiting on the 5-min timer. Skip the first poll — no baseline rev yet.
  if (data.worked_rev !== undefined) {
    if (lastWorkedRev !== null && data.worked_rev !== lastWorkedRev) fetchScores();
    lastWorkedRev = data.worked_rev;
  }
  const filterOn = filterCB.checked;
  const showWanted = showWantedCB.checked;
  const showBeacons = beaconsCB.checked;
  let filteredOut = 0;

  // Re-render settings panel with current modes-seen
  renderSettingsPanel(spots);

  // Apply filters in order: band/mode visibility, show-wanted (any enabled scope is new), 300mi
  spots = spots.filter(s => {
    if (s.calling_me) return true;   // someone calling ME always shows — bypass all filters
    if (s.dxp_needed) return true;   // needed-band DXpedition — pinned past every filter
    if (disabledBands.has(s.band)) { filteredOut++; return false; }
    if (disabledModes.has(s.mode)) { filteredOut++; return false; }
    if (showWanted && !anyScopeNeeded(s) && !s.card_upgrade) { filteredOut++; return false; }
    if (!showBeacons && s.is_beacon) { filteredOut++; return false; }
    if (filterOn) {
      if (s.distance_mi !== null && s.distance_mi !== undefined && s.distance_mi > radiusForBand(s.band)) {
        filteredOut++;
        return false;
      }
    }
    return true;
  });
  const byBand = {};
  for (const s of spots) {
    (byBand[s.band] = byBand[s.band] || {});
    (byBand[s.band][s.mode] = byBand[s.band][s.mode] || []).push(s);
  }
  const bands = Object.keys(byBand).sort((a,b) => bandIdx(a) - bandIdx(b));

  // ---- Tab strip: "All" pseudo-tab plus one button per active band ----
  // The "All" tab (sentinel "*") shows every band's spots in one combined
  // flat table — useful for low-activity periods where you want an overview
  // without clicking through each tab. Each band tab still drills down to a
  // single band when activity is concentrated.
  let activeBand = getActiveBand() || "*";
  // Keep the selected band STICKY even when it currently has no spots — show its
  // tab + a band-specific empty state rather than silently reverting to All.
  const tabBands = bands.slice();
  if (activeBand !== "*" && !tabBands.includes(activeBand)) {
    tabBands.push(activeBand);
    tabBands.sort((a, b) => bandIdx(a) - bandIdx(b));
  }
  const tabStrip = document.getElementById("tab_strip");
  if (tabBands.length === 0) {
    tabStrip.innerHTML = '<span class="empty">No spots match current filters.</span>';
  } else {
    // All tab — counter aggregates wanted/total across every visible band
    let allTotal = 0, allWanted = 0;
    for (const b of bands) {
      for (const list of Object.values(byBand[b])) {
        for (const s of list) {
          allTotal++;
          if (anyScopeNeeded(s)) allWanted++;
        }
      }
    }
    const allCounter = allWanted > 0
      ? `<span class="count"><span class="wanted">${allWanted}</span><span class="sep">/</span>${allTotal}</span>`
      : `<span class="count">${allTotal}</span>`;
    const allCls = (activeBand === "*") ? "active" : "";
    let tabHTML = `<button class="${allCls}" data-band="*">All${allCounter}</button>`;
    tabHTML += tabBands.map(b => {
      let total = 0, wanted = 0;
      for (const list of Object.values(byBand[b] || {})) {   // active band may be empty (0 spots)
        for (const s of list) {
          total++;
          if (anyScopeNeeded(s)) wanted++;
        }
      }
      const cls = (b === activeBand) ? "active" : "";
      const counter = wanted > 0
        ? `<span class="count"><span class="wanted">${wanted}</span><span class="sep">/</span>${total}</span>`
        : `<span class="count">${total}</span>`;
      return `<button class="${cls}" data-band="${b}">${escapeHTML(b)}${counter}</button>`;
    }).join("");
    tabStrip.innerHTML = tabHTML;
    tabStrip.querySelectorAll("button[data-band]").forEach(btn => {
      btn.addEventListener("click", () => {
        setActiveBand(btn.dataset.band);
        refresh();
      });
    });
  }

  // ---- Mode toggles row ----
  // In single-band view: per-band-mode disable (existing bandModeMap)
  // In All view: global disable (the disabledModes set, which the gear
  //              panel already drives) — this gives one place to silence
  //              a mode across all bands at once.
  const modeTogglesBox = document.getElementById("band_mode_toggles");
  if (activeBand === "*") {
    // Aggregate modes seen across every visible band, count totals
    const modeCounts = {};
    for (const b of bands) {
      for (const m of Object.keys(byBand[b])) {
        modeCounts[m] = (modeCounts[m] || 0) + byBand[b][m].length;
      }
    }
    // Always include DISABLED modes too — they have no visible spots precisely
    // *because* they're hidden, so building the list only from visible modes made
    // a hidden mode's checkbox vanish (and hiding them all emptied the box, with
    // no way back — the "No modes in current view" dead-end). A disabled mode
    // shows as an unchecked box with (0) so it can always be re-enabled.
    const modesAll = [...new Set([...Object.keys(modeCounts), ...disabledModes])].sort();
    if (modesAll.length === 0) {
      modeTogglesBox.innerHTML = '<span class="empty">No modes in current view.</span>';
    } else {
      modeTogglesBox.innerHTML = `<strong style="color:#ff0;margin-right:0.8em">All modes:</strong>` +
        modesAll.map(m => {
          const enabled = !disabledModes.has(m);
          return `<label><input type="checkbox" data-allmode="${m}" ${enabled ? "checked" : ""}>${escapeHTML(m)} (${modeCounts[m] || 0})</label>`;
        }).join("");
      modeTogglesBox.querySelectorAll("input[data-allmode]").forEach(el => {
        el.addEventListener("change", () => {
          const m = el.dataset.allmode;
          if (el.checked) disabledModes.delete(m); else disabledModes.add(m);
          saveDisabledSet("grayline_disabled_modes", disabledModes);
          refresh();
        });
      });
    }
  } else if (!byBand[activeBand]) {
    modeTogglesBox.innerHTML = `<span class="empty">No current spots on ${escapeHTML(activeBand)}.</span>`;
  } else {
    // Include this band's DISABLED modes too, so a hidden band-mode keeps its
    // checkbox and can be re-enabled (same dead-end fix as the All view).
    const disForBand = bandModesDisabled[activeBand] || [];
    const modesInBand = [...new Set([...Object.keys(byBand[activeBand]), ...disForBand])].sort();
    modeTogglesBox.innerHTML = `<strong style="color:#ff0;margin-right:0.8em">${escapeHTML(activeBand)} modes:</strong>` +
      modesInBand.map(m => {
        const rows = byBand[activeBand][m] || [];
        const enabled = !isBandModeDisabled(activeBand, m);
        return `<label><input type="checkbox" data-band="${activeBand}" data-mode="${m}" ${enabled ? "checked" : ""}>${escapeHTML(m)} (${rows.length})</label>`;
      }).join("");
    modeTogglesBox.querySelectorAll("input[data-band][data-mode]").forEach(el => {
      el.addEventListener("change", () => {
        toggleBandMode(el.dataset.band, el.dataset.mode, el.checked);
        refresh();
      });
    });
  }

  // ---- Render: one flat table, sorted by band then freq.
  // Single-band view shows just that band, with Mode column.
  // All view shows every band with both Band and Mode columns. ----
  let html = "";
  let allRows = [];
  if (activeBand === "*") {
    for (const b of bands) {
      for (const m of Object.keys(byBand[b])) {
        // In All view we don't apply per-band-mode disable — that was the
        // single-band drill-down semantic. Use the global disabledModes set
        // (already filtered upstream in the spot.filter pipeline). Spots
        // that survived the filter all show here.
        allRows.push(...byBand[b][m]);
      }
    }
  } else if (byBand[activeBand]) {
    for (const m of Object.keys(byBand[activeBand])) {
      if (isBandModeDisabled(activeBand, m)) continue;
      allRows.push(...byBand[activeBand][m]);
    }
  }
  // Sort: expanded/watched stations pin to the very top and hold a stable
  // by-call order among themselves, so their open threads don't shuffle around
  // each refresh cycle (monitoring-first: nail the ones you're watching in place).
  // Below the pins, spotCmp applies as before ("calling me" pins next, then the
  // active column sort — default band then freq; click a header to change it).
  allRows.sort((a, b) => {
    const pa = expandedCalls.has(a.dx_call), pb = expandedCalls.has(b.dx_call);
    if (pa !== pb) return pa ? -1 : 1;                                     // watched rows to the top
    if (pa && pb) return (a.dx_call || "").localeCompare(b.dx_call || ""); // stable order among watched
    return spotCmp(a, b);
  });

  if (allRows.length === 0) {
    html = (activeBand === "*")
      ? '<div class="empty">No spots in current view.</div>'
      : `<div class="empty">No current spots on ${escapeHTML(activeBand)} &mdash; holding this band; they'll show here the moment they arrive.</div>`;
  } else {
    const showBandCol = (activeBand === "*");
    const _arrow = c => spotSort.col === c ? (spotSort.dir > 0 ? " ▲" : " ▼") : "";
    const _th = (label, col) => col
      ? `<th class="sortable" onclick="setSpotSort('${col}')">${label}${_arrow(col)}</th>`
      : `<th>${label}</th>`;
    let table = '<table class="spots-tbl" style="width:max-content;max-width:100%"><tr>';
    table += '<th></th>';   // expand caret column
    table += _th('Callsign','call') + _th('DXCC','dxcc') + _th('Cont','cont') + _th('Grid','grid') + _th('Beam','beam');
    if (showBandCol) table += _th('Band','band');
    table += _th('Mode','mode') + _th('Award',null) + _th('Freq','freq') + _th('dB','snr') + _th('Spotter','spotter') + _th('Spotter mi','dist') + _th('Age','age') + '</tr>';
    for (const s of allRows) {
      const age = Math.floor(now - s.ts);
      let snrCell = "";
      let snrClass = "snr";
      if (s.snr !== null && s.snr !== undefined) {
        snrCell = (s.snr > 0 ? "+" : "") + s.snr;
        snrClass += s.snr < 0 ? " neg" : " pos";
      }
      let distCell = "";
      let distClass = "dist";
      if (s.distance_mi === null || s.distance_mi === undefined) {
        distCell = "—";
      } else {
        distCell = s.distance_mi.toLocaleString() + " mi";
        if (s.distance_mi > radiusForBand(s.band)) distClass += " far";
      }
      const callStatus = s.call_status || "new";
      // DXCC and Grid cell highlights driven by the *enabled* award scopes
      // for this band — weakest (most-needed) status wins. Cell stays plain
      // when no scope from that family is enabled.
      const dxccEff = effectiveDxccStatus(s);
      const dxccCellClass = "country" + (dxccEff ? " " + dxccEff : "");
      const gridEff = effectiveGridStatus(s);
      const gridCellClass = "grid" + (gridEff ? " g" + gridEff : "");
      // Local source = us. Recognizes our skimmer/WSJT-X local sources, and the
      // operator's own callsign appearing as a cluster spotter (own-station
      // infrastructure spots) so they still highlight as "us".
      const isUs = spotIsMine(s);
      const rowClass = (s.calling_me ? "calling-me " : "") + (s.dxp_needed ? "dxp-row " + (s.dxp_sticky ? "dxp-sticky " : "") : "") + (isUs ? "us-spotted" : "");
      const spotterClass = isUs ? "spotter us" : "spotter";
      const callTag = (s.calling_me ? ` <span class="callsyou" title="This station is calling YOU right now">CALLS YOU</span>` : "")
        + (s.dxp_needed ? ` <span class="dxp-badge${s.dxp_six ? " six" : ""}" title="Announced DXpedition on a band you NEED${s.dxp_entity ? " — " + escapeHTML(s.dxp_entity) : ""}${s.dxp_sticky ? " (last heard)" : ""} — pinned past every filter">🌍 DXPED</span>` : "")
        + (s.card_upgrade ? ` <span class="card-badge" title="You hold this slot by paper card only — this op uses LoTW, so working them upgrades it to LoTW credit (no card-check needed)">📇 upgrade</span>` : "");
      const awardCell = scopeTags(s).map(t =>
        `<span class="pill ${t.status}"${t.title ? ` title="${escapeHTML(t.title)}"` : ""}>${escapeHTML(t.label)}</span>`
      ).join("") + marathonBadge(s) + waeBadge(s);   // Marathon + WAE live with the other award pills
      const bandCell = showBandCol ? `<td class="band">${escapeHTML(s.band)}</td>` : "";
      // Beam heading: great-circle bearing HOME->DX grid. On VHF+ (rotatable-beam
      // bands) it's a one-click aim button; on HF it's plain text (no rotor).
      let beamCell = "";
      if (s.bearing !== null && s.bearing !== undefined) {
        const bz = Math.round(s.bearing);
        beamCell = GRID_BANDS.has(s.band)
          ? `<button class="aim" data-az="${bz}" title="Rotate beam to ${bz}° (${escapeHTML(s.grid)})">${bz}°</button>`
          : `<span class="bearing">${bz}°</span>`;
      }
      const _open = expandedCalls.has(s.dx_call);
      table += `<tr class="${rowClass} clickable" data-call="${escapeHTML(s.dx_call)}" data-freq="${s.freq_khz}" data-mode="${escapeHTML(s.mode)}" data-source="${escapeHTML(s.source||'')}" title="Click to tune WSJT-X / Flex to this signal">
        <td class="exp"><button class="rowexpand${_open ? ' open' : ''}" data-call="${escapeHTML(s.dx_call)}" title="Show this station's QSO thread">${_open ? '▾' : '▸'}</button></td>
        <td class="dx ${callStatus}">${escapeHTML(s.dx_call)}${callTag}${heardEye(s)}${ffmaReworkBadge(s)}</td>
        <td class="${dxccCellClass}">${escapeHTML(s.country || "")}${rarityBadge(s)}${lotwBadge(s)}${cqTag(s)}</td>
        <td class="cont">${escapeHTML(s.continent || "")}</td>
        <td class="${gridCellClass}">${escapeHTML(s.grid)}${ffmaRarityBadge(s)}</td>
        <td class="beam">${beamCell}</td>
        ${bandCell}
        <td class="mode">${escapeHTML(s.mode)}</td>
        <td class="awards">${awardCell}</td>
        <td class="freq">${s.freq_khz.toFixed(1)}</td>
        <td class="${snrClass}">${snrCell}</td>
        <td class="${spotterClass}">${escapeHTML(s.spotter)}${peerCopiesBadge(s)}</td>
        <td class="${distClass}">${distCell}</td>
        <td class="age">${fmtAge(age)}</td>
      </tr>`;
      if (_open) table += `<tr class="detail-row" data-detail="${escapeHTML(s.dx_call)}"><td colspan="${13 + (showBandCol ? 1 : 0)}">${renderStationDetail(s.dx_call)}</td></tr>`;
    }
    table += '</table>';
    html = table;
  }
  // Status counts: total / wanted (any enabled scope is new) / new+confirmed calls / spots we heard
  let wantedCount = 0, newCallCount = 0, confirmedCount = 0, usCount = 0;
  for (const s of spots) {
    if (anyScopeNeeded(s)) wantedCount++;
    if (s.call_status === "new") newCallCount++;
    if (s.call_status === "confirmed") confirmedCount++;
    if ((s.spotter || "").toUpperCase().startsWith(MY_CALLSIGN)) usCount++;
  }
  const anyFilter = filterOn || showWanted || disabledBands.size > 0 || disabledModes.size > 0;
  const filterTag = anyFilter ? ` (${filteredOut} hidden)` : "";
  document.getElementById("status").innerHTML =
    `<span class="count">${spots.length}</span> spots · ` +
    `<span class="wanted">${wantedCount}</span> wanted · ` +
    `<span style="color:#5f5">${usCount} we heard</span> · ` +
    `${newCallCount} new calls · ${confirmedCount} confirmed · ` +
    `${bands.length} bands · ${new Date().toLocaleTimeString()}${filterTag}`;
  // Don't redraw the table out from under a click. We hold the table via a
  // sliding freeze window re-armed by any pointer activity over it (see below),
  // rather than :hover — :hover has a quirk where new rows swapped in under a
  // stationary cursor don't re-acquire hover until the mouse moves, so the
  // freeze silently released after the first click and clicks 2+ chased a
  // reshuffling table again. The negated form draws normally when the window is
  // 0/undefined (first paint, before the listener arms). Status line above keeps
  // ticking so it's clearly still live while the table holds.
  const bc = document.getElementById("band_content");
  if (bc && !(Date.now() < spotsFreezeUntil)) bc.innerHTML = html;
}
refresh();
setInterval(refresh, 5000);
// Freeze the live table briefly whenever the pointer is working over it, so the
// rows can't reshuffle out from under a click. A sliding window re-armed by any
// pointer activity is robust where :hover wasn't: it survives the stationary-
// cursor-after-swap quirk, rapid spray-clicking, and momentary dips off a row.
// Auto-resumes ~3s after you stop touching the table, catching up next tick.
var spotsFreezeUntil = 0;
(function () {
  const bc = document.getElementById("band_content");
  if (!bc) return;
  const hold = () => { spotsFreezeUntil = Date.now() + 3000; };
  bc.addEventListener("mousemove", hold);
  bc.addEventListener("mousedown", hold);
  bc.addEventListener("mouseover", hold);
  bc.addEventListener("mouseleave", () => setTimeout(refresh, 3100));
})();

// ============== Station explode-down (per-row QSO thread) ==============
// Click the caret to expand a station's recent decode thread + inferred QSO
// state. Open calls live in a Set that the table build re-injects every redraw,
// so a thread stays LIVE as the QSO progresses. The click also patches the DOM
// directly, so it responds instantly even while the table is frozen under the
// pointer.
var expandedCalls = new Set();
var stationDetail = {};   // call -> last fetched detail payload
var lastWsjtx = null;     // latest WSJT-X Status (tx_enabled/transmitting/dx_call) — drives per-station Enable-TX button state
var txControls = false;   // show the per-station Enable/Halt TX panel? (UIAutomation helper configured + not disabled in config)

function renderStationDetail(call) {
  const d = stationDetail[call];
  if (!d) return '<div class="stn-detail stn-empty">Loading ' + escapeHTML(call) + '…</div>';
  // Layout is INLINE-styled on purpose: the explode-down's hard-won rule is that
  // classes get clobbered here (e.g. an orphaned .stn-thread{display:inline-block}
  // collided with a reused name), so no stylesheet can fight inline styles.
  let h = '<div class="stn-detail" style="display:flex;align-items:flex-start;gap:1.2em">'
        + '<div style="flex:0 1 auto;min-width:0">';
  if (!d.thread || !d.thread.length) {
    h += '<div class="stn-empty">No recent decodes for ' + escapeHTML(call) + ' — band may be quiet.</div>';
  } else {
    // WSJT-X RX-window columns (TIME dB DT FREQ MESSAGE) as a CSS grid: aligns
    // consistently across devices (unlike monospace, whose char width differs by
    // platform), in Grayline's normal font, with tabular figures so the numbers
    // still line up. Your own TX lines stay interleaved in their slot (highlighted).
    // Inline styles on every cell so NO external stylesheet can override the
    // column widths/display (the whole CSS-fight this feature went through).
    // Container is inline-block → sizes to content, can't stretch the page.
    const CELL = 'display:inline-block;margin-right:0.7em;vertical-align:baseline;';
    const NUM = CELL + 'text-align:right;font-variant-numeric:tabular-nums;';
    const thRow = (hms, db, dt, fq, msg, col) =>
        '<div style="white-space:nowrap;line-height:1.5;' + col + '">'
      + '<span style="' + CELL + 'width:4.6em">' + hms + '</span>'
      + '<span style="' + NUM + 'width:2.4em">' + db + '</span>'
      + '<span style="' + NUM + 'width:2.7em">' + dt + '</span>'
      + '<span style="' + NUM + 'width:2.9em">' + fq + '</span>'
      + '<span>' + msg + '</span></div>';
    h += '<div style="display:inline-block;font-size:0.9em;margin:4px 0 2px">';
    h += thRow('Time', 'dB', 'DT', 'Freq', 'Message', 'color:#56707e');
    for (const ln of d.thread) {
      const snr = (ln.snr === null || ln.snr === undefined) ? "" : ((ln.snr > 0 ? "+" : "") + ln.snr);
      const dt = (ln.dt === null || ln.dt === undefined) ? "" : ln.dt.toFixed(1);
      // Highlight: an "advance" row (a receiver other than the one you're driving
      // caught a message aimed at you) = amber; my interleaved TX lines = red bg;
      // the target's CQ / RRR / RR73 lines = green bg; everything else normal.
      const _toks = (ln.msg || '').toUpperCase().split(' ');
      const _hl = _toks.includes('CQ') || _toks.includes('RRR') || _toks.includes('RR73');
      let col;
      if (ln.flag_advance) col = 'background:#8a5a12;color:#ffe9c2;font-weight:bold';
      else if (ln.mine) col = 'background:#c0392b;color:#fff;font-weight:bold';
      else if (_hl) col = 'background:#37b24d;color:#000';
      else col = 'color:#cfe3ee';
      // RX-diversity: badge which receivers heard it (+ struck ones that missed),
      // only when >1 receiver is in play, so the single-decoder view is unchanged.
      const heard = ln.heard || [], missed = ln.missed || [];
      let badge = '';
      if (heard.length + missed.length > 1) {
        const hb = heard.map(x => escapeHTML(x.rx)).join(',');
        const mb = missed.length ? ' <span style="color:#8a6a6a;text-decoration:line-through">' + missed.map(escapeHTML).join(',') + '</span>' : '';
        badge = ' <span style="color:#6fae7f;font-size:0.85em">&#9666;' + hb + '</span>' + mb;
      }
      const adv = ln.flag_advance ? '<span title="a receiver you are not driving caught this &mdash; advance WSJT-X">&#8635; </span>' : '';
      h += thRow(escapeHTML(ln.hms), snr, dt, (ln.df || ""), adv + escapeHTML(ln.msg) + badge, col);
    }
    h += '</div>';
  }
  h += '</div>';              // end .stn-thread
  h += stationCtrls(call);    // per-station control panel (mockup — not wired)
  return h + '</div>';
}

// Per-station TX control panel — all three WIRED: Enable = Reply (sets DX, generates
// Tx1, keys up); Halt = /api/wsjtx_halt (msg 8); Clear TX Freq = /api/pick_clear_tx
// (moves the TX offset to the clearest audio slot via the helper). The Enable button
// also reflects LIVE WSJT-X state for THIS station only. Inline grid (3 equal columns).
function stationCtrls(call) {
  if (!txControls) return '';   // helper not configured / disabled in config -> no TX buttons
  const w = lastWsjtx;
  const active = !!(w && (w.dx_call || '').toUpperCase() === (call || '').toUpperCase());
  const c = escapeHTML(call);
  // Style the buttons INLINE: the .stnbtn class rule wasn't applying (buttons render
  // native — grey, appearance:auto), so force it inline incl. appearance reset, and set
  // the Enable-TX color from live WSJT-X state. (class kept only for the click handler.)
  const base = '-webkit-appearance:none;appearance:none;border-radius:5px;padding:5px 12px;font:inherit;font-size:0.92em;cursor:pointer;display:flex;align-items:center;justify-content:center;white-space:nowrap;font-weight:bold;';
  let enBg, enFg, enBd;
  if (active && w.transmitting)    { enBg = '#c92a2a'; enFg = '#fff';    enBd = '#ff6b6b'; }   // red = keying
  else if (active && w.tx_enabled) { enBg = '#2f9e44'; enFg = '#04210d'; enBd = '#37b24d'; }   // green = armed
  else                             { enBg = '#17242b'; enFg = '#cfe3ee'; enBd = '#3a5563'; }   // neutral
  const enSty = base + 'background:' + enBg + ';color:' + enFg + ';border:1px solid ' + enBd + ';';
  const haltSty = base + 'background:#17242b;color:#ffb3ab;border:1px solid #8a4b46;';
  const clearSty = base + 'background:#17242b;color:#cfe3ee;border:1px solid #3a5563;';
  return '<div style="margin-left:auto;flex:0 0 auto;display:grid;grid-template-columns:repeat(3,1fr);gap:10px;align-items:stretch">'
    + '<button type="button" class="stnbtn tx-enable" style="' + enSty + '" data-call="' + c + '" data-act="enable" title="Reply to ' + c + ' — set DX, generate Tx1, key up">Enable TX</button>'
    + '<button type="button" class="stnbtn tx-halt" style="' + haltSty + '" data-call="' + c + '" data-act="halt" title="Halt Tx now">Halt TX</button>'
    + '<button type="button" class="stnbtn tx-clear" style="' + clearSty + '" data-act="clear" title="Move your WSJT-X TX offset to the clearest audio slot">🎯 Clear TX Freq</button>'
    + '</div>';
}

function fetchStationDetail(call) {
  return fetch("/api/station?call=" + encodeURIComponent(call))
    .then(r => r.json())
    .then(d => {
      stationDetail[call] = d;
      const sel = 'tr.detail-row[data-detail="' + ((window.CSS && CSS.escape) ? CSS.escape(call) : call) + '"] > td';
      const cell = document.querySelector(sel);
      if (cell) cell.innerHTML = renderStationDetail(call);
    })
    .catch(e => console.warn("station detail fetch failed:", e));
}

document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button.rowexpand");
  if (!btn) return;
  ev.stopPropagation();
  const call = btn.dataset.call;
  if (!call) return;
  const tr = btn.closest("tr");
  const nextIsDetail = tr && tr.nextElementSibling && tr.nextElementSibling.classList.contains("detail-row");
  if (expandedCalls.has(call)) {
    expandedCalls.delete(call);
    btn.classList.remove("open"); btn.textContent = "▸";
    if (nextIsDetail) tr.nextElementSibling.remove();
  } else {
    expandedCalls.add(call);
    btn.classList.add("open"); btn.textContent = "▾";
    if (tr) {
      let dr = nextIsDetail ? tr.nextElementSibling : null;
      if (!dr) {
        dr = document.createElement("tr");
        dr.className = "detail-row";
        dr.setAttribute("data-detail", call);
        dr.innerHTML = '<td colspan="' + tr.children.length + '">' + renderStationDetail(call) + '</td>';
      }
      // Pin to the top INSTANTLY via a DOM move (no fetch, no re-render): the row
      // and its thread hop under the header row the moment you click. The next 5s
      // poll's pin-sort formalizes the alphabetical order among pinned rows.
      const body = tr.parentNode, header = body.firstElementChild;
      body.insertBefore(tr, header ? header.nextSibling : body.firstChild);
      body.insertBefore(dr, tr.nextSibling);
    }
    fetchStationDetail(call);
  }
});

// Keep any open threads live — re-fetch their detail each tick.
setInterval(() => { expandedCalls.forEach(fetchStationDetail); }, 5000);

// Tune-to-spot fires on mousedown (not click): it triggers the instant you press,
// so a micro-drag, a text-selection, or the table reflowing between press and
// release can't swallow it. The old "click" needed a clean down+up on the exact
// same spot — which is why it felt like it wanted a double-click or a precise hit
// right on the callsign.
// Lightweight toast — used to surface the click-to-tune primary-decoder
// fall-through ("AethC missed this, working via JTDX") in the same amber the
// live-thread flag_advance cue uses. Auto-dismisses; no dependencies.
function grayToast(msg, kind) {
  let host = document.getElementById("gray-toasts");
  if (!host) {
    host = document.createElement("div");
    host.id = "gray-toasts";
    host.style.cssText = "position:fixed;right:14px;bottom:14px;z-index:9999;display:flex;flex-direction:column;gap:6px;max-width:min(92vw,420px)";
    document.body.appendChild(host);
  }
  const t = document.createElement("div");
  const amber = kind === "amber";
  t.style.cssText = "padding:9px 13px;border-radius:8px;font:13px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;"
    + "box-shadow:0 4px 14px rgba(0,0,0,.45);opacity:0;transition:opacity .18s;"
    + (amber ? "background:#8a5a12;color:#ffe9c2;border:1px solid #c98a2a"
             : "background:#1a2330;color:#c8d2dc;border:1px solid #2b3a4d");
  t.textContent = msg;
  host.appendChild(t);
  requestAnimationFrame(() => { t.style.opacity = "1"; });
  setTimeout(() => { t.style.opacity = "0"; setTimeout(() => t.remove(), 220); }, 6000);
}

document.addEventListener("mousedown", (ev) => {
  if (ev.button !== 0) return;                    // left button only
  if (ev.target.closest("button.aim")) return;    // the beam-aim button handles its own click
  if (ev.target.closest("button.rowexpand")) return;  // the expand caret handles its own click
  const tr = ev.target.closest("tr.clickable");
  if (!tr) return;
  const call = tr.dataset.call;
  const freq = parseFloat(tr.dataset.freq);
  const mode = tr.dataset.mode || "";
  if (!call || !freq) return;
  // Visual feedback — flash the row briefly so the operator sees the click registered
  tr.classList.add("tuning");
  setTimeout(() => tr.classList.remove("tuning"), 600);
  fetch("/api/tune", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({dx_call: call, freq_khz: freq, mode: mode})
  }).then(r => r.json()).then(j => {
    if (j.ok) {
      console.log(`tuned ${call} on ${freq}: ${j.message || ''}`);
      if (j.staged_no_tx) {
        // Decodium: click stages only (setDxCall). Keying is the Enable TX button.
        grayToast(`⏳ staged ${call} — NO TX. Press Enable TX to work.`, "amber");
      } else if (j.primary_missed) {
        const pl = j.primary_label || "primary decoder";
        grayToast(`⚑ ${pl} missed ${call} — working via ${j.worked_via}`, "amber");
      }
    } else {
      // Surface the backend's real reason (it lives in .message, not .error).
      console.warn(`tune ${call} on ${freq} FAILED [${j.route||'?'}]: ${j.message || j.error || 'unknown'}`);
    }
  }).catch(e => console.error("tune fetch failed:", e));
});

// Click-to-aim: a beam-bearing button rotates the rotator to that azimuth (VHF+ bands).
// Lives on the same delegated path as click-to-tune; the tune handler bails on these.
document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button.aim");
  if (!btn) return;
  ev.stopPropagation();
  const az = parseFloat(btn.dataset.az);
  if (isNaN(az)) return;
  btn.classList.add("aiming");
  setTimeout(() => btn.classList.remove("aiming"), 900);
  fetch("/api/rotor", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({op: "goto", az: az})
  }).then(r => r.json()).then(j => {
    console.log(`aim ${az}°: ${j.ok ? 'ok' : (j.error || 'failed')}`);
  }).catch(e => console.error("aim fetch failed:", e));
});

// Per-station control buttons (Enable TX / Halt TX). Delegated so it works on the
// dynamically-rendered detail rows. The buttons don't stopPropagation themselves —
// they bubble here; the row-tune + caret handlers bail on non-clickable detail rows.
document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button.stnbtn[data-act]");
  if (!btn) return;
  ev.stopPropagation();
  const call = btn.dataset.call, act = btn.dataset.act;
  btn.classList.add("tuning");
  setTimeout(() => btn.classList.remove("tuning"), 600);
  if (act === "clear") {
    // Clear TX Freq = same action as the header 🎯 button: pick the clearest audio slot
    // and set WSJT-X's TX offset there via the helper. Not station-specific; no call needed.
    const orig = btn.innerHTML;
    btn.innerHTML = "… setting";
    fetch("/api/pick_clear_tx", {cache:"no-store"})
      .then(r => r.json())
      .then(j => { btn.innerHTML = j.ok ? ("✓ " + j.hz + " Hz") : ("✗ " + (j.helper || j.error || "failed")); })
      .catch(e => { btn.innerHTML = "✗ " + e.message; })
      .finally(() => setTimeout(() => { btn.innerHTML = orig; }, 2500));
    return;
  }
  if (!call) return;
  if (act === "enable") {
    // Enable TX = Configure over UDP (select station + generate Tx1-6), then click
    // WSJT-X's Enable Tx button via the UIAutomation helper. Backend resolves the
    // grid from the spot cache, so we just pass the call.
    fetch("/api/wsjtx_enable?call=" + encodeURIComponent(call))
      .then(r => r.json())
      .then(j => console.log("Enable TX " + call + ": " + (j.ok ? 'ok' : (j.error || 'failed'))
        + " [cfg:" + (j.configure || '?') + " gen:" + (j.gen_msgs || '?') + " en:" + (j.enable_tx || '?') + "]"))
      .catch(e => console.error("Enable TX fetch failed:", e));
  } else if (act === "halt") {
    fetch("/api/wsjtx_halt")
      .then(r => r.json())
      .then(j => console.log("Halt TX: " + (j.ok ? 'ok' : (j.error || 'failed'))))
      .catch(e => console.error("Halt TX fetch failed:", e));
  }
});

// ============== View tabs (Live / Scores / Log search) ==============
function switchView(name) {
  for (const btn of document.querySelectorAll(".view-tabs button")) {
    btn.classList.toggle("active", btn.dataset.view === name);
  }
  for (const sec of document.querySelectorAll(".view-section")) {
    sec.classList.toggle("active", sec.id === "view_" + name);
  }
}
for (const btn of document.querySelectorAll(".view-tabs button")) {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
}

// ============== Scores tab ==============
function awardRow(name, worked, confirmed, target) {
  const cls = (confirmed === 0) ? "empty" : (target && confirmed >= target ? "complete" : "partial");
  return `<tr>
    <td class="s-name">${name}</td>
    <td class="s-w">${worked != null ? worked : ""}</td>
    <td class="s-c ${cls}">${confirmed}</td>
    <td class="s-g">${target || ""}</td>
  </tr>`;
}
function awardCard(title, rows) {
  return `<div class="score-card">
    <h3>${title}</h3>
    <table>
      <tr><th>Award</th><th>W</th><th>C</th><th>Goal</th></tr>
      ${rows.join("")}
    </table>
  </div>`;
}
let rareMatrixOpen = true, oqrsClaimOpen = true, oqrsSuspOpen = false, m0oxoOpen = true;
let rareSort = "rarity";   // "rarity" (rank, rarest first) | "az" (entity name)
let rareFilter = "all";    // "all" | "needed" | "worked" — persists across re-sort
// Apply the current Show filter to already-rendered rows (no re-render).
function applyRareFilter(host) {
  host.querySelectorAll("table.rm tr").forEach(tr => {
    if (tr.querySelector("th")) return;
    let show = true;
    if (rareFilter === "needed") show = tr.classList.contains("rm-needed") || tr.classList.contains("rm-worked");
    else if (rareFilter === "worked") show = tr.classList.contains("rm-worked");
    tr.style.display = show ? "" : "none";
  });
}
// Most Wanted tab: OQRS-claimable + suspect punch-lists, then the full progress
// matrix (worked/confirmed/claimable/suspect per band & mode).
function renderRareMatrix(j) {
  const host = document.getElementById("rare_matrix");
  if (!host) return;
  if (!j.rare_progress || !j.rare_progress.length) { host.innerHTML = ""; return; }
  const rp = j.rare_progress.slice();
  if (rareSort === "az") rp.sort((a, b) => a.name.localeCompare(b.name));
  else rp.sort((a, b) => a.rank - b.rank);
  const BANDS = ["160m","80m","40m","30m","20m","17m","15m","12m","10m","6m"];
  const BL = {"160m":"160","80m":"80","40m":"40","30m":"30","20m":"20","17m":"17","15m":"15","12m":"12","10m":"10","6m":"6"};
  const GLY = {confirmed:"✓", claimable:"◆", suspect:"?", worked:"·"};
  const cell = s => `<td class="s ${s}" title="${s}">${GLY[s] || ""}</td>`;
  const workedN = rp.filter(r => r.worked).length;
  let rows = "";
  for (const r of rp) {
    const cls = r.confirmed ? "rm-conf" : (r.worked ? "rm-worked" : "rm-needed");
    rows += `<tr class="${cls}"><td class="rk">${r.rank}</td>`
      + `<td class="ent" title="${escapeHTML(r.name)} (DXCC ${r.dxcc})">${escapeHTML(r.name)}</td>`
      + BANDS.map(b => cell(r.bands[b] || "new")).join("")
      + cell(r.modes.CW) + cell(r.modes.Phone) + cell(r.modes.Digital)
      + `</tr>`;
  }
  const hdr = `<tr><th>#</th><th>Entity</th>` + BANDS.map(b => `<th>${BL[b]}</th>`).join("")
    + `<th>CW</th><th>Ph</th><th>Dig</th></tr>`;
  const cl = j.oqrs_claimable || [], su = j.oqrs_suspect || [];
  const clItems = cl.map(e => `<li><span class="rk">#${e.rank}</span><b>${escapeHTML(e.name)}</b> — `
    + e.slots.map(s => `${s.band} <span class="mwc">${escapeHTML(s.call)}</span>`).join(", ") + `</li>`).join("");
  const suItems = su.map(e => `<li><span class="rk">#${e.rank}</span><b>${escapeHTML(e.name)}</b> — `
    + e.slots.map(s => `${s.band} <span class="mwc">${escapeHTML((s.calls || []).join("/"))}</span>`).join(", ") + `</li>`).join("");
  const claimBox = cl.length ? `<details class="oqrs-box claim"${oqrsClaimOpen ? " open" : ""}>`
    + `<summary>◆ Confirmable via OQRS — ${cl.length} rare${cl.length > 1 ? "s" : ""} one QSL request away</summary>`
    + `<ul>${clItems}</ul></details>` : "";
  const suspBox = su.length ? `<details class="oqrs-box susp"${oqrsSuspOpen ? " open" : ""}>`
    + `<summary>? Suspect — ${su.length} logged but not in the DX's log (verify)</summary>`
    + `<ul>${suItems}</ul></details>` : "";
  const mo = j.m0oxo || [];
  const moNew = mo.filter(e => e.status === "new"), moPart = mo.filter(e => e.status === "partial"),
        moDone = mo.filter(e => e.status === "done");
  const moTag = e => e.status === "new" ? ` <span class="mo-new">NEW ENTITY</span>`
    : e.status === "partial" ? ` <span class="mo-part">&#10003; entity &middot; ${e.open_slots.length} band${e.open_slots.length > 1 ? "s" : ""} unconfirmed</span>`
    : ` <span class="mo-done">&#10003; confirmed</span>`;
  const moLi = e => `<li class="mo-${e.status}"><span class="rk">${e.rank < 9999 ? "#" + e.rank : "—"}</span>`
    + `<b>${escapeHTML(e.name)}</b>${moTag(e)} — <span class="mwc">${e.calls.map(escapeHTML).join(", ")}</span></li>`;
  const moItems = [...moNew, ...moPart, ...moDone].map(moLi).join("");
  const moSummary = (moNew.length ? `${moNew.length} NEW ENTITY` : "nothing new")
    + (moPart.length ? `, ${moPart.length} with unconfirmed bands` : "")
    + `, ${moDone.length} already confirmed`;
  const moBox = mo.length ? `<details class="oqrs-box m0oxo"${m0oxoOpen ? " open" : ""}>`
    + `<summary>M0OXO-managed logs holding your call — ${moSummary} (m0oxo.com, separate from Club Log)</summary>`
    + `<ul>${moItems}</ul></details>` : "";
  host.innerHTML = claimBox + suspBox + moBox
    + `<details class="rare-matrix"${rareMatrixOpen ? " open" : ""}>`
    + `<summary>Most Wanted — worked / confirmed by band &amp; mode (${workedN}/${rp.length} worked)</summary>`
    + `<div class="rm-controls">Sort: `
    + `<button data-rms="rarity" class="${rareSort === "rarity" ? "active" : ""}">rarity</button>`
    + `<button data-rms="az" class="${rareSort === "az" ? "active" : ""}">A&ndash;Z</button>`
    + `&nbsp;&nbsp;Show: `
    + `<button data-rmf="all" class="${rareFilter === "all" ? "active" : ""}">all</button>`
    + `<button data-rmf="needed" class="${rareFilter === "needed" ? "active" : ""}">needed (unconfirmed)</button>`
    + `<button data-rmf="worked" class="${rareFilter === "worked" ? "active" : ""}">worked, not confirmed</button>`
    + `&nbsp;&nbsp;<span style="color:#9f9">✓</span> conf &nbsp;<span style="color:#6ff">◆</span> OQRS &nbsp;<span style="color:#f9a">?</span> verify &nbsp;<span style="color:#fc6">·</span> worked</div>`
    + `<div class="rm-scroll"><table class="rm">${hdr}${rows}</table></div></details>`;
  const det = host.querySelector("details.rare-matrix");
  if (det) det.addEventListener("toggle", () => { rareMatrixOpen = det.open; });
  const cbx = host.querySelector("details.oqrs-box.claim");
  if (cbx) cbx.addEventListener("toggle", () => { oqrsClaimOpen = cbx.open; });
  const sbx = host.querySelector("details.oqrs-box.susp");
  if (sbx) sbx.addEventListener("toggle", () => { oqrsSuspOpen = sbx.open; });
  const mbx = host.querySelector("details.oqrs-box.m0oxo");
  if (mbx) mbx.addEventListener("toggle", () => { m0oxoOpen = mbx.open; });
  host.querySelectorAll("[data-rmf]").forEach(btn => btn.addEventListener("click", () => {
    rareFilter = btn.dataset.rmf;
    host.querySelectorAll("[data-rmf]").forEach(b => b.classList.toggle("active", b === btn));
    applyRareFilter(host);
  }));
  host.querySelectorAll("[data-rms]").forEach(btn => btn.addEventListener("click", () => {
    rareSort = btn.dataset.rms;
    renderRareMatrix(lastScores);   // re-sort rows; filter state is preserved
  }));
  applyRareFilter(host);   // re-apply current Show filter after a (re-)render
}

function renderScores(j) {
  const grid = document.getElementById("scores_grid");
  if (!j || j.error) {
    grid.innerHTML = `<span style="color:#f55">${(j && j.error) || "scores unavailable"}</span>`;
    return;
  }
  lastScores = j;   // remember for instant re-render when an award toggle changes
  // Capture mode-DXCC confirmed counts so spot pills can auto-retire at target.
  if (j.dxcc) {
    for (const k of ["CW", "Phone", "Digital"]) {
      if (j.dxcc[k]) modeAwardConfirmed[k] = j.dxcc[k].confirmed;
    }
  }
  const cards = [];

  // DXCC by mode class (Mixed/CW/Phone/Digital/Satellite)
  {
    const rows = [];
    const DXCC_KEY = {Mixed:"dxcc_mixed", CW:"dxcc_cw", Phone:"dxcc_phone",
                      Digital:"dxcc_digital", Satellite:"dxcc_satellite"};
    for (const cls of ["Mixed", "CW", "Phone", "Digital", "Satellite"]) {
      if (!awardOn(DXCC_KEY[cls])) continue;
      const d = j.dxcc[cls] || {worked: 0, confirmed: 0};
      rows.push(awardRow("DXCC " + cls, d.worked, d.confirmed, 100));
    }
    if (rows.length) cards.push(awardCard("DXCC", rows));
  }

  // Mode DXCC spot-highlighting toggles — entity-level (any band), auto-retire
  // at 100 confirmed. "On" = highlight spots of entities you still need on that
  // mode; auto-off once the award is earned (re-check to chase endorsements).
  {
    const chips = [];
    for (const k of ["CW", "Phone", "Digital"]) {
      const c = (j.dxcc[k] || {confirmed: 0}).confirmed;
      const done = c >= MODE_DXCC_TARGET;
      const active = modeAwardActive(k);
      chips.push(
        `<label class="mode-chip ${active ? "on" : "off"}" `
        + `title="${active ? "highlighting spots needed for DXCC " + k : "muted — earned, not highlighting"}">`
        + `<input type="checkbox" data-modechip="${k}" ${active ? "checked" : ""}>`
        + `${k} ${c}/${MODE_DXCC_TARGET}${done ? " ✓" : ""}</label>`
      );
    }
    cards.push(`<div class="score-card"><h3>Mode DXCC — spot highlights</h3>`
      + `<div class="mode-chips">${chips.join("")}</div>`
      + `<div class="mode-hint">On = highlight spots you still need on that mode, any band. `
      + `Auto-off at ${MODE_DXCC_TARGET} confirmed; re-check to chase endorsements.</div></div>`);
  }

  // DXCC by band — 160-6m always, plus any VHF/UHF where we have entries
  if (awardOn("dxcc_by_band")) {
    const rows = [];
    const ALL_BANDS = ["160m","80m","40m","30m","20m","17m","15m","12m","10m","6m",
                      "2m","1.25m","70cm","33cm","23cm","13cm","9cm","6cm","3cm","1.25cm"];
    for (const b of ALL_BANDS) {
      const d = j.dxcc_by_band && j.dxcc_by_band[b];
      if (!d) continue;
      rows.push(awardRow("DXCC " + b, d.worked, d.confirmed, 100));
    }
    if (rows.length) cards.push(awardCard("DXCC by Band", rows));
  }

  // Worked-All & Challenge — Challenge, WAS, WAJA, WAZ, FFMA (each toggleable)
  {
    const rows = [];
    if (awardOn("challenge")) rows.push(awardRow("DXCC Challenge", j.challenge.worked, j.challenge.confirmed, 1000));
    if (awardOn("was")) rows.push(awardRow("WAS", j.was.worked, j.was.confirmed, j.was.target));
    if (j.waja && awardOn("waja")) {
      rows.push(awardRow("WAJA (JARL)", j.waja.worked, j.waja.confirmed, j.waja.target));
    }
    if (awardOn("waz")) rows.push(awardRow("WAZ", j.waz.worked, j.waz.confirmed, j.waz.target));
    if (j.wpx && awardOn("wpx")) rows.push(awardRow("WPX", j.wpx.worked, j.wpx.confirmed, j.wpx.target));
    if (j.wae && awardOn("wae")) rows.push(awardRow("WAE (Eu)", j.wae.worked, j.wae.confirmed, j.wae.target));
    if (j.ffma && awardOn("ffma")) {
      rows.push(awardRow("FFMA (6m)", j.ffma.worked, j.ffma.confirmed, j.ffma.target));
    }
    if (rows.length) cards.push(awardCard("Worked-All &amp; Challenge", rows));
  }

  // WAJA prefecture grid (kanji drill-in) — only when WAJA is enabled.
  if (awardOn("waja") && j.waja) {
    const conf = new Set(j.waja.confirmed_codes || []);
    const work = new Set(j.waja.worked_codes || []);
    const cells = JA_PREFECTURES.map(([code, kanji, romaji]) => {
      const st = conf.has(code) ? "conf" : (work.has(code) ? "work" : "new");
      return `<span class="pref pref-${st}" title="${romaji} (${code})">${kanji}</span>`;
    }).join("");
    cards.push(`<details class="score-card waja-detail" ${wajaGridOpen ? "open" : ""}>`
      + `<summary>日本 — WAJA prefectures (${j.waja.confirmed}/${j.waja.target})</summary>`
      + `<div class="pref-grid">${cells}</div>`
      + `<div class="mode-hint">Green = confirmed · amber = worked, unconfirmed · dim = needed. Hover for romaji.</div>`
      + `</details>`);
  }

  // Five-Band awards + Honor Roll — completion-style awards. The C column is
  // "bands complete" (out of 5); the hint line shows the per-band counts so the
  // lagging band is obvious. Honor Roll is a standing off confirmed entities.
  {
    const rows = [];
    const hints = [];
    const fbFmt = (byBand, tgt) => Object.keys(byBand)
      .map(b => `<span class="${byBand[b] >= tgt ? "fb-done" : "fb-need"}">${b} ${byBand[b]}</span>`)
      .join(" · ");
    if (awardOn("nbdxcc") && j.nb_dxcc && j.nb_dxcc.has_base) {
      // 5BDXCC base earned — show the N-Band milestone (8BDXCC, 10BDXCC, ...).
      const d = j.nb_dxcc;
      rows.push(awardRow(`${d.level}BDXCC`, null, d.level, 10));
      const shortStr = Object.keys(d.short).length
        ? Object.keys(d.short).map(b => `<span class="fb-need">${b} ${d.short[b]}</span>`).join(" · ")
        : "all Challenge bands done";
      hints.push(`<div class="mode-hint"><b>${d.level}BDXCC</b> = 5BDXCC (80-10m) + endorsements `
        + `(${d.bands.join(", ")}). Toward 10BDXCC: ${shortStr}.</div>`);
    } else if (awardOn("nbdxcc") && j.five_band_dxcc) {
      // Still building the 5BDXCC base — show per-band progress toward it.
      const d = j.five_band_dxcc;
      rows.push(awardRow("5BDXCC (80-10m)", null, d.bands_complete, d.target_bands));
      hints.push(`<div class="mode-hint">5BDXCC (100/band): ${fbFmt(d.by_band, d.per_band_target)}</div>`);
    }
    if (awardOn("5bwas") && j.five_band_was) {
      const d = j.five_band_was;
      rows.push(awardRow("5BWAS", null, d.bands_complete, d.target_bands));
      hints.push(`<div class="mode-hint">5BWAS (50/band): ${fbFmt(d.by_band, d.per_band_target)}</div>`);
    }
    if (awardOn("honor_roll") && j.honor_roll) {
      const d = j.honor_roll;
      rows.push(awardRow("DXCC Honor Roll", null, d.confirmed, d.honor_roll_at));
      hints.push(`<div class="mode-hint">Honor Roll at ${d.honor_roll_at}, #1 at ${d.number_one_at} `
        + `(counts all confirmed entities; may read high vs current-only).</div>`);
    }
    if (rows.length) {
      cards.push(`<div class="score-card"><h3>5-Band &amp; Honor Roll</h3>`
        + `<table><tr><th>Award</th><th>W</th><th>C</th><th>Goal</th></tr>${rows.join("")}</table>`
        + hints.join("") + `</div>`);
    }
  }

  // WAS by mode + Triple Play + WAC
  {
    const rows = [];
    const WASM_KEY = {CW:"was_cw", Phone:"was_phone", Digital:"was_digital"};
    if (j.was_by_mode) {
      for (const k of ["CW", "Phone", "Digital"]) {
        const d = j.was_by_mode[k];
        if (d && awardOn(WASM_KEY[k])) rows.push(awardRow("WAS " + k, d.worked, d.confirmed, 50));
      }
    }
    const tpOn = j.triple_play && awardOn("triple_play");
    if (tpOn) {
      const tp = j.triple_play;
      rows.push(awardRow("Triple Play", null, tp.legs_complete, tp.target_legs));
    }
    const wacOn = j.wac && awardOn("wac");
    if (wacOn) {
      rows.push(awardRow("WAC", j.wac.worked, j.wac.confirmed, j.wac.target));
    }
    if (rows.length) {
      const hints = [];
      hints.push(`<div class="mode-hint">Per-mode WAS counts LoTW or card (no eQSL).</div>`);
      if (tpOn && j.triple_play.legs) {
        const lg = j.triple_play.legs, t = j.triple_play.per_leg_target;
        const legStr = ["CW","Phone","Digital"].map(k =>
          `<span class="${lg[k] >= t ? "fb-done" : "fb-need"}">${k} ${lg[k]}/${t}</span>`).join(" · ");
        hints.push(`<div class="mode-hint"><b>Triple Play</b> = WAS earned on all three modes, `
          + `<b>LoTW only</b> — ${j.triple_play.legs_complete}/3 legs done: ${legStr}.</div>`);
      }
      if (wacOn && j.wac.continents) {
        hints.push(`<div class="mode-hint">WAC continents confirmed: ${j.wac.continents.join(", ") || "none"}.</div>`);
      }
      cards.push(`<div class="score-card"><h3>WAS by Mode / Triple Play / WAC</h3>`
        + `<table><tr><th>Award</th><th>W</th><th>C</th><th>Goal</th></tr>${rows.join("")}</table>`
        + hints.join("") + `</div>`);
    }
  }

  // WAS by Band — single-band WAS endorsements (160m..70cm). Bands within reach
  // of completion list the exact missing states so the finish line is visible.
  if (j.was && j.was.by_band_detail && awardOn("was_band")) {
    const detail = j.was.by_band_detail;
    const order = ["160m","80m","60m","40m","30m","20m","17m","15m","12m","10m","6m","2m","1.25m","70cm","33cm","23cm","13cm","6cm","3cm"];
    const present = order.filter(b => detail[b])
      .concat(Object.keys(detail).filter(b => !order.includes(b)).sort());
    const rows = present.map(b => {
      const d = detail[b];
      const togo = 50 - d.confirmed;
      let status, cls;
      if (togo <= 0) { status = `<span class="ff-conf">&#x2705; WAS</span>`; cls = "wasb-done"; }
      else if (d.missing.length <= 6) {
        status = `<span class="wasb-need"><b>${togo} to go:</b> ${d.missing.join(" ")}</span>`;
        cls = (togo <= 3) ? "wasb-close" : "";
      } else { status = `<span class="wasb-need">${togo} to go</span>`; cls = ""; }
      return `<tr class="${cls}"><td class="wasb-band">${b}</td><td class="wasb-cnt">${d.confirmed}/50</td><td>${status}</td></tr>`;
    }).join("");
    const doneN = present.filter(b => detail[b].confirmed >= 50).length;
    cards.push(`<div class="score-card was-band">
      <h3>WAS by Band <span class="ff-count">${doneN} earned</span></h3>
      <table class="ff-table"><tr><th>band</th><th>states</th><th>status</th></tr>${rows}</table>
      <div class="mode-hint">Single-band WAS endorsements. Bands within 6 of completion list the missing states; within 3 are highlighted. &#x2705; = earned.</div>
    </div>`);
  }

  // WAE by Band — single-band Worked All Europe (73 WAE countries). 6m/160m WAE
  // are the grail-tier chases; bands within reach list the missing countries.
  if (j.wae && j.wae.by_band_detail && awardOn("wae")) {
    const tgt = j.wae.target || 73;
    const detail = j.wae.by_band_detail;
    const order = ["160m","80m","60m","40m","30m","20m","17m","15m","12m","10m","6m","2m","1.25m","70cm","33cm","23cm"];
    const present = order.filter(b => detail[b])
      .concat(Object.keys(detail).filter(b => !order.includes(b)).sort());
    const rows = present.map(b => {
      const d = detail[b];
      const togo = tgt - d.confirmed;
      let status, cls;
      if (togo <= 0) { status = `<span class="ff-conf">&#x2705; WAE</span>`; cls = "wasb-done"; }
      else if (d.missing.length && d.missing.length <= 10) {
        status = `<span class="wasb-need"><b>${togo} to go:</b> ${d.missing.join(", ")}</span>`;
        cls = (togo <= 5) ? "wasb-close" : "";
      } else { status = `<span class="wasb-need">${togo} to go</span>`; cls = ""; }
      return `<tr class="${cls}"><td class="wasb-band">${b}</td><td class="wasb-cnt">${d.confirmed}/${tgt}</td><td>${status}</td></tr>`;
    }).join("");
    const doneN = present.filter(b => detail[b].confirmed >= tgt).length;
    const mixConf = j.wae.confirmed, miss = j.wae.missing || [], unw = new Set(j.wae.unworked || []);
    const mixLine = (mixConf >= tgt)
      ? `<div class="mode-hint"><span class="ff-conf">&#x2705; WAE Mixed complete (${mixConf}/${tgt})</span></div>`
      : `<div class="mode-hint"><b>WAE Mixed: ${mixConf}/${tgt}</b> &mdash; need ${tgt - mixConf}: `
        + miss.map(n => unw.has(n) ? `<b class="wae-unworked">${n}</b>` : n).join(", ")
        + ` <span class="wae-leg">(bold = not yet worked; plain = worked, awaiting QSL)</span></div>`;
    cards.push(`<div class="score-card was-band">
      <h3>WAE by Band <span class="ff-count">${doneN} earned</span></h3>
      ${mixLine}
      <table class="ff-table"><tr><th>band</th><th>countries</th><th>status</th></tr>${rows}</table>
      <div class="mode-hint">Single-band Worked All Europe (DARC, ${tgt} WAE countries). 6m &amp; 160m WAE are the grail-tier ones. &#x2705; = earned.</div>
    </div>`);
  }

  // VHF/UHF — VUCC by band + Satellite
  {
    const rows = [];
    const VUCC_TGT = {"6m":100,"2m":100,"1.25m":50,"70cm":50,"33cm":25,"23cm":25,"13cm":10,"9cm":5,"6cm":5,"3cm":5};
    if (j.vucc_satellite && awardOn("vucc_satellite")) {
      rows.push(awardRow("VUCC Satellite", j.vucc_satellite.worked, j.vucc_satellite.confirmed, j.vucc_satellite.target));
    }
    if (awardOn("vucc")) {
      for (const b of ["6m","2m","1.25m","70cm","33cm","23cm","13cm","9cm","6cm","3cm"]) {
        if (j.vucc && j.vucc[b] != null) {
          rows.push(awardRow("VUCC " + b, null, j.vucc[b], VUCC_TGT[b] || 25));
        }
      }
    }
    if (rows.length) cards.push(awardCard("VHF / UHF / Satellite VUCC", rows));
  }

  // Last 5 DXCC ATNOs (all-time-new entities) — most recent first.
  if (j.last5_atno && j.last5_atno.length) {
    const fmtd = s => (s && s.length >= 8) ? `${s.slice(0,4)}-${s.slice(4,6)}-${s.slice(6,8)}` : (s || "");
    const rows = j.last5_atno.map(a =>
      `<tr><td class="s-name">${fmtd(a.date)}</td>`
      + `<td>${escapeHTML(a.country || "?")}</td><td>${escapeHTML(a.call || "")}</td>`
      + `<td>${escapeHTML(a.band || "")}</td><td>${escapeHTML(a.mode || "")}</td></tr>`).join("");
    cards.push(`<div class="score-card"><h3>Last 5 DXCC ATNOs</h3>`
      + `<table class="atno-tbl"><colgroup><col style="width:26%"><col style="width:32%"><col style="width:16%"><col style="width:12%"><col style="width:14%"></colgroup>`
      + `<tr><th>Date</th><th>Entity</th><th>Call</th><th>Band</th><th>Mode</th></tr>${rows}</table>`
      + `<div class="mode-hint">ATNO = All-Time-New-One: your first-ever QSO with that DXCC entity.</div></div>`);
  }

  // Contacts by mode × year — vanilla CSS stacked bars, zero charting deps.
  if (j.qso_by_year_mode && Object.keys(j.qso_by_year_mode).length) {
    const MC = [["CW","#f2c14e"],["Phone","#4ea3f2"],["Digital","#5fd07a"],["Other","#8a8a8a"]];
    const years = Object.keys(j.qso_by_year_mode).sort().reverse();   // newest first
    const legend = MC.map(([k,c]) => `<span class="myl"><span class="mysw" style="background:${c}"></span>${k}</span>`).join("");
    const rows = years.map(yr => {
      const r = j.qso_by_year_mode[yr];
      const tot = MC.reduce((s,[k]) => s + (r[k]||0), 0);
      if (!tot) return "";
      const segs = MC.map(([k,c]) => {
        const n = r[k]||0; if (!n) return "";
        const pct = n/tot*100;
        return `<span class="myseg" style="width:${pct}%;background:${c}" title="${k}: ${n.toLocaleString()} (${pct.toFixed(1)}%)">${pct>=9?Math.round(pct)+"%":""}</span>`;
      }).join("");
      return `<div class="myrow"><span class="myyr">${yr}</span><span class="mybar">${segs}</span><span class="mytot">${tot.toLocaleString()}</span></div>`;
    }).join("");
    cards.push(`<div class="score-card mychart"><h3>Contacts by Mode × Year</h3>`
      + `<div class="mylegend">${legend}</div>` + rows
      + `<div class="mode-hint">Bar = share of that year's QSOs by mode class; number = year total. Hover a segment for exact count / %.</div></div>`);
  }

  // Scores setup — per-award visibility. ARRL on by default; CQ / JARL opt-in.
  {
    const CAT_LABEL = {ARRL:"ARRL", CQ:"CQ", DARC:"DARC (Europe)", JARL:"JARL (Japan)"};
    const byCat = {};
    for (const [key, label, cat] of AWARD_DEFS) (byCat[cat] = byCat[cat] || []).push([key, label]);
    const sections = ["ARRL", "CQ", "DARC", "JARL"].filter(c => byCat[c]).map(cat => {
      const boxes = byCat[cat].map(([key, label]) =>
        `<label class="awtoggle"><input type="checkbox" data-awardtoggle="${key}" ${awardOn(key) ? "checked" : ""}>${label}</label>`
      ).join("");
      return `<div class="aw-group"><div class="aw-cat">${CAT_LABEL[cat]}</div><div class="aw-boxes">${boxes}</div></div>`;
    }).join("");
    cards.push(`<details class="score-card aw-setup" ${scoresSetupOpen ? "open" : ""}>`
      + `<summary>⚙ Scores setup — choose which awards to track</summary>`
      + sections
      + `<div class="mode-hint">ARRL awards are on by default; CQ and JARL awards are opt-in. `
      + `Saved on this device.</div></details>`);
  }

  grid.innerHTML = cards.join("");
  const awSetup = grid.querySelector("details.aw-setup");
  if (awSetup) awSetup.addEventListener("toggle", () => { scoresSetupOpen = awSetup.open; });
  const wajaDet = grid.querySelector("details.waja-detail");
  if (wajaDet) wajaDet.addEventListener("toggle", () => { wajaGridOpen = wajaDet.open; });
  grid.querySelectorAll("input[data-awardtoggle]").forEach(el => {
    el.addEventListener("change", () => {
      const k = el.dataset.awardtoggle;
      // Match the default → clear the override (back to auto); else store the choice.
      if (el.checked === (AWARD_DEFAULT[k] !== false)) delete awardVis[k];
      else awardVis[k] = el.checked;
      saveAwardVis();
      if (lastScores) renderScores(lastScores);   // instant re-render, no network
    });
  });
  grid.querySelectorAll("input[data-modechip]").forEach(el => {
    el.addEventListener("change", () => {
      const k = el.dataset.modechip;
      const c = modeAwardConfirmed[k];
      const auto = (c == null) ? true : (c < MODE_DXCC_TARGET);   // automatic state
      // Match automatic → clear override (back to auto); else store the choice.
      if (el.checked === auto) delete modeOverrides[k];
      else modeOverrides[k] = el.checked;
      saveModeOverrides();
      refresh();        // re-gate spot pills immediately
      fetchScores();    // re-render this panel (chip styling)
    });
  });
  renderRareMatrix(j);
  renderFfma(j);
  const t = j.totals || {};
  document.getElementById("scores_totals").textContent =
    `${(t.qsos||0).toLocaleString()} QSOs · ${(t.unique_calls||0).toLocaleString()} unique calls · ` +
    `${(t.confirmed_qsos||0).toLocaleString()} confirmed records`;
}
// ============== FFMA tab ==============
function ffmaFmtDate(d) {
  if (!d || d.length < 8) return d || "";
  return d.slice(0,4) + "-" + d.slice(4,6) + "-" + d.slice(6,8);
}
function ffmaAgo(ts) {
  if (!ts) return "";
  const s = Math.floor((Date.now() - ts) / 1000);
  if (s < 0) return "now";
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s/60) + "m ago";
  if (s < 86400) return Math.floor(s/3600) + "h ago";
  return Math.floor(s/86400) + "d ago";
}
function ffmaConfWhat(c) {
  const isUS = /UNITED STATES|USA|CANADA/i.test(c.country||"");
  if (c.new_dxcc && c.country && !isUS)
    return `<span class="ff-newdxcc" title="first time this DXCC entity is confirmed on 6 m — a new country toward 6m DXCC / 10-band">\u{1F30D} NEW DXCC &middot; ${c.country}</span>`;
  if (c.new_grid && c.ffma)
    return `<span class="ff-newffma" title="first confirmation of this FFMA grid — advances the 488">\u{1F3AF} NEW FFMA GRID</span>`;
  if (c.new_grid)
    return `<span class="ff-newgrid" title="first confirmation of this grid on 6 m (VUCC credit) — not one of the 488 FFMA grids">NEW GRID</span>`;
  // already had it — a duplicate, nothing to chase (don't say "re-confirm", it
  // reads like a to-do and tugs Fred back to re-work a grid he already owns)
  if (c.country && !isUS)
    return `<span class="ff-reconf" title="dupe — this DXCC entity is already confirmed on 6 m; nothing to chase, no need to re-work">Dupe DXCC</span>`;
  return `<span class="ff-reconf" title="dupe — this grid is already confirmed on 6 m; nothing to chase, no need to re-work">Dupe Grid</span>`;
}
function ffmaRover(call) {
  if (!call) return "";
  if (call.endsWith("/R")) return ` <span class="ff-rover" title="rover">🚐</span>`;
  if (call.endsWith("/P")) return ` <span class="ff-rover" title="portable">🥾</span>`;
  return "";
}
function ffmaTierBadge(tier, pct) {
  if (tier === "rare") return `<span class="ff-tier ff-rare">rare ${pct}%</span>`;
  if (tier === "uncommon") return `<span class="ff-tier ff-unc">unc ${pct}%</span>`;
  return `<span class="ff-tier ff-common">common</span>`;
}
// Confirmation prognosis badge for the pending list (Fred's hot/warm/ghost/dead).
const FF_CONF = {
  dead:  ["\u{1F480} dead",  "ff-ct ff-ct-dead",  "Op uploaded to LoTW WITHOUT you — provably not in their log. Re-work is the only path."],
  ghost: ["\u{1F47B} ghost", "ff-ct ff-ct-ghost", "Op isn't on LoTW / gone silent. Re-work a LoTW op in-grid, or chase a card."],
  warm:  ["\u{1F312} warm",  "ff-ct ff-ct-warm",  "Worked 3-12 months ago, op on LoTW — fading, but could still confirm."],
  hot:   ["\u{1F525} hot",   "ff-ct ff-ct-hot",   "Recently worked, op on LoTW and hasn't uploaded past it — just wait, likely self-confirms."],
};
function ffmaConfBadge(ct) {
  const c = FF_CONF[ct];
  return c ? `<span class="${c[1]}" title="${c[2]}">${c[0]}</span>` : "";
}
// Per-op status symbol next to each call under "who to nudge". A grid can carry
// several ops with different prognoses (a re-work adds a fresh HOT beside an old
// DEAD), so status lives per-call, not per-grid.
function ffmaCallSym(tier, up) {
  const sym = { dead:"\u{1F480}", ghost:"\u{1F47B}", warm:"\u{1F312}", hot:"\u{1F525}" }[tier];
  if (!sym) return "";
  const titles = {
    dead:  "DEAD — this op uploaded to LoTW without you; a fresh QSO is the only path",
    ghost: "GHOST — op isn't on LoTW / has gone silent; re-work a LoTW op or chase a card",
    warm:  "WARM — op on LoTW, worked 3-12 mo ago; fading but could still confirm",
    hot:   "HOT — op on LoTW, hasn't uploaded past your QSO; likely self-confirms, just wait",
  };
  let title = titles[tier];
  if (tier === "dead" && up) title = `DEAD — uploaded to LoTW ${up} without you. Re-work them.`;
  return `<span class="rwsym rwsym-${tier}" title="${title}">${sym}</span>`;
}
function renderFfma(j) {
  const el = document.getElementById("ffma_panel");
  if (!el) return;
  const f = j.ffma, ch = j.ffma_chase;
  if (!f || !ch) { el.innerHTML = `<span style="color:#888">FFMA data unavailable (6m award not tracked).</span>`; return; }
  const target = f.target || 488;
  const togo = Math.max(0, target - (f.confirmed||0));
  const pct = ((f.confirmed||0) / target * 100).toFixed(1);
  const cards = [];

  // standing header — the grail at a glance
  cards.push(`<div class="ff-standing">
    <div class="ff-big">${f.confirmed}<span class="ff-of"> / ${target}</span></div>
    <div class="ff-sub">grids confirmed &middot; ${f.worked} worked &middot; <b>${togo} to go</b></div>
    <div class="ff-bar"><div class="ff-fill" style="width:${pct}%"></div></div>
    <div class="ff-pctlabel">${pct}% of the grail &middot; FFMA = all 488 CONUS grids on 6 m</div>
  </div>`);

  // latest confirmations — the live "who greened" ticker off the LoTW mirror,
  // so the confirmations announce themselves (new grid / new entity flagged)
  const rc = j.recent_confirmations || [];
  if (rc.length) {
    const rows = rc.map(c => `<tr class="${(c.new_dxcc || c.new_grid) ? "ff-conf-new" : ""}">
      <td class="ff-when" title="${c.date} ${c.state||""}">${ffmaAgo(c.ts)}</td>
      <td class="ff-g">${c.grid||"?"}</td>
      <td>${ffmaTierBadge(c.tier, c.pct)}</td>
      <td class="ff-who">${c.call||"?"}${ffmaRover(c.call)}</td>
      <td>${ffmaConfWhat(c)}</td>
    </tr>`).join("");
    cards.push(`<details class="score-card ff-confirms ff-collapse" ${ffConfOpen ? "open" : ""}>
      <summary>&#x2705; Latest confirmations <span class="ff-count">last ${rc.length}</span></summary>
      <table class="ff-table">
        <tr><th>when</th><th>grid</th><th>rarity</th><th>via</th><th>what</th></tr>
        ${rows}</table>
      <div class="mode-hint">Newest LoTW confirmations off your mirror, so they announce themselves. &#x1F30D; <b>NEW DXCC</b> = a new entity on six &middot; &#x1F3AF; <b>NEW FFMA GRID</b> = advances the 488 &middot; the rest are <b>dupes</b> (a grid/entity you already own — usually a rework landing or a second op; nothing to chase).</div>
    </details>`);
  }

  // recent ATNOs — newest featured big, then the previous few
  const atnos = ch.recent_atnos || (ch.recent_atno ? [ch.recent_atno] : []);
  if (atnos.length) {
    const a = atnos[0];
    const st = a.confirmed
      ? `<span class="ff-conf">CONFIRMED &#x2705;</span>`
      : `<span class="ff-pend">awaiting confirmation</span>`;
    const rest = atnos.slice(1).map(x => {
      const xs = x.confirmed ? `<span class="ff-conf">&#x2705;</span>` : `<span class="ff-pend">pending</span>`;
      return `<tr>
        <td class="ff-g">${x.grid}</td>
        <td>${ffmaTierBadge(x.tier,x.pct)}</td>
        <td class="ff-who">${x.call||"?"}${ffmaRover(x.call)}</td>
        <td class="ff-when">${ffmaFmtDate(x.date)}</td>
        <td>${xs}</td>
      </tr>`;
    }).join("");
    cards.push(`<details class="score-card ff-atno ff-collapse" ${ffAtnoOpen ? "open" : ""}>
      <summary>&#x1F195; Recent ATNOs <span class="ff-count">last ${atnos.length}</span></summary>
      <div class="ff-atno-row">
        <div class="ff-atno-grid">${a.grid}</div>
        <div class="ff-atno-meta">
          <div><span class="ff-newest">newest</span> &middot; via <b>${a.call||"?"}</b>${ffmaRover(a.call)} &middot; ${ffmaFmtDate(a.date)}</div>
          <div>${ffmaTierBadge(a.tier,a.pct)} ${st}</div>
        </div>
      </div>
      ${rest ? `<table class="ff-table ff-atno-tbl">
        <tr><th>grid</th><th>rarity</th><th>via</th><th>worked</th><th></th></tr>
        ${rest}</table>` : ""}
    </details>`);
  }

  // pending confirmation — the chase list
  {
    const ctCount = {hot:0, warm:0, ghost:0, dead:0};
    ch.pending.forEach(p => { if (p.conf_tier in ctCount) ctCount[p.conf_tier]++; });
    const rows = ch.pending.map(p => {
      const who = p.calls.map(c => `${ffmaCallSym(c.tier, c.up)} ${c.call}${ffmaRover(c.call)}`).join(", ");
      const odds = p.multi_op
        ? `<span class="ff-odds-good" title="more than one op worked this grid — any one uploading to LoTW confirms it">${p.calls.length} ops &#x2713;</span>`
        : `<span class="ff-odds-one" title="only one op worked it — hinges on their LoTW upload">1 op</span>`;
      return `<tr class="ff-ct-row-${p.conf_tier||''}">
        <td class="ff-g">${p.grid}</td>
        <td>${ffmaTierBadge(p.tier,p.pct)}</td>
        <td class="ff-when">${ffmaFmtDate(p.date)}</td>
        <td class="ff-who">${who}</td>
        <td>${odds}</td>
      </tr>`;
    }).join("");
    const ctBreak = `<span class="ff-ctbreak" title="grid prognosis (its best op): hot=wait · warm=fading · ghost=re-work/card · dead=they uploaded without you, re-work only">`
      + `\u{1F525}${ctCount.hot} \u{1F312}${ctCount.warm} \u{1F47B}${ctCount.ghost} \u{1F480}${ctCount.dead}</span>`;
    cards.push(`<details class="score-card ff-pending ff-collapse" ${ffPendOpen ? "open" : ""}>
      <summary>&#x23F3; Worked &mdash; awaiting confirmation <span class="ff-count">${ch.pending.length}</span> ${ctBreak}</summary>
      ${ch.pending.length ? `<table class="ff-table">
        <tr><th>grid</th><th>rarity</th><th>last worked</th><th>who to nudge</th><th>odds</th></tr>
        ${rows}</table>
        <div class="mode-hint">Each op under &ldquo;who to nudge&rdquo; carries its own status &mdash; &#x1F480; <b>dead</b> (uploaded without you &rarr; re-work), &#x1F47B; <b>ghost</b> (not on LoTW &rarr; re-work/card), &#x1F525; <b>hot</b> (just wait). A re-worked grid can show several. Grid tint &amp; row order follow the grid&rsquo;s best prognosis; rows clear as confirmations arrive.</div>`
        : `<div class="ff-empty">Nothing pending &mdash; every worked grid is confirmed. &#x1F389;</div>`}
    </details>`);
  }

  // rare/uncommon grids worked — the trophies (rover catches)
  {
    const rows = ch.rares_worked.map(r => {
      const st = r.confirmed ? `<span class="ff-conf">&#x2705;</span>` : `<span class="ff-pend">pending</span>`;
      return `<tr>
        <td class="ff-g">${r.grid}</td>
        <td>${ffmaTierBadge(r.tier, r.pct)}</td>
        <td class="ff-who">${r.call}${ffmaRover(r.call)}</td>
        <td class="ff-when">${ffmaFmtDate(r.date)}</td>
        <td>${st}</td>
      </tr>`;
    }).join("");
    const nRovers = ch.rares_worked.filter(r => r.call && (r.call.endsWith("/R")||r.call.endsWith("/P"))).length;
    cards.push(`<details class="score-card ff-rares ff-collapse" ${ffRaresOpen ? "open" : ""}>
      <summary>&#x1F3C6; Rare &amp; uncommon grids worked <span class="ff-count">${ch.rares_worked.length}</span></summary>
      ${ch.rares_worked.length ? `<table class="ff-table">
        <tr><th>grid</th><th>rarity</th><th>via</th><th>date</th><th></th></tr>
        ${rows}</table>
        <div class="mode-hint">The hard ones &mdash; usually only a rover (&#x1F690;) or portable (&#x1F97E;) puts these on 6 m.${nRovers ? ` ${nRovers} of these came from rovers/portables.` : ""}</div>`
        : `<div class="ff-empty">No rare/uncommon grids worked yet &mdash; the western grails are still ahead.</div>`}
    </details>`);
  }

  // grid log discrepancies — the grid the station ADVERTISED on the air (what
  // WSJT-X logged) != the grid their LoTW upload credits (6m+, terrestrial)
  const gd = j.grid_discrepancies;
  if (gd && gd.count) {
    const rows = gd.items.map(x => {
      const cr = x.credited ? `<span class="ff-g">${x.credited}</span>` : `<span class="ff-pend">no grid</span>`;
      const tag = x.kind === "no_grid"
        ? `<span class="ff-odds-one" title="they advertised this grid on the air but uploaded to LoTW without any grid — no grid credit until they re-upload with one">op: no grid</span>`
        : `<span class="ff-odds-good" title="they advertised this grid in their FT8 transmission but their LoTW upload credits a different one — classic rover with TQSL station location still set to home; nudge them to re-upload">advertised ≠ confirmed</span>`;
      const rarity = x.tier ? ffmaTierBadge(x.tier, x.pct)
                            : `<span class="ff-tier ff-common" title="not an FFMA grid (VUCC only) — no leader-board rarity">n/a</span>`;
      return `<tr>
        <td>${x.band}</td>
        <td class="ff-who">${x.call}${ffmaRover(x.call)}</td>
        <td class="ff-when">${ffmaFmtDate(x.date)}</td>
        <td class="ff-g">${x.logged}${x.ffma ? ` <span class="ff-tier ff-unc">FFMA</span>` : ""}</td>
        <td>${rarity}</td>
        <td>${cr}</td>
        <td>${tag}</td>
      </tr>`;
    }).join("");
    cards.push(`<details class="score-card ff-disc ff-collapse" ${ffDiscOpen ? "open" : ""}>
      <summary>&#x26A0;&#xFE0F; Grid log discrepancies <span class="ff-count">${gd.count}</span></summary>
      <table class="ff-table">
        <tr><th>band</th><th>station</th><th>date</th><th>advertised</th><th>rarity</th><th>LoTW credits</th><th>cause</th></tr>
        ${rows}</table>
    </details>`);
  }

  el.innerHTML = cards.join("");
  // persist collapse state across re-renders (headers act as anchors on long scroll)
  const bindFf = (cls, set) => {
    const dt = el.querySelector("details." + cls);
    if (dt) dt.addEventListener("toggle", () => set(dt.open));
  };
  bindFf("ff-confirms", o => ffConfOpen = o);
  bindFf("ff-atno",    o => ffAtnoOpen = o);
  bindFf("ff-pending", o => ffPendOpen = o);
  bindFf("ff-rares",   o => ffRaresOpen = o);
  bindFf("ff-disc",    o => ffDiscOpen = o);
}
function fetchScores() {
  fetch("/api/scores").then(r => r.json()).then(renderScores)
    .catch(e => console.error("scores fetch failed:", e));
}
fetchScores();
setInterval(fetchScores, 5 * 60 * 1000);  // refresh every 5 min — matches worked_state reload cadence

// ============== Push-alerts config (per-band × per-mode matrix) ==============
let alertsLoaded = false;
function loadAlerts() {
  fetch("/api/alerts").then(r => r.json()).then(renderAlerts)
    .catch(e => { const b = document.getElementById("alerts_body"); if (b) b.textContent = "load failed: " + e; });
}
function updateAlertState(cfg) {
  const el = document.getElementById("alerts_state");
  if (!el) return;
  const n = Object.values(cfg.cells || {}).reduce((a, m) => a + Object.keys(m).length, 0);
  el.textContent = cfg.enabled ? (n ? `on · ${n} cells` : "on · none set") : "off";
}
function renderAlerts(d) {
  const cfg = d.config || { enabled: false, cooldown_min: 30, cells: {} };
  const cells = cfg.cells || {};
  const credRow = `<div class="alerts-credrow" id="alerts_credrow">${d.creds
    ? `<span class="alerts-ok">&#x2705; Pushover connected</span> &middot; <a href="#" id="po_change">change creds</a>`
    : `<span class="alerts-warn">&#x26A0; Pushover not set up yet</span>`}</div>`;
  const credForm = `<div class="alerts-creds" id="po_form" ${d.creds ? 'style="display:none"' : ''}>
      <input type="text" id="po_user" placeholder="Pushover user key" autocomplete="off">
      <input type="text" id="po_token" placeholder="Pushover API token" autocomplete="off">
      <button id="po_save">Save &amp; test</button>
      <span id="po_status" class="alerts-saved"></span>
      <div class="mode-hint">Both come from <b>pushover.net</b> &mdash; your <b>User Key</b> on the dashboard, then create an <b>Application</b> for the <b>API Token</b>. Saved to the server; you'll get a test push to confirm.</div>
    </div>`;
  const head = "<tr><th>band</th>" + d.modes.map(m => `<th colspan="2">${m}</th>`).join("") + "</tr>";
  const sub = "<tr><th></th>" + d.modes.map(() => `<th class="alerts-sub">need</th><th class="alerts-sub">open</th>`).join("") + "</tr>";
  const rows = d.bands.map(b => {
    const tds = d.modes.map(m => {
      const c = (cells[b] && cells[b][m]) || {};
      return `<td><input type="checkbox" data-b="${b}" data-m="${m}" data-f="needed" ${c.needed ? "checked" : ""}></td>`
           + `<td><input type="checkbox" data-b="${b}" data-m="${m}" data-f="open" ${c.open ? "checked" : ""}></td>`;
    }).join("");
    return `<tr><td class="alerts-band">${b}</td>${tds}</tr>`;
  }).join("");
  document.getElementById("alerts_body").innerHTML = credRow + credForm + `
    <div class="alerts-top">
      <label><input type="checkbox" id="alerts_enabled" ${cfg.enabled ? "checked" : ""}> <b>Enable push alerts</b></label>
      <label style="margin-left:1.2em">cooldown <input type="number" id="alerts_cooldown" min="1" max="240" value="${cfg.cooldown_min || 30}" style="width:3.5em"> min</label>
      <label style="margin-left:1.2em" title="Alert only on spots YOUR OWN receiver decoded (WSJT-X / SparkGap), not other stations' spots. A nearby big-gun (e.g. a buddy's superstation) hears DX you can't, and those slip through the distance filter as 'local' — this gates on what you can actually hear."><input type="checkbox" id="alerts_local" ${cfg.local_only === false ? "" : "checked"}> my RX only</label>
      <button id="alerts_test" style="margin-left:1.2em">Send test</button>
      <span id="alerts_saved" class="alerts-saved"></span>
    </div>
    <table class="alerts-matrix">${head}${sub}${rows}</table>
    <div class="mode-hint">Each cell &mdash; <b>need</b>: ping on a wanted entity/grid for that band's award scope · <b>open</b>: ping on any local activity (band's alive). Es/tropo modes gate on local spotters; <b>MSK144</b> uses continental meteor-scatter range. Blank row = silence (the default). "Calls you" always pings regardless. Changes save instantly.</div>`;
  const body = document.getElementById("alerts_body");
  body.querySelectorAll('input[type=checkbox][data-b], #alerts_enabled, #alerts_cooldown, #alerts_local').forEach(el =>
    el.addEventListener("change", saveAlerts));
  document.getElementById("alerts_test").addEventListener("click", testAlerts);
  const poSave = document.getElementById("po_save");
  if (poSave) poSave.addEventListener("click", saveCreds);
  const poChange = document.getElementById("po_change");
  if (poChange) poChange.addEventListener("click", e => {
    e.preventDefault();
    const f = document.getElementById("po_form");
    if (f) f.style.display = "";
  });
  updateAlertState(cfg);
}
function saveCreds() {
  const user = document.getElementById("po_user").value.trim();
  const token = document.getElementById("po_token").value.trim();
  const st = document.getElementById("po_status");
  if (!user || !token) { if (st) st.textContent = "enter both fields"; return; }
  if (st) st.textContent = "saving…";
  fetch("/api/alerts/creds", { method: "POST", body: JSON.stringify({ user, token }) })
    .then(r => r.json()).then(d => {
      if (!d.ok) { if (st) st.textContent = d.error || "save failed"; return; }
      return fetch("/api/alerts/test", { method: "POST" }).then(r => r.json()).then(t => {
        if (st) st.textContent = t.ok ? "saved ✓ — test sent, check your phone" : ("saved, but test failed: " + (t.error || ""));
        setTimeout(loadAlerts, 3500);   // refresh to the connected state
      });
    }).catch(e => { if (st) st.textContent = "error: " + e; });
}
function gatherAlerts() {
  const cells = {};
  document.querySelectorAll("#alerts_body input[type=checkbox][data-b]").forEach(el => {
    if (!el.checked) return;
    const b = el.dataset.b, m = el.dataset.m, f = el.dataset.f;
    (cells[b] = cells[b] || {})[m] = cells[b][m] || {};
    cells[b][m][f] = true;
  });
  return {
    enabled: document.getElementById("alerts_enabled").checked,
    local_only: document.getElementById("alerts_local").checked,
    cooldown_min: parseInt(document.getElementById("alerts_cooldown").value) || 30,
    cells,
  };
}
function saveAlerts() {
  const cfg = gatherAlerts();
  fetch("/api/alerts", { method: "POST", body: JSON.stringify(cfg) })
    .then(r => r.json()).then(() => {
      const s = document.getElementById("alerts_saved");
      if (s) { s.textContent = "saved"; setTimeout(() => { s.textContent = ""; }, 1500); }
      updateAlertState(cfg);
    });
}
function testAlerts() {
  fetch("/api/alerts/test", { method: "POST" }).then(r => r.json()).then(d => {
    const s = document.getElementById("alerts_saved");
    if (s) { s.textContent = d.ok ? "test sent ✓" : (d.error || "failed"); setTimeout(() => { s.textContent = ""; }, 3500); }
  });
}
const _alertsPanel = document.getElementById("alerts_panel");
if (_alertsPanel) _alertsPanel.addEventListener("toggle", function () {
  if (this.open && !alertsLoaded) { alertsLoaded = true; loadAlerts(); }
});
loadAlerts();  // populate the summary state on load

// ============== Log Sync (manual QRZ + LoTW buttons) ==============
function fmtAgo(epoch, now){
  if(!epoch) return "never synced";
  const s = Math.max(0, now - epoch);
  if(s < 90) return "synced just now";
  if(s < 5400) return "synced " + Math.round(s/60) + "m ago";
  if(s < 172800) return "synced " + Math.round(s/3600) + "h ago";
  return "synced " + Math.round(s/86400) + "d ago";
}
async function refreshSyncStatus(){
  try{
    const d = await (await fetch("/api/sync/status", {cache:"no-store"})).json();
    const q=document.getElementById("sync_qrz_status"), l=document.getElementById("sync_lotw_status");
    if(q && !q.dataset.busy) q.textContent = fmtAgo(d.qrz, d.now);
    if(l && !l.dataset.busy) l.textContent = fmtAgo(d.lotw, d.now);
  }catch(e){}
}
function wireSync(btnId, statusId, url){
  const btn=document.getElementById(btnId), st=document.getElementById(statusId);
  if(!btn) return;
  btn.addEventListener("click", async ()=>{
    btn.disabled=true; st.dataset.busy="1"; st.className="sync-status"; st.textContent="syncing…";
    try{
      const d = await (await fetch(url,{method:"POST"})).json();
      st.className = "sync-status " + (d.ok ? "ok" : "err");
      st.textContent = (d.ok ? "✓ " : "✗ ") + (d.message || "");
      if(d.ok){ refresh(); fetchScores(); }
    }catch(e){
      st.className="sync-status err"; st.textContent="✗ " + e.message;
    }finally{
      btn.disabled=false; delete st.dataset.busy;
      setTimeout(refreshSyncStatus, 4000);
    }
  });
}
wireSync("sync_qrz","sync_qrz_status","/api/sync/qrz");
wireSync("sync_lotw","sync_lotw_status","/api/sync/lotw");
refreshSyncStatus();
setInterval(refreshSyncStatus, 60000);

// ============== Log search tab ==============
let _logSearchTimer = null;
let _logOffset = 0;
let _logTotal = 0;
let _logLastFetched = false;

function fmtQsoTime(date, time) {
  // ADIF date YYYYMMDD, time HHMM[SS]. Render as YYYY-MM-DD HH:MM.
  if (!date || date.length < 8) return date || "";
  const d = `${date.substr(0,4)}-${date.substr(4,2)}-${date.substr(6,2)}`;
  const t = (time && time.length >= 4) ? ` ${time.substr(0,2)}:${time.substr(2,2)}` : "";
  return d + t;
}
function fmtQslMethod(q) {
  const parts = [];
  if (q.lotw) parts.push("L");
  if (q.eqsl) parts.push("e");
  if (q.paper && !q.lotw && !q.eqsl) parts.push("Q");
  return parts.join("") || "—";
}

function buildLogQuery() {
  const limit = parseInt(document.getElementById("lf_pagesize").value, 10) || 100;
  const params = new URLSearchParams();
  const call = document.getElementById("lf_call").value.trim();
  const band = document.getElementById("lf_band").value;
  const mode = document.getElementById("lf_mode").value;
  const dxcc = document.getElementById("lf_dxcc").value.trim();
  const grid = document.getElementById("lf_grid").value.trim();
  if (call) params.set("call", call);
  if (band) params.set("band", band);
  if (mode) params.set("mode", mode);
  if (dxcc) params.set("dxcc", dxcc);
  if (grid) params.set("grid", grid);
  if (document.getElementById("lf_confirmed").checked) params.set("confirmed", "1");
  params.set("offset", String(_logOffset));
  params.set("limit", String(limit));
  return { qs: params.toString(), limit };
}

function renderLogSearch(j) {
  const meta = document.getElementById("log_search_meta");
  const out = document.getElementById("log_search_results");
  const pageinfo = document.getElementById("lf_pageinfo");
  if (!j || j.error) {
    meta.textContent = (j && j.error) || "search unavailable";
    out.innerHTML = "";
    pageinfo.textContent = "—";
    return;
  }
  _logTotal = j.count;
  const limit = j.limit || 100;
  const totalPages = Math.max(1, Math.ceil(j.count / limit));
  const curPage = Math.floor(j.offset / limit) + 1;
  const start = j.count === 0 ? 0 : j.offset + 1;
  const end = Math.min(j.offset + j.returned, j.count);
  meta.textContent = j.count === 0 ? "no QSOs match" : `${start.toLocaleString()}–${end.toLocaleString()} of ${j.count.toLocaleString()}`;
  pageinfo.textContent = `page ${curPage} / ${totalPages}`;
  document.getElementById("lf_first").disabled = curPage === 1;
  document.getElementById("lf_prev").disabled = curPage === 1;
  document.getElementById("lf_next").disabled = curPage >= totalPages;
  document.getElementById("lf_last").disabled = curPage >= totalPages;

  if (!j.qsos.length) { out.innerHTML = `<div class="empty">no matches</div>`; return; }
  let rows;
  if (j.confirmed_mode) {
    rows = [`<table><tr>
      <th>Confirmed</th><th>Call</th><th>Band</th><th>Mode</th>
      <th>Country</th><th>Grid</th><th>State</th><th>QSO Date</th><th>What it gave you</th>
    </tr>`];
    for (const q of j.qsos) {
      const badges = [];
      if (q.new_dxcc) badges.push(`<span class="conf-new nd">NEW ENTITY</span>`);
      else if (q.new_band) badges.push(`<span class="conf-new nb">new band-slot</span>`);
      if (q.new_grid) badges.push(`<span class="conf-new ng">new grid</span>`);
      rows.push(`<tr>
        <td class="conf-date">${q.confirm_date || ""}</td>
        <td class="q-call">${q.call}</td>
        <td class="band">${q.band}</td>
        <td class="mode">${q.mode}</td>
        <td>${q.country}</td>
        <td class="grid">${q.grid || ""}</td>
        <td>${q.state || ""}</td>
        <td>${fmtQsoTime(q.qso_date, "")}</td>
        <td>${badges.join(" ") || "&mdash;"}</td>
      </tr>`);
    }
  } else {
    rows = [`<table><tr>
      <th>Date UTC</th><th>Call</th><th>Band</th><th>Mode</th><th>Freq</th>
      <th>Country</th><th>Grid</th><th>State</th><th>Zone</th><th>QSL</th>
    </tr>`];
    for (const q of j.qsos) {
      const qsl = fmtQslMethod(q);
      const cls = q.lotw ? "lotw" : (q.confirmed ? "" : "unconf");
      rows.push(`<tr>
        <td>${fmtQsoTime(q.qso_date, q.time_on)}</td>
        <td class="q-call">${q.call}</td>
        <td class="band">${q.band}</td>
        <td class="mode">${q.mode}</td>
        <td class="freq">${q.freq || ""}</td>
        <td>${q.country}</td>
        <td class="grid">${q.grid || ""}</td>
        <td>${q.state || ""}</td>
        <td>${q.cqz || ""}</td>
        <td class="q-conf ${cls}">${qsl}</td>
      </tr>`);
    }
  }
  rows.push(`</table>`);
  out.innerHTML = rows.join("");
}

function fetchLog() {
  const { qs } = buildLogQuery();
  fetch("/api/log/search?" + qs)
    .then(r => r.json())
    .then(j => { _logLastFetched = true; renderLogSearch(j); })
    .catch(e => console.error("log search failed:", e));
}

function debouncedFetchLog() {
  clearTimeout(_logSearchTimer);
  _logSearchTimer = setTimeout(() => { _logOffset = 0; fetchLog(); }, 200);
}

// Wire all filter inputs
for (const id of ["lf_call","lf_dxcc","lf_grid"]) {
  document.getElementById(id).addEventListener("input", debouncedFetchLog);
}
for (const id of ["lf_band","lf_mode","lf_pagesize","lf_confirmed"]) {
  document.getElementById(id).addEventListener("change", () => { _logOffset = 0; fetchLog(); });
}
document.getElementById("lf_clear").addEventListener("click", () => {
  for (const id of ["lf_call","lf_dxcc","lf_grid"]) document.getElementById(id).value = "";
  for (const id of ["lf_band","lf_mode"]) document.getElementById(id).value = "";
  _logOffset = 0; fetchLog();
});

// Auto-refresh the log so newly-logged QSOs surface — it otherwise fetched only
// on load / filter change and never re-polled, so the view sat stale. Refresh
// only when the log tab is actually visible and has been opened at least once;
// re-running fetchLog() preserves the current filters and page.
setInterval(() => {
  const out = document.getElementById("log_search_results");
  if (_logLastFetched && out && out.offsetParent !== null) fetchLog();
}, 15000);

// Pagination buttons
document.getElementById("lf_first").addEventListener("click", () => { _logOffset = 0; fetchLog(); });
document.getElementById("lf_prev").addEventListener("click", () => {
  const limit = parseInt(document.getElementById("lf_pagesize").value, 10) || 100;
  _logOffset = Math.max(0, _logOffset - limit);
  fetchLog();
});
document.getElementById("lf_next").addEventListener("click", () => {
  const limit = parseInt(document.getElementById("lf_pagesize").value, 10) || 100;
  if (_logOffset + limit < _logTotal) { _logOffset += limit; fetchLog(); }
});
document.getElementById("lf_last").addEventListener("click", () => {
  const limit = parseInt(document.getElementById("lf_pagesize").value, 10) || 100;
  _logOffset = Math.max(0, Math.floor((_logTotal - 1) / limit) * limit);
  fetchLog();
});

// Lazy-load: fetch the whole-log view the first time the Log tab opens.
function maybeLoadLog() {
  if (!_logLastFetched) fetchLog();
}
for (const btn of document.querySelectorAll(".view-tabs button")) {
  if (btn.dataset.view === "log") btn.addEventListener("click", maybeLoadLog);
}

// Right-click any spot row → switch to Log tab and search that call
document.addEventListener("contextmenu", (ev) => {
  const row = ev.target.closest("tr.clickable");
  if (!row) return;
  const callCell = row.querySelector("td.dx");
  if (!callCell) return;
  ev.preventDefault();
  const call = callCell.textContent.trim();
  switchView("log");
  // Clear other filters so the call jump is unambiguous
  for (const id of ["lf_band","lf_mode","lf_dxcc","lf_grid"]) document.getElementById(id).value = "";
  const inp = document.getElementById("lf_call");
  inp.value = call;
  _logOffset = 0;
  fetchLog();
  inp.focus();
});
</script>
</body></html>
"""


# ---------------- HTTP ----------------
# ---------------- Manual log-sync helpers (QRZ logbook + LoTW) ----------------
def _do_lotw_fetch_once():
    """Run one incremental LoTW pull. Returns (ok: bool, n_appended: int, msg).
    Shared by the periodic loop and the manual /api/sync/lotw endpoint."""
    try:
        user, pw = lotw_fetch.load_creds()
        cursor_ms = lotw_fetch.load_cursor_ms()
        qslsince = lotw_fetch.cursor_to_lotw_string(cursor_ms)
        url = lotw_fetch.build_url(user, pw, qslsince, mode="fetch")
        body = lotw_fetch.fetch(url)
        if lotw_fetch.is_password_incorrect(body):
            return (False, 0, "LoTW auth rejected — check credentials")
        n = lotw_fetch.append_adif(body)
        if n > 0:
            max_ms = lotw_fetch.find_max_rxqsl_ms(body)
            if max_ms > 0:
                lotw_fetch.save_cursor_ms(max_ms + 1000)
        return (True, n, f"{n} new confirmation(s)")
    except Exception as e:
        return (False, 0, f"LoTW fetch failed: {e}")


def _do_qrz_fetch_once():
    """Pull the full QRZ logbook into qrz_logbook.json by running the standalone
    fetcher as a subprocess (it owns the exact file format). Returns (ok, n, msg)."""
    import subprocess
    import sys as _sys
    script = str(Path(__file__).parent / "qrz_logbook_fetch.py")
    try:
        r = subprocess.run([_sys.executable, script],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip().splitlines()
            return (False, 0, "QRZ fetch failed: " + (err[-1] if err else "unknown error"))
        d = json.loads(LOGBOOK_PATH.read_text())
        n = d.get("meta", {}).get("qso_count") or len(d.get("qsos", []))
        return (True, n, f"{n:,} QSOs")
    except Exception as e:
        return (False, 0, f"QRZ fetch failed: {e}")


def _sync_reload_after_fetch():
    """After a manual fetch updates a source file, recompute worked-state and
    refresh the cached spot pills so the UI reflects the new data immediately."""
    if _worked:
        _worked.force_reload()
    _refresh_cache_worked_status()


def _sync_status() -> dict:
    """Last-synced mtimes (epoch secs) for the two log sources, for the UI."""
    lotw_path = LOGBOOK_PATH.parent / "lotw_qsl.adi"
    def mt(p):
        try:
            return p.stat().st_mtime
        except Exception:
            return None
    return {"now": time.time(), "qrz": mt(LOGBOOK_PATH), "lotw": mt(lotw_path)}


# ==================== Rotator control (Hamlib rotctld proxy) ====================
# Tiny net-rotctl client. Read position = "p\n" -> "az\nel\n"; go-to =
# "P <az> <el>\n" -> "RPRT 0"; stop = "S\n". Azimuth only (el forced 0); the
# HD-73 build reports a phantom elevation we ignore. Each call is a short-lived
# connection — rotctld is built for exactly this poll/command pattern.
_ROTOR_LOCK = threading.Lock()
_rotor_target = {"az": None, "ts": 0.0}   # last commanded heading (drives the "moving?" hint)


def _rotctld(cmd: str, timeout: float = 4.0) -> str:
    with socket.create_connection((ROTCTLD_HOST, ROTCTLD_PORT), timeout) as s:
        s.settimeout(timeout)
        s.sendall((cmd + "\n").encode())
        time.sleep(0.15)
        return s.recv(256).decode(errors="replace")


def _raw_to_true(raw: float) -> float:
    """Controller raw azimuth -> true bearing (applies the north-calibration offset)."""
    return (raw - ROTOR_NORTH_RAW) % 360.0


def _true_to_raw(true_az: float) -> float:
    """True bearing -> the controller raw azimuth to command."""
    return (true_az + ROTOR_NORTH_RAW) % 360.0


def _rotor_status() -> dict:
    """Current TRUE-bearing azimuth + whether it's still slewing toward the last target.
    _rotor_target stores the commanded RAW az; we convert both ends to true for display."""
    try:
        raw = float(_rotctld("p").strip().split("\n")[0])
    except Exception as e:
        return {"ok": False, "error": str(e), "az": None}
    with _ROTOR_LOCK:
        tgt_raw = _rotor_target.get("az")
    moving = bool(tgt_raw is not None and abs(((raw - tgt_raw + 180) % 360) - 180) > 3)
    tgt_true = round(_raw_to_true(tgt_raw), 1) if tgt_raw is not None else None
    return {"ok": True, "az": round(_raw_to_true(raw), 1), "az_raw": round(raw, 1),
            "target": tgt_true, "moving": moving}


def _rotor_goto(az) -> dict:
    # `az` arrives as a TRUE bearing (click-to-aim, the degree box, compass buttons).
    try:
        az_true = float(az) % 360.0
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad azimuth"}
    raw = _true_to_raw(az_true)   # -> controller space; the stop/seam logic lives here
    # Mechanical-stop disambiguation, in RAW/controller space. The HD-73's single stop
    # is at raw 180 (post-calibration that points true ~297 / WNW). A command of exactly
    # raw 180 is ambiguous: K3NG resolves it to the CCW extreme, forcing the long way
    # when you're on the other side. With capability=360 the internal range is 180->540,
    # so raw 179 maps to 539 (approach from one side) and 181 to 181 (the other). Nudge
    # 1 deg toward whichever side we're on -> short path. 1 deg is invisible on a 60-deg beam.
    if abs(raw - 180.0) < 0.5:
        try:
            cur = float(_rotctld("p").strip().split("\n")[0])
            raw = 179.0 if cur <= 180.0 else 181.0
        except Exception:
            pass  # can't read position -> just send raw 180 as-is
    try:
        reply = _rotctld(f"P {raw:.1f} 0")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    ok = ("RPRT 0" in reply) or (reply.strip() == "")
    with _ROTOR_LOCK:
        _rotor_target["az"] = round(raw, 1)
        _rotor_target["ts"] = time.time()
    return {"ok": ok, "target": round(_raw_to_true(raw), 1), "reply": reply.strip()}


def _rotor_stop() -> dict:
    try:
        _rotctld("S")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    with _ROTOR_LOCK:
        _rotor_target["az"] = None
    return {"ok": True}


_ROTOR_PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rotor</title>
<style>
  * { box-sizing:border-box; }
  body { margin:0; background:#0a0a0a; color:#ddd; font-family:system-ui,Arial,sans-serif;
         font-variant-numeric:tabular-nums; padding:1.2em 1.4em; -webkit-tap-highlight-color:transparent; }
  h1 { margin:0 0 .1em; font-size:1.5em; letter-spacing:.06em; color:#fff; font-weight:700; }
  .sub { color:#777; font-size:.85em; margin-bottom:1.1em; }
  a.back { color:#3fc7e0; text-decoration:none; }
  .wrap { max-width:380px; margin:0 auto; }
  .read { text-align:center; margin:.2em 0 .6em; }
  .az { font-size:3.6em; font-weight:800; color:#fff; line-height:1; }
  .az .d { font-size:.4em; color:#777; font-weight:600; vertical-align:.7em; }
  .tgt { color:#e0a83c; font-size:.95em; min-height:1.3em; }
  .tgt.moving { color:#3fc7e0; }
  .dialwrap { display:flex; justify-content:center; margin:.3em 0 .6em; }
  svg { width:300px; height:300px; max-width:86vw; }
  .radar-ctl { display:flex; flex-direction:column; gap:.4em; margin:0 0 .6em; }
  .radar-ctl .grp { display:flex; align-items:center; gap:.3em; }
  .radar-ctl .lbl { color:#666; font-size:.7em; text-transform:uppercase; letter-spacing:.05em; width:3.2em; flex:0 0 3.2em; }
  .radar-ctl button { font-size:.82em; font-weight:700; padding:.42em 0; flex:1; }
  .radar-ctl button.on { background:#12303a; border-color:#1d6b80; color:#7fe3f5; }
  .legend { color:#5a5a5a; font-size:.68em; text-align:center; margin:0 0 1em; line-height:1.6; }
  .legend b { color:#ff5b5b; } .legend i { color:#3fc7e0; font-style:normal; } .legend .lg-rw { color:#ffd24a; }
  .compass { display:grid; grid-template-columns:repeat(3,1fr); gap:.5em; margin-bottom:.9em; }
  button { font-family:inherit; font-size:1.05em; font-weight:700; color:#ddd; background:#1a1a1a;
           border:1px solid #2a2a2a; border-radius:7px; padding:.85em 0; cursor:pointer; }
  button:hover { background:#242424; border-color:#3a3a3a; }
  button:active { background:#2f2f2f; }
  .compass .c { color:#444; background:transparent; border:none; cursor:default; }
  .compass .deg { display:block; font-size:.6em; font-weight:600; color:#777; margin-top:.16em; letter-spacing:.04em; }
  .gear { color:#666; cursor:pointer; user-select:none; }
  .gear:hover { color:#3fc7e0; }
  .gear.on { color:#e0a83c; }
  .gobar { display:flex; gap:.5em; margin-bottom:.9em; }
  .gobar input { flex:1; font-size:1.15em; font-family:inherit; background:#141414; color:#fff;
                 border:1px solid #2a2a2a; border-radius:7px; padding:.6em .7em; text-align:center; }
  .gobar button { flex:0 0 4.5em; }
  .row2 { display:grid; grid-template-columns:1fr 1fr; gap:.5em; }
  .south { background:#241c10; border-color:#4a3a1a; color:#e0a83c; }
  .stop { background:#2a1414; border-color:#5a2020; color:#ff6b6b; }
  .stop:hover { background:#3a1a1a; }
  .err { color:#ff6b6b; font-size:.8em; min-height:1.1em; margin-top:.7em; text-align:center; }
</style></head>
<body>
<div class="wrap">
  <h1>ROTOR</h1>
  <div class="sub"><a class="back" href="/">&larr; spots</a> &middot; <span id="southnote">HD-73 &middot; south stop @ 180&deg; (crossing south = long way)</span> &middot; <span class="gear" id="gear" title="Rotator type">&#9881;</span></div>
  <div class="read">
    <div class="az"><span id="az">--</span><span class="d">&deg;</span></div>
    <div class="tgt" id="tgt">&nbsp;</div>
  </div>
  <div class="dialwrap"><svg viewBox="0 0 200 200">
    <circle cx="100" cy="100" r="92" fill="#0b0b0b" stroke="#222" stroke-width="2"/>
    <g id="rings"></g>
    <path id="beam" fill="rgba(63,199,224,0.08)" stroke="none"></path>
    <g id="dots"></g>
    <g fill="#5a5a5a" font-size="12" font-family="system-ui" text-anchor="middle">
      <text x="100" y="23">N</text><text x="183" y="105">E</text>
      <text x="100" y="191">S</text><text x="17" y="105">W</text></g>
    <line id="needle" x1="100" y1="100" x2="100" y2="16" stroke="#3fc7e0" stroke-width="2.5" stroke-linecap="round"/>
    <circle cx="100" cy="100" r="4" fill="#3fc7e0"/>
  </svg></div>
  <div class="radar-ctl">
    <div class="grp"><span class="lbl">range</span>
      <button data-rng="1500" class="on">1.5k</button><button data-rng="3000">3k</button>
      <button data-rng="6000">6k</button><button data-rng="12000">12k</button></div>
    <div class="grp"><span class="lbl">band</span>
      <button data-bnd="6m" class="on">6 m</button><button data-bnd="all">all</button></div>
    <div class="grp"><span class="lbl">view</span>
      <button data-view="all">all</button><button data-view="mine">mine</button>
      <button data-view="local" class="on">local</button><button data-view="want">wanted</button></div>
    <div class="grp"><span class="lbl">local &#8804;</span>
      <button data-loc="100">100</button><button data-loc="250" class="on">250</button>
      <button data-loc="500">500</button><span class="lbl" style="width:auto;flex:0 0 auto">mi</span></div>
  </div>
  <div class="legend"><b>&#9679; needed</b> &middot; <span class="lg-rw">&#9679; re-work</span> &middot; <i>&#9679; heard</i> &middot; size = pile-up &middot; brightness = SNR &middot; <span style="color:#888">&#9650; on rim = beyond range</span> &middot; tap a dot to aim</div>
  <div class="compass" id="compass"></div>
  <div class="gobar">
    <input id="deg" type="number" min="0" max="360" placeholder="212" inputmode="numeric">
    <button id="go">GO</button>
  </div>
  <button class="stop" id="stop" style="width:100%">STOP</button>
  <div class="err" id="err">&nbsp;</div>
</div>
<script>
const $=s=>document.querySelector(s);
const SVGNS="http://www.w3.org/2000/svg";
let maxRange=1500, bandFilter="6m", radarPts=[], viewMode="local", localR=250;
function el(tag,a){ const e=document.createElementNS(SVGNS,tag); for(const k in a) e.setAttribute(k,a[k]); return e; }
function polar(az,r){ const a=az*Math.PI/180; return [100+r*Math.sin(a), 100-r*Math.cos(a)]; }
function setNeedle(az){
  const [x,y]=polar(az,86); const n=$("#needle"); n.setAttribute("x2",x.toFixed(1)); n.setAttribute("y2",y.toFixed(1));
  const bw=23, [x1,y1]=polar(az-bw,92), [x2,y2]=polar(az+bw,92);
  $("#beam").setAttribute("d","M100,100 L"+x1.toFixed(1)+","+y1.toFixed(1)+" A92,92 0 0 1 "+x2.toFixed(1)+","+y2.toFixed(1)+" Z");
}
function drawRings(){
  const g=$("#rings"); g.innerHTML="";
  [0.25,0.5,0.75,1.0].forEach(f=>{
    g.appendChild(el("circle",{cx:100,cy:100,r:(92*f).toFixed(1),fill:"none",stroke:"#1c1c1c","stroke-width":"1"}));
    if(f===0.5||f===1.0){ const t=el("text",{x:"103",y:(100-92*f+3.4).toFixed(1),fill:"#444","font-size":"7","font-family":"system-ui"});
      t.textContent=Math.round(maxRange*f); g.appendChild(t); }
  });
}
function draw(){
  drawRings();
  const dots=$("#dots"); dots.innerHTML="";
  const angBin=6, radBin=92/12, bins=new Map();
  for(const p of radarPts){
    if(p.az==null) continue;
    if(bandFilter==="6m" && p.band!=="6m") continue;
    if(viewMode==="mine" && !p.mine) continue;
    if(viewMode==="want" && !p.need && !p.rework) continue;   // re-works belong in "want" too
    if(viewMode==="local" && !(p.mine || (p.sdist!=null && p.sdist<=localR))) continue;
    const raw=(p.dist||0)/maxRange, beyond=raw>1, r=Math.min(raw,1)*92;
    // beyond-range get their own bin namespace so they don't merge with real rim dots
    const key=(beyond?"B":"")+Math.round(p.az/angBin)+"_"+Math.round(r/radBin);
    let b=bins.get(key); if(!b){ b={n:0,az:0,r:0,snr:0,ns:0,dist:0,need:false,rework:null,beyond:beyond,call:p.call}; bins.set(key,b); }
    b.n++; b.az+=p.az; b.r+=r; b.dist+=(p.dist||0); if(p.snr!=null){ b.snr+=p.snr; b.ns++; } if(p.need) b.need=true; if(p.rework && !b.rework) b.rework=p.rework;
  }
  bins.forEach(b=>{
    const az=b.az/b.n, r=b.r/b.n, avgd=Math.round(b.dist/b.n);
    const avg=b.ns? b.snr/b.ns : null;
    const op=(avg==null)?0.55:Math.max(0.3,Math.min(1,(avg+25)/45));
    // red = brand-new need; gold = FFMA re-work (worked-but-unconfirmed -> go confirm it); cyan = just heard
    const col=b.need?"#ff3b3b":(b.rework?"#ffd24a":"#3fc7e0");
    const ol=b.need?"#ff8a8a":(b.rework?"#ffe9a8":null);
    const aim=((Math.round(az)%360)+360)%360;
    let node;
    if(b.beyond){
      // pinned to the outer ring as an outward-pointing chevron: action beyond the
      // current scale, on this bearing — bump the range to see it placed properly.
      const [ax,ay]=polar(az,91), [lx,ly]=polar(az-3.6,83), [rx,ry]=polar(az+3.6,83);
      node=el("path",{d:"M"+ax.toFixed(1)+","+ay.toFixed(1)+" L"+lx.toFixed(1)+","+ly.toFixed(1)+" L"+rx.toFixed(1)+","+ry.toFixed(1)+" Z",
        fill:col,"fill-opacity":Math.max(op,0.6).toFixed(2)});
      if(ol){ node.setAttribute("stroke",ol); node.setAttribute("stroke-width","0.6"); }
    } else {
      const [x,y]=polar(az,r);
      const rad=Math.min(7.5, 2.3+Math.log2(b.n+1)*1.5);
      node=el("circle",{cx:x.toFixed(1),cy:y.toFixed(1),r:rad.toFixed(1),fill:col,"fill-opacity":op.toFixed(2)});
      if(ol){ node.setAttribute("stroke",ol); node.setAttribute("stroke-width","0.7"); }
    }
    node.style.cursor="pointer";
    node.addEventListener("click",()=>go(aim));
    const ti=el("title",{});
    ti.textContent=(b.n>1?b.n+" sigs":(b.call||"?"))+" @ "+aim+"\\u00b0 \\u2022 "+avgd+" mi"+(b.beyond?" (beyond scale)":"")+(b.need?" \\u2022 NEEDED":"")+(b.rework?" \\u2022 RE-WORK("+b.rework+")":"");
    node.appendChild(ti);
    dots.appendChild(node);
  });
}
function setRange(v,btn){ maxRange=v; document.querySelectorAll("[data-rng]").forEach(b=>b.classList.toggle("on",b===btn)); draw(); }
function setBand(v,btn){ bandFilter=v; document.querySelectorAll("[data-bnd]").forEach(b=>b.classList.toggle("on",b===btn));
  if(v==="all" && maxRange<6000){ const t=document.querySelector('[data-rng="6000"]'); if(t) setRange(6000,t); } draw(); }
function setView(v,btn){ viewMode=v; document.querySelectorAll("[data-view]").forEach(b=>b.classList.toggle("on",b===btn)); draw(); }
function setLoc(v,btn){ localR=v; document.querySelectorAll("[data-loc]").forEach(b=>b.classList.toggle("on",b===btn)); if(viewMode==="local") draw(); }
async function pollRadar(){ try{ const r=await fetch("/api/radar",{cache:"no-store"}); const d=await r.json(); radarPts=d.pts||[]; draw(); }catch(e){} }
function render(d){
  if(!d || d.ok===false){ $("#err").textContent=(d&&d.error)?("rotor offline: "+d.error):"rotor offline"; return; }
  $("#err").textContent="";
  if(d.az!=null){ $("#az").textContent=Math.round(d.az); setNeedle(d.az); }
  const t=$("#tgt");
  if(d.target!=null && d.moving){ t.textContent="\\u2192 "+Math.round(d.target)+"\\u00b0"; t.className="tgt moving"; }
  else if(d.target!=null){ t.textContent="at "+Math.round(d.target)+"\\u00b0"; t.className="tgt"; }
  else { t.innerHTML="&nbsp;"; t.className="tgt"; }
}
async function poll(){ try{ const r=await fetch("/api/rotor"); render(await r.json()); }catch(e){} }
async function cmd(body){ try{
  const r=await fetch("/api/rotor",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const d=await r.json(); if(d.ok===false) $("#err").textContent=d.error||"command failed"; poll();
}catch(e){ $("#err").textContent=String(e); } }
function go(az){ cmd({op:"goto", az:az}); }
// Quick-aim buttons: default 8-point compass, or a 12-button 30-deg preset grid for
// TV-antenna rotators (RCA VH226E etc.) that only stop at fixed presets. Toggle via the
// gear; the choice persists in localStorage. Grayline just sends the true bearing — any
// 30-deg snapping is the rotator bridge's job (see docs/rotator-tv-ir-control.md).
const COMPASS8=[{az:315,l:'NW'},{az:0,l:'N'},{az:45,l:'NE'},{az:270,l:'W'},{c:1},{az:90,l:'E'},{az:225,l:'SW'},{az:180,l:'S'},{az:135,l:'SE'}];
const TV30=[{az:0,l:'N'},{az:30,l:'NNE'},{az:60,l:'ENE'},{az:90,l:'E'},{az:120,l:'ESE'},{az:150,l:'SSE'},{az:180,l:'S'},{az:210,l:'SSW'},{az:240,l:'WSW'},{az:270,l:'W'},{az:300,l:'WNW'},{az:330,l:'NNW'}];
function rotorType(){ try{ return localStorage.getItem('grayline_rotor_type')||'compass8'; }catch(e){ return 'compass8'; } }
function renderCompass(){
  const tv=rotorType()==='tv30', set=tv?TV30:COMPASS8;
  $("#compass").innerHTML=set.map(b=> b.c
    ? '<button class="c">&middot;</button>'
    : '<button data-az="'+b.az+'">'+b.l+(tv?'<span class="deg">'+String(b.az).padStart(3,'0')+'&deg;</span>':'')+'</button>'
  ).join('');
  $("#compass").querySelectorAll("[data-az]").forEach(b=>b.addEventListener("click",()=>go(parseFloat(b.dataset.az))));
  const g=$("#gear"); if(g){ g.classList.toggle("on",tv);
    g.title="Rotator type: "+(tv?"TV rotator, 30\\u00b0 presets \\u2014 click for continuous":"continuous \\u2014 click for TV rotator (30\\u00b0 presets)"); }
  const sn=$("#southnote"); if(sn) sn.style.display=tv?"none":"";
}
$("#gear").addEventListener("click",()=>{ try{ localStorage.setItem('grayline_rotor_type', rotorType()==='tv30'?'compass8':'tv30'); }catch(e){} renderCompass(); });
renderCompass();
$("#go").addEventListener("click",()=>{ const v=parseFloat($("#deg").value); if(!isNaN(v)) go(((v%360)+360)%360); });
$("#deg").addEventListener("keydown",e=>{ if(e.key==="Enter") $("#go").click(); });
$("#stop").addEventListener("click",()=>cmd({op:"stop"}));
document.querySelectorAll("[data-rng]").forEach(b=>b.addEventListener("click",()=>setRange(parseFloat(b.dataset.rng),b)));
document.querySelectorAll("[data-bnd]").forEach(b=>b.addEventListener("click",()=>setBand(b.dataset.bnd,b)));
document.querySelectorAll("[data-view]").forEach(b=>b.addEventListener("click",()=>setView(b.dataset.view,b)));
document.querySelectorAll("[data-loc]").forEach(b=>b.addEventListener("click",()=>setLoc(parseFloat(b.dataset.loc),b)));
poll(); setInterval(poll, 1500);
draw(); pollRadar(); setInterval(pollRadar, 5000);
</script>
</body></html>"""


_PEERS_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Peer Activity</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{background:#0b0f14;color:#cdd6e0;font:14px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:12px}
 h1{font-size:15px;color:#8fb7ff;margin:0 0 4px;font-weight:600}
 .sub{color:#5f7085;font-size:12px;margin:0 0 12px}
 .peer{background:#141b24;border:1px solid #1f2b38;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;align-items:center;gap:12px}
 .call{font-weight:700;font-size:16px;color:#e6edf5;min-width:82px}
 .act{flex:1}
 .to{color:#7ee0a8;font-weight:600}
 .cq{color:#ffd27e;font-weight:600}
 .exch{color:#9fb2c8}
 .meta{color:#5f7085;font-size:12px;margin-top:2px}
 .idle{color:#5f7085;font-style:italic}
 .stale{opacity:.45}
 .dot{width:9px;height:9px;border-radius:50%;background:#3a4a5a;flex:0 0 auto}
 .live .dot{background:#39d98a;box-shadow:0 0 6px #39d98a}
 .add{display:flex;gap:6px;margin:0 0 12px}
 .add input{background:#0e141b;border:1px solid #26333f;border-radius:6px;color:#e6edf5;padding:7px 10px;font:14px inherit;text-transform:uppercase;width:150px}
 .add button{background:#1c3a2a;border:1px solid #2f5a41;border-radius:6px;color:#8ff0be;padding:7px 14px;cursor:pointer;font:600 14px inherit}
 .add button:hover{background:#245537}
 .rm{color:#5f7085;cursor:pointer;padding:0 4px;font-size:17px;flex:0 0 auto}
 .rm:hover{color:#ff7e7e}
</style></head>
<body>
<h1>&#128225; Peer Activity</h1>
<div class="sub">what your crew is working &mdash; from your own decodes, no tuning to their freq</div>
<div class="add"><input id="addcall" placeholder="add a call" maxlength="12"
  onkeydown="if(event.key==='Enter')addPeer()"><button onclick="addPeer()">+ add</button></div>
<div id="list"><div class="idle">loading&hellip;</div></div>
<script>
function fmtAge(a){ if(a==null) return "not heard"; if(a<60) return a+"s ago"; return Math.floor(a/60)+"m ago"; }
async function post(op, call){
  try{ await fetch("/api/peers",{method:"POST",headers:{"Content-Type":"application/json"},
       body:JSON.stringify({op:op,call:call})}); }catch(e){}
  tick();
}
function addPeer(){ var i=document.getElementById("addcall"); var c=(i.value||"").trim().toUpperCase();
  if(c){ i.value=""; post("add",c); } }
function rmPeer(c){ if(c) post("remove",c); }
async function tick(){
  try{
    const r = await fetch("/api/peers",{cache:"no-store"});
    const d = await r.json();
    const el = document.getElementById("list");
    if(!d.peers.length){ el.innerHTML='<div class="idle">No peers yet &mdash; add a call above.</div>'; return; }
    el.innerHTML = d.peers.map(function(p){
      var rm = '<span class="rm" title="remove" data-call="'+p.peer+'">&times;</span>';
      if(p.age==null) return '<div class="peer"><span class="dot"></span><span class="call">'+p.peer+'</span><span class="act idle">not heard yet</span>'+rm+'</div>';
      var live = p.age<180, stale = p.age>=180 ? "stale" : "";
      var who = (p.working==="CQ"||p.working==="QRZ")
        ? '<span class="cq">calling '+p.working+'</span>'
        : 'working <span class="to">'+p.working+'</span> <span class="exch">'+(p.exchange||"")+'</span>';
      var meta = [ (p.freq_khz?p.freq_khz+" kHz":""), (p.band||""), (p.mode||""),
                   (p.snr!=null?p.snr+" dB":""), fmtAge(p.age) ].filter(Boolean).join(" \\u00b7 ");
      return '<div class="peer '+(live?"live":"")+' '+stale+'"><span class="dot"></span>'
           + '<span class="call">'+p.peer+'</span>'
           + '<span class="act">'+who+'<div class="meta">'+meta+'</div></span>'+rm+'</div>';
    }).join("");
  }catch(e){}
}
document.getElementById("list").addEventListener("click", function(e){
  if(e.target.classList.contains("rm")) rmPeer(e.target.getAttribute("data-call"));
});
tick(); setInterval(tick, 4000);
</script></body></html>"""


_FFMA_MAP_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>FFMA Grid Map</title>
<style>
  body{background:#0b0b0b;color:#ccc;font-family:system-ui,-apple-system,sans-serif;margin:0;padding:10px}
  h1{font-size:1.1em;margin:0 0 3px}
  a{color:#3fc7e0;text-decoration:none} a:hover{text-decoration:underline}
  #wrap{max-width:1040px;margin:0 auto}
  #counts{color:#888;font-size:0.88em;margin-bottom:8px}
  #counts b{color:#eee;font-variant-numeric:tabular-nums}
  svg{width:100%;height:auto;background:#0e0e0e;border:1px solid #1c1c1c;border-radius:5px}
  rect.cell{stroke:#0b0b0b;stroke-width:0.5;cursor:default}
  rect.cell:hover{stroke:#fff;stroke-width:1}
  .legend{display:flex;gap:16px;flex-wrap:wrap;font-size:0.85em;margin:8px 0;color:#aaa}
  .legend span{display:inline-flex;align-items:center;gap:5px}
  .sw{width:13px;height:13px;border-radius:2px;display:inline-block}
  .foot{color:#777;font-size:0.82em;margin-top:8px}
  #tip{position:fixed;pointer-events:none;background:#000;border:1px solid #444;padding:5px 8px;border-radius:4px;font-size:0.82em;display:none;z-index:9;white-space:nowrap}
  #tip b{color:#fff}
  .viewtoggle{margin:8px 0;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
  .vt{background:#1a1a1a;color:#bbb;border:1px solid #2a2a2a;border-radius:4px;padding:4px 11px;cursor:pointer;font-size:0.85em}
  .vt.active{background:#22343d;color:#fff;border-color:#3fc7e0}
  .vt:hover{border-color:#3fc7e0}
  #matrix{display:grid;grid-template-columns:repeat(4,1fr);gap:13px}
  .fieldblk{border:1px solid #1c1c1c;border-radius:5px;padding:6px 7px;background:#0e0e0e}
  .fieldttl{font-size:0.86em;font-weight:700;color:#e8e8e8;margin-bottom:4px;letter-spacing:0.03em}
  .fieldttl small{color:#7a7a7a;font-weight:400;letter-spacing:0}
  .fieldttl .nd{color:#e2705f;font-weight:700}
  .fgrid{display:grid;grid-template-columns:repeat(10,1fr);gap:2px}
  .fcell{aspect-ratio:1;display:flex;align-items:center;justify-content:center;font-size:0.56em;border-radius:2px;background:#141414;color:#2f2f2f;user-select:none}
  .fcell.ffma{font-weight:700}
  .fcell.ffma:hover{outline:1px solid #fff}
  .fcell.dim{opacity:0.16}
  @media(max-width:760px){ #matrix{grid-template-columns:repeat(2,1fr)} }
</style></head>
<body><div id="wrap">
  <h1>FFMA &mdash; 488 Grid Map</h1>
  <div id="counts">loading&hellip;</div>
  <div class="legend">
    <span><i class="sw" style="background:#2ecc71"></i>confirmed (LoTW)</span>
    <span><i class="sw" style="background:#f1c40f"></i>worked, pending</span>
    <span><i class="sw" style="background:hsl(0,60%,30%)"></i>needed</span>
    <span style="color:#888">brighter red = rarer &middot; hover a cell for detail</span>
  </div>
  <div class="viewtoggle">
    <button id="btnMap" class="vt active">Geographic Map</button>
    <button id="btnMatrix" class="vt">Field Matrix</button>
    <label id="ndWrap" style="display:none;margin-left:10px;font-size:0.85em;color:#bbb"><input type="checkbox" id="ndOnly"> Unconfirmed only</label>
    <span id="matrixHint" style="display:none;color:#777;font-size:0.8em;margin-left:6px">each field = 100 squares; only the FFMA-eligible ones are colored (north up, east right)</span>
  </div>
  <svg id="map" viewBox="0 0 1000 440" preserveAspectRatio="xMidYMid meet"></svg>
  <div id="matrix" style="display:none"></div>
  <div class="foot"><a href="/">&larr; dashboard</a> &middot; <a href="/rotor">rotor / radar</a> &middot; sourced from your LoTW mirror (the truth &mdash; not QRZ flags). refreshes every 60s.</div>
</div>
<div id="tip"></div>
<script>
const SVGNS="http://www.w3.org/2000/svg";
const map=document.getElementById("map"), tip=document.getElementById("tip"), matrix=document.getElementById("matrix");
const COL={confirmed:"#2ecc71", worked:"#f1c40f"};
function needColor(pct){ var p=Math.min(1,(pct||0)/30); return "hsl(0,60%,"+(27+p*38).toFixed(0)+"%)"; }
var GS=null, VIEW="map";
function showTip(e,g){
  tip.style.display="block"; tip.style.left=(e.clientX+13)+"px"; tip.style.top=(e.clientY+13)+"px";
  const st=g.s==="new"?"NEEDED":(g.s==="worked"?"worked, pending":"CONFIRMED");
  let html="<b>"+g.g+"</b> &mdash; "+st+"<br>"+g.tier+(g.pct?(" &middot; "+g.pct+"% need it"):"");
  if(g.s==="worked" && g.paths && g.paths.length){
    html+="<div style='margin-top:4px;border-top:1px solid #333;padding-top:3px'>";
    for(const p of g.paths){ html+=p.t+" <b>"+p.c+"</b><br>"; }
    html+="<i style='color:#8fce8f'>"+(g.pred||"")+"</i></div>";
  }
  tip.innerHTML=html;
}
function attachTip(el,g){
  el.addEventListener("mousemove",function(e){ showTip(e,g); });
  el.addEventListener("click",function(e){ showTip(e,g); });
  el.addEventListener("mouseleave",function(){ tip.style.display="none"; });
}
function renderMap(gs){
  var loMin=1e9,loMax=-1e9,laMin=1e9,laMax=-1e9;
  for(const g of gs){ loMin=Math.min(loMin,g.lon);loMax=Math.max(loMax,g.lon);laMin=Math.min(laMin,g.lat);laMax=Math.max(laMax,g.lat); }
  loMin-=1;loMax+=1;laMin-=0.5;laMax+=0.5;
  var W=1000,H=440,pad=8;
  var sx=(W-2*pad)/(loMax-loMin), sy=(H-2*pad)/(laMax-laMin);
  map.innerHTML="";
  for(const g of gs){
    const x=pad+((g.lon-1)-loMin)*sx, y=pad+(laMax-(g.lat+0.5))*sy;
    const col=g.s==="new"?needColor(g.pct):(COL[g.s]||"#444");
    const r=document.createElementNS(SVGNS,"rect");
    r.setAttribute("class","cell");
    r.setAttribute("x",x.toFixed(1)); r.setAttribute("y",y.toFixed(1));
    r.setAttribute("width",(2*sx).toFixed(1)); r.setAttribute("height",(1*sy).toFixed(1));
    r.setAttribute("fill",col);
    attachTip(r,g);
    map.appendChild(r);
  }
}
function renderMatrix(gs){
  const nd=document.getElementById("ndOnly").checked;
  const byGrid={}; for(const g of gs) byGrid[g.g.toUpperCase()]=g;
  const fields={}; for(const g of gs){ const f=g.g.slice(0,2).toUpperCase(); (fields[f]=fields[f]||[]).push(g); }
  const colIdx={C:1,D:2,E:3,F:4}, rowIdx={N:1,M:2,L:3};
  matrix.innerHTML="";
  for(const f of Object.keys(fields).sort()){
    const blk=document.createElement("div"); blk.className="fieldblk";
    if(colIdx[f[0]]) blk.style.gridColumn=colIdx[f[0]];
    if(rowIdx[f[1]]) blk.style.gridRow=rowIdx[f[1]];
    const nNeed=fields[f].filter(g=>g.s==="new").length;
    const ttl=document.createElement("div"); ttl.className="fieldttl";
    ttl.innerHTML=f+' <small>'+fields[f].length+' grids &middot; <span class="nd">'+nNeed+' needed</span></small>';
    blk.appendChild(ttl);
    const grid=document.createElement("div"); grid.className="fgrid";
    for(let rd=9; rd>=0; rd--){
      for(let cd=0; cd<=9; cd++){
        const cell=document.createElement("div"); cell.className="fcell";
        const g=byGrid[f+cd+rd];
        if(g){
          cell.classList.add("ffma");
          const isNew=g.s==="new";
          cell.style.background=isNew?needColor(g.pct):(COL[g.s]||"#444");
          cell.style.color=isNew?"#f2e2e0":"#0b0b0b";
          cell.textContent=""+cd+rd;
          // "Unconfirmed only" fades the confirmed (green); keeps BOTH needed (red)
          // and worked-pending (yellow) — everything still to be closed out.
          if(nd && g.s==="confirmed"){ cell.classList.add("dim"); }
          attachTip(cell,g);
        }
        grid.appendChild(cell);
      }
    }
    blk.appendChild(grid);
    matrix.appendChild(blk);
  }
}
function renderActive(){ if(!GS) return; if(VIEW==="map") renderMap(GS); else renderMatrix(GS); }
function setView(v){
  VIEW=v;
  document.getElementById("btnMap").classList.toggle("active",v==="map");
  document.getElementById("btnMatrix").classList.toggle("active",v==="matrix");
  map.style.display=(v==="map")?"":"none";
  matrix.style.display=(v==="matrix")?"grid":"none";
  document.getElementById("ndWrap").style.display=(v==="matrix")?"inline-flex":"none";
  document.getElementById("matrixHint").style.display=(v==="matrix")?"inline":"none";
  renderActive();
}
document.getElementById("btnMap").addEventListener("click",function(){ setView("map"); });
document.getElementById("btnMatrix").addEventListener("click",function(){ setView("matrix"); });
document.getElementById("ndOnly").addEventListener("change",function(){ if(VIEW==="matrix") renderMatrix(GS); });
async function load(){
  var d; try{ d=await (await fetch("/api/ffma_map",{cache:"no-store"})).json(); }catch(e){ return; }
  var gs=d.grids; if(!gs||!gs.length) return;
  GS=gs;
  var c=d.counts, pct=(100*c.confirmed/d.total).toFixed(1);
  document.getElementById("counts").innerHTML="<b>"+c.confirmed+"</b> confirmed &middot; <b>"+c.worked+"</b> worked-pending &middot; <b>"+c.new+"</b> needed &middot; of "+d.total+" &nbsp;|&nbsp; <b>"+pct+"%</b> complete";
  renderActive();
}
load(); setInterval(load,60000);
</script></body></html>"""


def _ffma_pending_detail() -> dict:
    """Per-op re-work detail for WORKED-but-unconfirmed 6m FFMA grids, for the
    grid-map hover. Returns grid4 -> {"paths": [{"c": call, "t": "<emoji> tier"}],
    "pred": <human confirm-prediction>}. Tier per op via _ffma_call_tier
    (hot/warm/ghost/dead). Prediction: any HOT path -> likely; else WARM ->
    possible; else needs a fresh re-work. Mirrors the ffma_chase pending logic
    but scoped to what the map tooltip needs."""
    emoji = {"hot": "\U0001F525", "warm": "\U0001F325",
             "ghost": "\U0001F47B", "dead": "\U0001F480"}
    order = {"hot": 0, "warm": 1, "ghost": 2, "dead": 3}
    grid_qsos: dict[str, list] = {}
    for q in (_worked.qsos if _worked else []):
        if (q.get("prop_mode") or "").strip().upper() == "SAT":
            continue
        b = (q.get("band") or "").strip().lower()
        g = (q.get("grid") or "").strip().upper()[:4]
        if b != "6m" or g not in _FFMA_GRID_SET:
            continue
        confirmed = (g, b) in _worked.confirmed_grid_band
        grid_qsos.setdefault(g, []).append((
            q.get("qso_date", ""), (q.get("time_on") or "").zfill(6),
            (q.get("call") or "").strip().upper(), confirmed))
    out = {}
    for g, recs in grid_qsos.items():
        if (g, "6m") in _worked.confirmed_grid_band:
            continue  # confirmed grids need no pending detail
        by_call: dict[str, list] = {}
        for r in recs:
            if r[2]:
                by_call.setdefault(r[2], []).append(r)
        paths, best = [], None
        for c in sorted(by_call, key=lambda cc: max(r[0] for r in by_call[cc]), reverse=True):
            t, _up = _ffma_call_tier(c, by_call[c])
            paths.append({"c": c, "t": (emoji.get(t, "") + " " + t).strip()})
            if best is None or order.get(t, 9) < order.get(best, 9):
                best = t
        pred = ("likely to confirm" if best == "hot"
                else "possible — getting stale" if best == "warm"
                else "needs a fresh re-work")
        out[g] = {"paths": paths, "pred": pred}
    return out


_DECODER_EVAL_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>Decoder Comparison - Grayline</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{background:#0b0f14;color:#c8d2dc;font:14px/1.55 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:18px}
 h1{font-size:18px;margin:0 0 4px} code{color:#9fb3c8}
 .sub{color:#7c8896;font-size:12px;margin-bottom:16px}
 button{background:#1a2330;color:#c8d2dc;border:1px solid #2b3a4d;border-radius:6px;padding:7px 14px;cursor:pointer;font-size:14px}
 button.go{background:#1d5c34;border-color:#2f8a4e;color:#eafff0}
 button.stop{background:#5c1d1d;border-color:#8a2f2f;color:#ffeaea}
 button:disabled{opacity:0.4;cursor:not-allowed}
 .card{background:#121821;border:1px solid #223047;border-radius:10px;padding:16px 18px;max-width:660px;margin-bottom:14px}
 .dec{display:flex;align-items:center;justify-content:space-between;padding:7px 4px;border-bottom:1px solid #1a2431}
 .dec:last-child{border-bottom:0}
 .dec .band{color:#7fd6a0;font-variant-numeric:tabular-nums}
 .dot{width:9px;height:9px;border-radius:50%;display:inline-block;margin-right:2px}
 .dot.ok{background:#4ade80} .dot.dead{background:#8a5c5c}
 .dot.silent{background:#e0a35a} .dot.offband{background:#e0a35a}
 .muted{color:#5c6875} .big{font-size:24px;font-weight:700}
 .row{display:flex;justify-content:space-between;padding:3px 0;font-size:13px}
 .issue{color:#e0a35a;font-size:12px;padding:2px 0}
 label{cursor:pointer}
</style>
<h1>&#x1F52C; Decoder Comparison &mdash; run controller</h1>
<div class="sub" id="sub">loading&hellip;</div>
<div id="panel"></div>
<script>
let SEL=new Set(); let RUN=null;
function esc(s){return (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function dur(s){s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+'h ':'')+((m||h)?m+'m ':'')+x+'s';}
async function api(path,body){const o={cache:'no-store'};if(body){o.method='POST';o.headers={'Content-Type':'application/json'};o.body=JSON.stringify(body);}return (await fetch(path,o)).json();}
function renderRun(run,db){
  RUN=run;
  let plist='';
  for(const p of run.participants){
    const h=run.health[p]||'ok';
    const lab={ok:'on band, live',silent:'SILENT / died',offband:'CHANGED BAND'}[h]||h;
    plist+='<div class="row"><span><span class="dot '+h+'"></span> '+esc(p)+' <span class="muted">&mdash; '+lab+'</span></span><span class="muted">'+(run.counts[p]||0)+' logged</span></div>';
  }
  let iss='';
  for(const i of (run.issues||[]).slice().reverse()){
    const t=new Date(i.ts*1000).toISOString().substr(11,8);
    iss+='<div class="issue">&#9888; '+t+'Z &mdash; '+esc(i.participant)+' &rarr; '+i.state+'</div>';
  }
  return '<div class="card">'+
    '<div class="big" style="color:'+(run.healthy?'#4ade80':'#e0a35a')+'">'+(run.healthy?'&#9679; healthy':'&#9888; compromised')+'</div>'+
    '<div class="muted" style="margin:2px 0 12px">run #'+run.id+' &middot; '+esc(run.band)+' &middot; elapsed <span id="el"></span> &middot; '+run.logged+' decodes &rarr; <code>'+esc(db)+'</code></div>'+
    plist+
    (iss?'<div style="margin-top:10px;border-top:1px solid #223047;padding-top:8px"><div class="muted" style="font-size:11px;margin-bottom:3px">INTEGRITY EVENTS &mdash; these spans are flagged invalid</div>'+iss+'</div>':'')+
    '<div style="margin-top:14px"><button class="stop" id="btnstop">&#9632; Stop run</button></div>'+
    '</div>'+
    '<div class="card muted" style="font-size:12px">Every decode from these participants is logged to <code>'+esc(db)+'</code>. Analysis (precision/recall, SNR calibration) runs later on this logged data, by design &mdash; not shown live. Keep them on the SAME audio/band; if one changes band or goes silent it is flagged and that span will not count.</div>';
}
function renderSelect(decs){
  RUN=null;
  let list='';
  for(const x of decs){
    list+='<div class="dec"><label><input type="checkbox" data-label="'+esc(x.label)+'" '+(SEL.has(x.label)?'checked':'')+' '+(x.alive?'':'disabled')+'> <span class="dot '+(x.alive?'ok':'dead')+'"></span> <b>'+esc(x.label)+'</b></label><span class="band">'+esc(x.band||'?')+(x.alive?'':' <span class="muted" style="font-size:11px">silent</span>')+'</span></div>';
  }
  if(!decs.length) list='<div class="muted">No decoders heard yet. Point WSJT-X / MSHV / JTDX UDP at this box on the same DAX channel.</div>';
  const chosen=decs.filter(x=>SEL.has(x.label)&&x.alive);
  const bands=new Set(chosen.map(x=>x.band));
  const ok=chosen.length>=2 && bands.size===1;
  let warn='';
  if(chosen.length>=2 && bands.size>1) warn='<div class="issue">&#9888; selected decoders are on different bands ('+[...bands].join(', ')+') &mdash; they must share one band (same audio).</div>';
  return '<div class="card">'+list+warn+
    '<div style="margin-top:14px"><button class="go" id="btnstart" '+(ok?'':'disabled')+'>&#9654; Log these for comparison</button>'+
    (chosen.length?'<span class="muted" style="margin-left:10px">'+chosen.length+' selected'+(ok?' on '+[...bands][0]:'')+'</span>':'')+'</div></div>'+
    '<div class="card muted" style="font-size:12px">Pick the decoders to compare &mdash; they must be on the <b>same audio stream / band</b>. Stand up JTDX on the same DAX and it appears here. Start logs every decode from them to disk; a watchdog flags any moment a participant wanders off-band or dies so it can&rsquo;t skew the result. Analysis comes later.</div>';
}
async function load(){
  let d; try{ d=await api('/api/decoder_eval'); }catch(e){ return; }
  const run=d.run, decs=d.decoders||[];
  document.getElementById('sub').textContent = run
    ? ('LOGGING run #'+run.id+' on '+run.band+' &mdash; '+run.participants.length+' decoders').replace('&mdash;','—')
    : (decs.length+' decoder(s) heard — select 2+ on the same band to start');
  const P=document.getElementById('panel');
  P.innerHTML = run ? renderRun(run,d.db) : renderSelect(decs);
  P.querySelectorAll('input[data-label]').forEach(cb=>cb.onchange=()=>{
    const l=cb.getAttribute('data-label'); if(cb.checked)SEL.add(l); else SEL.delete(l); load();
  });
  const bs=document.getElementById('btnstart'); if(bs) bs.onclick=start;
  const bp=document.getElementById('btnstop'); if(bp) bp.onclick=stop;
}
async function start(){ const r=await api('/api/decoder_eval/run/start',{participants:[...SEL]}); if(!r.ok)alert(r.error||'start failed'); load(); }
async function stop(){ if(!confirm('Stop the comparison run? Data is kept.'))return; await api('/api/decoder_eval/run/stop',{}); load(); }
setInterval(()=>{ const el=document.getElementById('el'); if(el&&RUN) el.textContent=dur(Date.now()/1000-RUN.started); },1000);
load(); setInterval(load,5000);
</script>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet access log
        return

    def _send(self, body, ctype, status=200):
        # Transparent gzip: huge win for /spots.json (~1.2MB JSON → ~150KB)
        # over mobile/Tailscale. Only when the client advertises gzip and the
        # body is big enough that compression overhead pays for itself.
        encoding = None
        if len(body) >= 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # Root route tolerates a query string so a bookmarked/shared/reloaded
        # per-window band view (/?band=6m) still serves the live page, not a 404.
        if self.path in ("/", "/index.html") or self.path.startswith(("/?", "/index.html?")):
            # Inject the FFMA grid list as a JS array literal into the page so
            # the client doesn't need a second fetch + cache step. ~3KB.
            ffma_js = ",".join('"' + g + '"' for g in _FFMA_GRIDS)
            page = (HTML_PAGE.replace("__FFMA_GRIDS_INJECT__", ffma_js)
                    .replace("__MY_CALLSIGN__", CALLSIGN)
                    .replace("__PEER_RADIUS_MI__", str(int(PEER_RADIUS_MI)))
                    .replace("__MY_GRID__", HOME_GRID or "your QTH")
                    .replace("__LOTW_FRESH_DAYS__", str(LOTW_FRESH_DAYS)))
            self._send(page.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/spots.json":
            # Enrich shallow copies (never mutate the cache) with live local-peer
            # copies — only spots a neighbor actually heard carry the field, so the
            # payload stays lean.
            spots = []
            for s in snapshot():
                pc = peer_copies.copies(s.get("dx_call", ""))
                spots.append({**s, "peer_copies": pc} if pc else s)
            # Tag needed-DXpedition spots + merge sticky ones the filters can't hide.
            spots = _dxp_annotate_and_merge(spots)
            _cthz, _ctinfo = _pick_clear_tx_freq()
            payload = {"spots": spots, "now": time.time(), "worked_rev": _WORKED_REV,
                       "clear_tx_hz": _cthz, "clear_tx_reason": _ctinfo.get("reason", ""),
                       "txhelper_on": bool(CONFIG.get("txhelper_host")),
                       # Per-station Enable/Halt TX panel: shown only when the UIAutomation
                       # helper is configured (Enable TX needs it) AND not disabled in config.
                       # Someone who clones Grayline without the helper never sees the buttons.
                       "station_tx_controls": bool(CONFIG.get("station_tx_controls_enabled", True)
                                                   and CONFIG.get("txhelper_host")),
                       "wsjtx": _wsjtx_status_snapshot()}
            self._send(json.dumps(payload).encode(), "application/json")
        elif self.path.startswith("/api/station"):
            # Per-station QSO thread + inferred state for the live-view explode-down.
            from urllib.parse import urlparse, parse_qs
            call = (parse_qs(urlparse(self.path).query).get("call") or [""])[0]
            payload = _station_thread(call)
            st = _wsjtx_status_snapshot()
            if st and st.get("dx_call", "").upper() == payload.get("call", "").upper() and st.get("dx_call"):
                # This station is who WE're working — attach our own side.
                payload["mine"] = {
                    "tx_message": st["tx_message"], "tx_enabled": st["tx_enabled"],
                    "transmitting": st["transmitting"], "tx_df": st["tx_df"],
                }
            self._send(json.dumps(payload).encode(), "application/json")
        elif self.path == "/active_bands":
            payload = active_bands_snapshot()
            self._send(json.dumps(payload).encode(), "application/json")
        elif self.path == "/wsjtx_state":
            # Diagnostic: current per-client WSJT-X state (dial freq, mode, last seen)
            with _wsjtx_state_lock:
                payload = {"clients": list(_wsjtx_state.values()), "now": time.time()}
            self._send(json.dumps(payload, default=str).encode(), "application/json")
        elif self.path == "/api/scores":
            self._send(json.dumps(_build_scores_payload()).encode(), "application/json")
        elif self.path == "/api/band_activity":
            self._send(json.dumps(_band_activity_payload()).encode(), "application/json")
        elif self.path in ("/bands", "/bands.html", "/band_activity"):
            self._send(_BAND_ACTIVITY_PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/sync/status":
            self._send(json.dumps(_sync_status()).encode(), "application/json")
        elif self.path == "/api/alerts":
            tok, usr = _pushover_creds()
            self._send(json.dumps({
                "config": _ALERTS, "bands": ALERT_BANDS, "modes": ALERT_MODES,
                "creds": bool(tok and usr),
            }).encode(), "application/json")
        elif self.path.startswith("/api/log/search"):
            self._handle_log_search()
        elif self.path == "/rotor":
            self._send(_ROTOR_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/ffma_map":
            self._send(_FFMA_MAP_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/decoder-eval":
            self._send(_DECODER_EVAL_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path.startswith("/api/decoder_eval"):
            self._send(json.dumps(_eval_run_status()).encode(), "application/json")
        elif self.path == "/dxpedition":
            self._send(_DXPEDITION_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/dxpedition":
            self._send(json.dumps(_adxo_match()).encode(), "application/json")
        elif self.path.startswith("/api/award"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            if q.get("meta"):
                self._send(_award_config_json().encode(), "application/json")
            else:
                self._send(json.dumps(_award_payload(
                    (q.get("band") or [""])[0], (q.get("award") or ["dxcc"])[0],
                    (q.get("mode") or ["all"])[0])).encode(), "application/json")
        elif self.path == "/awards":
            self._send(_AWARDS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/ffma_map":
            # Per-grid FFMA status for the 488-grid wall map. Status comes from
            # worked_state.grid_band_status (confirmed = LoTW mirror, worked =
            # in the log but NOT LoTW-confirmed, new = never worked) — the
            # AUTHORITATIVE LoTW-clean source, never the QRZ flags (which is
            # exactly the EM83/WB4SIA confusion this map is built to kill).
            _mgrids = []
            _cc = {"confirmed": 0, "worked": 0, "new": 0}
            _pend = _ffma_pending_detail()
            for _g in _FFMA_GRID_SET:
                _ll = maidenhead_to_latlon(_g)
                if not _ll:
                    continue
                _st = _worked.grid_band_status(_g, "6m") if _worked else "new"
                _cc[_st] = _cc.get(_st, 0) + 1
                _rr = _FFMA_RARITY.get(_g.upper()) or {}
                _e = {"g": _g, "lat": round(_ll[0], 3), "lon": round(_ll[1], 3),
                      "s": _st, "tier": _rr.get("tier", "common"),
                      "pct": _rr.get("pct_needed", 0)}
                if _st == "worked" and _g in _pend:
                    _e["paths"] = _pend[_g]["paths"]
                    _e["pred"] = _pend[_g]["pred"]
                _mgrids.append(_e)
            self._send(json.dumps({"grids": _mgrids, "counts": _cc,
                                   "total": len(_FFMA_GRID_SET)}).encode(), "application/json")
        elif self.path == "/peers":
            self._send(_PEERS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/peers":
            # Peer-group activity from our OWN WSJT-X decodes: what each tracked
            # peer is transmitting (who they're working/calling), no need to tune
            # to their freq. Every PEER_GROUP member is listed; age=None = not
            # heard yet this session.
            _now = time.time()
            with _peer_activity_lock:
                _snap = dict(_peer_activity)
            _pa = []
            for _pc in sorted(PEER_GROUP):
                _a = _snap.get(_pc)
                if _a:
                    _pa.append({"peer": _pc, "age": int(_now - _a["ts"]),
                                "working": _a["working"], "exchange": _a["exchange"],
                                "message": _a["message"], "freq_khz": _a["freq_khz"],
                                "snr": _a["snr"], "mode": _a["mode"], "band": _a["band"]})
                else:
                    _pa.append({"peer": _pc, "age": None})
            _pa.sort(key=lambda x: (x["age"] is None, x["age"] or 0))
            self._send(json.dumps({"peers": _pa}).encode(), "application/json")
        elif self.path == "/api/rotor":
            self._send(json.dumps(_rotor_status()).encode(), "application/json")
        elif self.path.startswith("/api/pick_clear_tx"):
            # Operator-triggered: pick the clearest TX audio slot from recent decodes
            # and set it on the operating decoder(s). WSJT-X family via the session
            # helper (SETTX); Decodium via its WebSocket setTxFreq (direct). Works for
            # Decodium even with no txhelper configured. Human-in-the-loop only.
            _hz, _info = _pick_clear_tx_freq()
            _r = {"ok": False, "hz": _hz, "info": _info}
            _done = []
            if CONFIG.get("txhelper_host"):
                _ok, _resp = _send_txhelper("SETTX %d" % _hz)
                _r["helper"] = _resp
                _done.append("wsjtx(ok)" if _ok else "wsjtx(ERR)")
            with _wsjtx_state_lock:
                _clients = list(_wsjtx_state.items())
            for _cid, _st in _clients:
                if _wsjtx_is_decodium(_cid) and _st.get("source_addr"):
                    _okd, _ = _decodium_ws_cmd(_st["source_addr"][0], "setTxFreq", {"hz": int(_hz)})
                    _done.append(f"{_cid}(ws{'ok' if _okd else 'ERR'})")
            _r["ok"] = bool(_done)
            _r["set_on"] = _done
            log.info("pick_clear_tx: %d Hz (%s, %d sigs) -> %s",
                     _hz, _info.get("reason"), _info.get("signals", 0), _done or "no decoders")
            self._send(json.dumps(_r).encode(), "application/json")
        elif self.path.startswith("/api/wsjtx_preload"):
            # TEST: push a Configure (type 15) to WSJT-X to preload a call+grid and
            # generate the standard Tx1-6 messages WITHOUT a local decode. Confirm
            # it works before wiring to the peer-spot click. Usage:
            #   /api/wsjtx_preload?call=W1ABC&grid=FN31
            from urllib.parse import urlparse, parse_qs
            import wsjtx_udp, socket
            _q = parse_qs(urlparse(self.path).query)
            _call = (_q.get("call", [""])[0] or "").strip().upper()
            _grid = (_q.get("grid", [""])[0] or "").strip().upper()
            # Route to the PRIMARY decoder on the call's band, not "first instance".
            _st = _wsjtx_primary_state(_band_from_spot_cache(_call) or None)
            if not _call:
                _res = {"ok": False, "error": "need ?call=CALL[&grid=GRID]"}
            elif not _st:
                _res = {"ok": False, "error": "no WSJT-X client connected (source_addr unknown)"}
            else:
                try:
                    _pkt = wsjtx_udp.configure(client_id=_st["client_id"], dx_call=_call,
                                               dx_grid=_grid, generate_messages=True)
                    _wsjtx_send(_pkt, _st["source_addr"])
                    _res = {"ok": True, "call": _call, "grid": _grid,
                            "client": _st["client_id"], "sent_to": list(_st["source_addr"])}
                    log.info("wsjtx_preload TEST: Configure %s/%s -> %s (client %s)",
                             _call, _grid, _st["source_addr"], _st["client_id"])
                except Exception as _e:
                    _res = {"ok": False, "error": f"send failed: {_e}"}
            self._send(json.dumps(_res).encode(), "application/json")
        elif self.path.startswith("/api/wsjtx_halt"):
            # PANIC Halt: stop EVERY connected decoder immediately. Decodium via its
            # WebSocket `halt` (direct engine call — far snappier than UDP HaltTx);
            # WSJT-X family via UDP HaltTx (msg 8). Halting an idle decoder is a
            # harmless no-op, so hitting everything is the safe panic behavior.
            import wsjtx_udp
            with _wsjtx_state_lock:
                _clients = list(_wsjtx_state.items())
            _halted = []
            for _cid, _st in _clients:
                _addr = _st.get("source_addr")
                if _wsjtx_is_decodium(_cid):
                    _okd, _ = _decodium_ws_cmd((_addr or [None])[0], "halt")
                    _halted.append(f"{_cid}(ws{'ok' if _okd else 'ERR'})")
                elif _addr:
                    try:
                        _wsjtx_send(wsjtx_udp.halt_tx(client_id=_cid, auto_only=False), _addr)
                        _halted.append(f"{_cid}(udp)")
                    except Exception:
                        pass
            _resh = {"ok": bool(_halted), "halted": _halted}
            log.info("wsjtx_halt (panic): %s", _halted or "no clients")
            self._send(json.dumps(_resh).encode(), "application/json")
        elif self.path.startswith("/api/wsjtx_enable"):
            # Enable TX = the deliberate KEY action on a selected station.
            #   /api/wsjtx_enable?call=T77RN[&grid=JN61]
            # Decodium: WS setDxCall (ensure staged) + startTx — this is Decodium's
            # ONLY transmit trigger from Grayline (a click never keys it). WSJT-X
            # family: Configure(UDP) + txhelper GENMSGS + ENABLETX (unchanged).
            from urllib.parse import urlparse, parse_qs
            import wsjtx_udp
            _qe = parse_qs(urlparse(self.path).query)
            _calle = (_qe.get("call", [""])[0] or "").strip().upper()
            _gride = (_qe.get("grid", [""])[0] or "").strip().upper()
            if not _gride and _calle:
                _gride = (_grid_from_spot_cache(_calle) or "").strip().upper()
            _cband = _band_from_spot_cache(_calle) or None
            # Prefer a Decodium instance on the call's band (its startTx is the keyer).
            _decid = None
            with _wsjtx_state_lock:
                for _cid, _st in _wsjtx_state.items():
                    if not (_wsjtx_is_decodium(_cid) and _st.get("source_addr")):
                        continue
                    _bd = dxcluster.freq_to_band((_st.get("dial_freq_hz") or 0) / 1000.0)
                    if not _cband or _bd == _cband:
                        _decid = (_cid, _st["source_addr"]); break
            if not _calle:
                _rese = {"ok": False, "error": "need ?call=CALL[&grid=GRID]"}
            elif _decid:
                _host = _decid[1][0]
                # KEY ONLY — do NOT re-send setDxCall here. The click already staged
                # (setDxCall), and Decodium then generates the ANSWER message (Tx1/Tx2)
                # from that. Re-sending setDxCall right before startTx resets the
                # sequencer back to idle/CQ, so startTx would fire CQ (Fred's diagnosis).
                # startTx alone keys the answer Decodium already prepared, and sequences.
                _okt, _it = _decodium_ws_cmd(_host, "startTx")
                _rese = {"ok": bool(_okt), "call": _calle, "client": _decid[0],
                         "decodium": ("startTx (key-only) ok" if _okt else "startTx ERR: " + _it)}
                log.info("wsjtx_enable (Decodium key-only): %s -> %s startTx=%s", _calle, _decid[0], _okt)
            else:
                _ste = _wsjtx_primary_state(_cband)
                if not _ste:
                    _rese = {"ok": False, "error": "no WSJT-X/Decodium client on that band"}
                else:
                    _rese = {"ok": False, "call": _calle, "grid": _gride}
                    try:  # 1) Configure over UDP: select the station (set DX call + grid).
                        _pkte = wsjtx_udp.configure(client_id=_ste["client_id"], dx_call=_calle,
                                                    dx_grid=_gride, generate_messages=True)
                        _wsjtx_send(_pkte, _ste["source_addr"])
                        _rese["configure"] = "sent"
                    except Exception as _e:
                        _rese["configure"] = f"failed: {_e}"
                    import time as _time; _time.sleep(0.35)   # let WSJT-X apply the DX call first
                    # 2) Generate Std Msgs via helper — WSJT-X won't rebuild Tx1-6 off a UDP Configure.
                    _okg, _gresp = _send_txhelper("GENMSGS")
                    _rese["gen_msgs"] = _gresp
                    # 3) Toggle Enable Tx via helper (no UDP path exists for it).
                    _okh, _hresp = _send_txhelper("ENABLETX")
                    _rese["enable_tx"] = _hresp
                    _rese["ok"] = str(_gresp).startswith("OK") and str(_hresp).startswith("OK")
                    log.info("wsjtx_enable: %s/%s configure+GENMSGS+ENABLETX -> gen=%r en=%r",
                             _calle, _gride, _gresp, _hresp)
            self._send(json.dumps(_rese).encode(), "application/json")
        elif self.path == "/api/radar":
            # Compact PPI-scope feed for the /rotor radar overlay: one tiny record
            # per spot that has a bearing (no grid -> no bearing -> can't plot).
            # 'need' reuses the same award-need test that drives alerts, so a
            # red dot here means the exact same thing as a wanted spot/alert.
            pts = []
            for s in snapshot():
                az = s.get("bearing")
                if az is None:
                    continue
                pts.append({
                    "az": round(az, 1),
                    "dist": dist_to_grid(s.get("grid")),  # HOME->DX (plot radius), NOT spotter distance
                    "snr": s.get("snr"),
                    "band": s.get("band"),
                    "call": s.get("dx_call"),
                    "grid": s.get("grid"),
                    "need": _spot_is_needed(s),
                    "rework": s.get("ffma_tier"),  # FFMA re-work flag: 'dead'/'ghost'/'need' (gold dot) or None
                    "mine": (s.get("source") or "").endswith("-LOCAL"),  # our own RX decode
                    "sdist": s.get("distance_mi"),  # SPOTTER distance from home — for the "local" filter
                })
            self._send(json.dumps({"pts": pts, "now": time.time()}).encode(),
                       "application/json")
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self):
        if self.path == "/api/decoder_eval/run/start":
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = {}
            if 0 < length <= 4096:
                try:
                    body = json.loads(self.rfile.read(length))
                except Exception:
                    body = {}
            res = _eval_run_start(body.get("participants") or [])
            self._send(json.dumps(res).encode(), "application/json", 200 if res.get("ok") else 400)
            return
        if self.path == "/api/decoder_eval/run/stop":
            res = _eval_run_stop()
            self._send(json.dumps(res).encode(), "application/json", 200 if res.get("ok") else 400)
            return
        if self.path == "/api/decoder_eval/reset":
            with _eval_decodes_lock:
                _eval_decodes.clear()
            self._send(json.dumps({"ok": True}).encode(), "application/json")
            return
        if self.path == "/api/tune":
            self._handle_tune()
            return
        if self.path == "/api/rotor":
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 4096:
                self._send(json.dumps({"ok": False, "error": "bad length"}).encode(),
                           "application/json", 400)
                return
            try:
                body = json.loads(self.rfile.read(length))
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": f"bad JSON: {e}"}).encode(),
                           "application/json", 400)
                return
            op = body.get("op")
            if op == "goto":
                res = _rotor_goto(body.get("az"))
            elif op == "stop":
                res = _rotor_stop()
            else:
                res = {"ok": False, "error": f"unknown op {op!r}"}
            self._send(json.dumps(res).encode(), "application/json",
                       200 if res.get("ok") else 500)
            return
        if self.path == "/api/peers":
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 4096:
                self._send(json.dumps({"ok": False, "error": "bad length"}).encode(),
                           "application/json", 400)
                return
            try:
                body = json.loads(self.rfile.read(length))
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": f"bad JSON: {e}"}).encode(),
                           "application/json", 400)
                return
            op = body.get("op")
            if op == "add":
                res = _add_peer(body.get("call"))
            elif op == "remove":
                res = _remove_peer(body.get("call"))
            else:
                res = {"ok": False, "error": f"unknown op {op!r}"}
            self._send(json.dumps(res).encode(), "application/json",
                       200 if res.get("ok") else 400)
            return
        if self.path in ("/api/sync/qrz", "/api/sync/lotw"):
            self._handle_sync("qrz" if self.path.endswith("qrz") else "lotw")
            return
        if self.path == "/api/alerts":
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 65536:
                self._send(json.dumps({"ok": False, "error": "bad length"}).encode(),
                           "application/json", 400)
                return
            try:
                cfg = json.loads(self.rfile.read(length))
                _save_alerts(cfg)
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": f"bad JSON: {e}"}).encode(),
                           "application/json", 400)
                return
            self._send(json.dumps({"ok": True}).encode(), "application/json")
            return
        if self.path == "/api/alerts/test":
            ok = _send_pushover("Grayline — test", "Push alerts are wired up. 73", 0)
            self._send(json.dumps({"ok": ok,
                                   "error": "" if ok else "no pushover creds in secrets.json or send failed"}).encode(),
                       "application/json", 200 if ok else 400)
            return
        if self.path == "/api/alerts/creds":
            # Let a non-technical user set Pushover creds from the panel (no
            # hand-editing secrets.json). Merge into secrets.json (preserving the
            # other secrets), re-lock to 0600. LAN-only single-op install; these
            # are low-stakes send-only creds. Never echoed back via GET.
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 8192:
                self._send(json.dumps({"ok": False, "error": "bad length"}).encode(),
                           "application/json", 400)
                return
            try:
                body = json.loads(self.rfile.read(length))
                user = (body.get("user") or "").strip()
                token = (body.get("token") or "").strip()
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": f"bad JSON: {e}"}).encode(),
                           "application/json", 400)
                return
            if not user or not token:
                self._send(json.dumps({"ok": False, "error": "both user key and API token are required"}).encode(),
                           "application/json", 400)
                return
            try:
                p = _BASE_DIR / "secrets.json"
                try:
                    sec = json.loads(p.read_text())
                except Exception:
                    sec = {}
                sec["pushover_user"] = user
                sec["pushover_token"] = token
                tmp = p.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(sec, indent=1))
                tmp.replace(p)
                p.chmod(0o600)
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": f"save failed: {e}"}).encode(),
                           "application/json", 500)
                return
            self._send(json.dumps({"ok": True}).encode(), "application/json")
            return
        self._send(b"not found", "text/plain", 404)

    def _handle_sync(self, source):
        """POST /api/sync/{qrz,lotw} — run the fetch (blocking; the server is
        threaded so other requests aren't held up), reload worked-state on
        success, return the result + fresh status."""
        ok, n, msg = _do_qrz_fetch_once() if source == "qrz" else _do_lotw_fetch_once()
        if ok:
            _sync_reload_after_fetch()
        log.info("Manual %s sync: %s [%s]", source.upper(), msg, "ok" if ok else "FAILED")
        resp = {"ok": ok, "count": n, "message": msg, "status": _sync_status()}
        self._send(json.dumps(resp).encode(), "application/json", 200 if ok else 500)

    def _handle_log_search(self):
        """GET /api/log/search[?call=...&band=...&mode=...&dxcc=...&grid=...&offset=N&limit=M]

        All filters are optional and AND-combined. Filters:
          call    — substring match on callsign (case-insensitive)
          band    — exact match (lowercase, e.g. "20m")
          mode    — exact match (uppercase, e.g. "FT8" or "CW")
          dxcc    — substring match on country name (case-insensitive)
                    or exact DXCC ID match if numeric
          grid    — substring match on grid square (case-insensitive)

        With no filters, returns the entire log. Sorted newest-first by
        qso_date+time_on. Pagination via offset+limit; default 100/page.
        """
        if not _worked:
            self._send(json.dumps({"qsos": [], "error": "worked_state not loaded"}).encode(),
                       "application/json")
            return
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        call = (qs.get("call", [""])[0] or "").strip().upper()
        band = (qs.get("band", [""])[0] or "").strip().lower()
        mode = (qs.get("mode", [""])[0] or "").strip().upper()
        dxcc = (qs.get("dxcc", [""])[0] or "").strip()
        grid = (qs.get("grid", [""])[0] or "").strip().upper()
        try:
            limit = max(1, min(int(qs.get("limit", ["100"])[0]), 1000))
        except ValueError:
            limit = 100
        try:
            offset = max(0, int(qs.get("offset", ["0"])[0]))
        except ValueError:
            offset = 0
        confirmed_only = (qs.get("confirmed", [""])[0] or "").strip() in ("1", "true", "yes")

        dxcc_is_id = dxcc.isdigit()
        dxcc_lower = dxcc.lower()

        # "Recent confirmations" filter: source is the ALL-band LoTW confirmation
        # feed (newest-confirmed-first), carrying the confirm date + new-entity /
        # new-band-slot / new-grid flags. Same call/band/mode/dxcc/grid filters apply.
        if confirmed_only:
            src = _build_all_confirmations()

            def cmatch(c):
                if call and call not in c["call"]:
                    return False
                if band and c["band"] != band:
                    return False
                if mode and c["mode"] != mode:
                    return False
                if dxcc and dxcc_lower not in (c["country"] or "").lower():
                    return False
                if grid and grid not in (c["grid"] or ""):
                    return False
                return True

            matches = [c for c in src if cmatch(c)]
            page = matches[offset:offset + limit]
            outc = [{
                "call": c["call"], "qso_date": c["qso_date"], "time_on": "",
                "band": c["band"], "mode": c["mode"], "freq": "",
                "country": c["country"], "grid": c["grid"], "state": c["state"], "cqz": "",
                "confirmed": True, "lotw": True, "eqsl": False, "paper": False,
                "confirm_date": c["confirm_date"], "new_dxcc": c["new_dxcc"],
                "new_band": c["new_band"], "new_grid": c["new_grid"],
            } for c in page]
            self._send(json.dumps({
                "filters": {"call": call, "band": band, "mode": mode, "dxcc": dxcc, "grid": grid},
                "count": len(matches), "offset": offset, "limit": limit,
                "returned": len(outc), "qsos": outc, "confirmed_mode": True,
            }).encode(), "application/json")
            return

        def matches(q: dict) -> bool:
            if call and call not in (q.get("call") or "").upper():
                return False
            if band and (q.get("band") or "").lower() != band:
                return False
            if mode and (q.get("mode") or "").upper() != mode:
                return False
            if dxcc:
                if dxcc_is_id:
                    if (q.get("dxcc") or "").strip() != dxcc:
                        return False
                else:
                    if dxcc_lower not in (q.get("country") or "").lower():
                        return False
            if grid and grid not in (q.get("grid") or "").upper():
                return False
            return True

        all_matches = [q for q in _worked.qsos if matches(q)]
        # Sort newest first (qso_date YYYYMMDD + time_on HHMM[SS] — string sort works)
        all_matches.sort(
            key=lambda q: ((q.get("qso_date") or "") + (q.get("time_on") or "")),
            reverse=True)
        page = all_matches[offset:offset + limit]

        out = []
        for q in page:
            confirmed = (q.get("lotw_qsl_rcvd") or "").upper() in ("Y", "V") or \
                        (q.get("qsl_rcvd") or "").upper() in ("Y", "V") or \
                        (q.get("eqsl_qsl_rcvd") or "").upper() in ("Y", "V")
            out.append({
                "call": q.get("call", ""),
                "qso_date": q.get("qso_date", ""),
                "time_on": q.get("time_on", ""),
                "band": q.get("band", ""),
                "mode": q.get("mode", ""),
                "freq": q.get("freq", ""),
                "country": q.get("country", ""),
                "grid": q.get("grid", ""),
                "state": q.get("state", ""),
                "cqz": q.get("cqz", ""),
                "confirmed": confirmed,
                "lotw": (q.get("lotw_qsl_rcvd") or "").upper() in ("Y", "V"),
                "eqsl": (q.get("eqsl_qsl_rcvd") or "").upper() in ("Y", "V"),
                "paper": (q.get("qsl_rcvd") or "").upper() in ("Y", "V"),
            })
        self._send(json.dumps({
            "filters": {"call": call, "band": band, "mode": mode,
                        "dxcc": dxcc, "grid": grid},
            "count": len(all_matches),
            "offset": offset,
            "limit": limit,
            "returned": len(out),
            "qsos": out,
        }).encode(), "application/json")

    def _handle_tune(self):
        """Click-to-tune endpoint. Body: JSON {dx_call, freq_khz, mode?}.

        Routing rule (operator-respect):
        - If spot mode is a WSJT-X mode (FT8/FT4/JT65/JT9/MSK144/Q65/etc.):
          route EXCLUSIVELY to WSJT-X. Send Reply UDP IFF a WSJT-X instance
          is currently tuned to the spot's band AND the audio offset falls
          within the passband (200..3000 Hz). Otherwise: do nothing.
          Never touch the Flex slice for a WSJT-X-mode click — that would
          disrupt whatever the operator has dialed in for the digital QSO.
        - If spot mode is a non-WSJT-X mode (CW/SSB/RTTY/etc.):
          retune the Flex slice on that band to the spot frequency.
        """
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length == 0 or length > 4096:
            self._send(json.dumps({"ok": False, "error": "bad length"}).encode(),
                       "application/json", 400)
            return
        try:
            body = json.loads(self.rfile.read(length))
            dx_call = (body.get("dx_call") or "").strip()
            freq_khz = float(body.get("freq_khz") or 0)
            mode_in = (body.get("mode") or "").strip().upper()
        except (ValueError, TypeError, KeyError) as e:
            self._send(json.dumps({"ok": False, "error": f"bad JSON: {e}"}).encode(),
                       "application/json", 400)
            return
        if not dx_call or freq_khz <= 0:
            self._send(json.dumps({"ok": False, "error": "missing dx_call/freq_khz"}).encode(),
                       "application/json", 400)
            return

        spot_band = dxcluster.freq_to_band(freq_khz)
        results = {"ok": False, "route": None, "message": ""}

        # ---- WSJT-X-mode routing: exclusive, band-gated ----
        if mode_in in WSJTX_MODES:
            results["route"] = "wsjtx"
            # Look up the cached spot FIRST: for a local decode it records which
            # instances actually decoded this signal (wsjtx_by), and a Reply only
            # matches an instance that decoded it — so that set gates the target.
            # WSJT-X matches Reply packets by the original FT8 message text (and
            # approximate snr/time/delta_freq); the cache holds those.
            cache_key = _spot_dedup_key(spot_band, mode_in, freq_khz, dx_call)
            with _lock:
                cached = _cache.get(cache_key)
            is_local = bool(cached and cached.get("source") == "WSJTX-LOCAL")
            decoded_by = set((cached.get("wsjtx_by") or {}).keys()) if is_local else None

            # Route to the PRIMARY decoder (WSJT-X-Improved) when it decoded the
            # signal; fall through to a non-primary only when the primary missed
            # it, flagged so the operator knows. freq disambiguates multi-slice.
            state, route_info = _wsjtx_reply_target(spot_band, freq_khz, decoded_by)
            if state is None:
                results["message"] = (f"no WSJT-X on {spot_band}; no action "
                                      f"(operator-respect rule for {mode_in})")
                self._send(json.dumps(results).encode(), "application/json")
                return
            # Structured flag for the UI: did we fall off the primary decoder?
            results["primary_missed"] = route_info["fell_through"]
            results["worked_via"] = route_info["target_label"]
            results["primary_label"] = route_info["primary_label"]

            dial_khz = state["dial_freq_hz"] / 1000.0
            audio_hz = round((freq_khz - dial_khz) * 1000)
            if not (WSJTX_AUDIO_MIN_HZ <= audio_hz <= WSJTX_AUDIO_MAX_HZ):
                results["message"] = (f"audio offset {audio_hz} Hz out of band "
                                      f"[{WSJTX_AUDIO_MIN_HZ}..{WSJTX_AUDIO_MAX_HZ}]; "
                                      f"WSJT-X dial would need adjusting first")
                self._send(json.dumps(results).encode(), "application/json")
                return

            # For external spots we synthesize a plausible CQ string below —
            # WSJT-X's fuzzy match may or may not lock on, but we try.

            # Not locally decoded (a peer-spot, or a cluster spot we can't hear):
            # a Reply can't match a decode we never had, so PRELOAD it via Configure
            # instead — set DxCall + DX grid and generate the standard messages, so
            # the operator hits Enable TX the instant the signal arrives. "Stage now,
            # pounce when it opens." (The Reply path below handles our OWN live decodes.)
            if not (cached and cached.get("source") == "WSJTX-LOCAL"):
                import wsjtx_udp, socket
                dx_grid = (cached.get("grid") if cached else "") or ""
                try:
                    pkt = wsjtx_udp.configure(client_id=state["client_id"],
                                              dx_call=dx_call, dx_grid=dx_grid,
                                              generate_messages=True)
                    _wsjtx_send(pkt, state["source_addr"])
                    results["ok"] = True
                    pre = ""
                    if route_info["fell_through"]:
                        pl = route_info["primary_label"] or "primary"
                        pre = (f"⚑ {pl} not on {spot_band} — staged on "
                               f"{route_info['target_label']}. ")
                    results["message"] = (pre + f"WSJT-X preloaded {dx_call} "
                                          f"({dx_grid or 'no grid'}) via Configure — staged, no "
                                          f"decode needed (src="
                                          f"{cached.get('source','?') if cached else 'no-cache'})")
                except Exception as e:
                    results["message"] = f"WSJT-X preload failed: {e}"
                    log.warning("preload %s: Configure FAILED: %r (client=%s addr=%s)",
                                dx_call, e, state.get("client_id"), state.get("source_addr"))
                self._send(json.dumps(results).encode(), "application/json")
                return

            if cached and cached.get("source") == "WSJTX-LOCAL":
                msg_text = cached.get("comment") or f"CQ {dx_call}"
                spot_snr = cached.get("snr")
                if spot_snr is None:
                    spot_snr = -15
            else:
                # External spot — best-effort synthetic CQ. Won't match if
                # WSJT-X hasn't decoded this signal in its recent list.
                msg_text = f"CQ {dx_call}"
                spot_snr = cached.get("snr", -15) if cached else -15
                if spot_snr is None:
                    spot_snr = -15

            # Decodium: STAGE via its WebSocket API (setDxCall + tune RX to the
            # signal). This NEVER transmits — a click only selects who to work;
            # keying is the deliberate Enable TX button (WS startTx). We do NOT send
            # Decodium a Reply (it force-keys on one). This replaces the old
            # Reply/arm-confirm entirely. WSJT-X family falls through to the Reply
            # path below (respects Enable-TX; single-click stages when TX is off).
            if _wsjtx_is_decodium(state["client_id"]):
                host = _decodium_host_for(state["client_id"]) or (state.get("source_addr") or [None])[0]
                ok1, info1 = _decodium_ws_cmd(host, "setDxCall", {"call": dx_call})
                if ok1 and audio_hz > 0:
                    _decodium_ws_cmd(host, "setRxFreq", {"hz": int(audio_hz)})  # tune RX to them
                results["ok"] = bool(ok1)
                results["staged_no_tx"] = True
                pre = ""
                if route_info["fell_through"]:
                    pl = route_info["primary_label"] or "primary"
                    pre = f"⚑ {pl} missed this — staged on {route_info['target_label']}. "
                if ok1:
                    results["message"] = (pre + f"staged {dx_call} on {state['client_id']} "
                                          f"— NO TX; press Enable TX to work")
                else:
                    results["message"] = f"Decodium stage FAILED: {info1}"
                self._send(json.dumps(results).encode(), "application/json")
                return

            # Use the original decode's time + delta_time + mode-glyph from cache
            # (stored at ingest). WSJT-X uses these as keys to find the matching
            # decode in its history. Falling back to current time would fail to match.
            import wsjtx_udp
            if is_local:
                # Use the CHOSEN instance's own decode keys — a Reply matches
                # only against the recent-decode list of the instance we send it
                # to, so the primary's time/dt/df (not the last decoder's) must
                # go on the wire. Fall back to the flat last-decoder keys if the
                # target somehow has no per-instance record.
                rec = (cached.get("wsjtx_by") or {}).get(state["client_id"])
                if rec:
                    reply_time_ms = rec["time_ms"]
                    reply_delta_time = rec["delta_time"]
                    reply_glyph = rec["glyph"]
                    if rec.get("snr") is not None:
                        spot_snr = rec["snr"]
                else:
                    reply_time_ms = cached.get("wsjtx_time_ms", 0)
                    reply_delta_time = cached.get("wsjtx_delta_time", 0.0)
                    reply_glyph = cached.get("wsjtx_glyph", "~")
            else:
                # External spot fallback — WSJT-X likely won't match, but try anyway.
                reply_time_ms = wsjtx_udp.current_time_ms()
                reply_delta_time = 0.0
                reply_glyph = "+" if mode_in == "FT4" else "~"

            try:
                pkt = wsjtx_udp.reply(
                    client_id=state["client_id"],
                    time_ms=reply_time_ms,
                    snr=int(spot_snr),
                    delta_time=reply_delta_time,
                    delta_freq=audio_hz,
                    mode=reply_glyph,
                    message=msg_text,
                    low_confidence=False,
                    modifiers=0,
                )
                _wsjtx_send(pkt, state["source_addr"])
                results["ok"] = True
                pre = ""
                if route_info["fell_through"]:
                    pl = route_info["primary_label"] or "primary"
                    pre = (f"⚑ {pl} didn't have this decode — replied via "
                           f"{route_info['target_label']}. ")
                results["message"] = (pre + f"WSJT-X reply sent: client={state['client_id']} "
                                      f"audio={audio_hz} Hz dial={dial_khz:.1f} kHz "
                                      f"snr={spot_snr} msg={msg_text!r} "
                                      f"time_ms={reply_time_ms} dt={reply_delta_time:.2f} glyph={reply_glyph!r} "
                                      f"src={cached.get('source','?') if cached else 'no-cache'}")
            except Exception as e:
                results["message"] = f"WSJT-X reply send failed: {e}"
                log.warning("tune %s @ %.3f kHz: reply send FAILED: %r "
                            "(client=%s addr=%s cached_src=%s)",
                            dx_call, freq_khz, e, state.get("client_id"),
                            state.get("source_addr"),
                            cached.get("source") if cached else "no-cache")
            if not results["ok"]:
                log.warning("tune %s @ %.3f kHz -> ok=False: %s",
                            dx_call, freq_khz, results["message"])
            self._send(json.dumps(results).encode(), "application/json")
            return

        # ---- Non-WSJT-X mode: Flex slice retune ----
        results["route"] = "flex"
        if not _flex or not _flex.connected:
            results["message"] = "Flex not connected"
            self._send(json.dumps(results).encode(), "application/json")
            return
        slice_id = None
        for sn, info in _flex.slices.items():
            if info.get("in_use") != "1":
                continue
            try:
                slice_freq_mhz = float(info.get("RF_frequency", "0"))
            except ValueError:
                continue
            slice_band = dxcluster.freq_to_band(slice_freq_mhz * 1000)
            if slice_band == spot_band:
                slice_id = sn
                break
        if slice_id is None:
            results["message"] = f"no active Flex slice on {spot_band}; no action"
            self._send(json.dumps(results).encode(), "application/json")
            return
        if _main_loop is None:
            results["message"] = "main loop not available (server still starting)"
            self._send(json.dumps(results).encode(), "application/json")
            return
        try:
            asyncio.run_coroutine_threadsafe(
                _flex.tune(slice_id, freq_khz / 1000.0),
                _main_loop)
            results["ok"] = True
            results["message"] = f"Flex slice {slice_id} retuned to {freq_khz:.1f} kHz ({mode_in or 'mode unknown'})"
        except Exception as e:
            results["message"] = f"Flex tune failed: {e}"
        self._send(json.dumps(results).encode(), "application/json")


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def serve_http():
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    log.info("HTTP listening on http://0.0.0.0:%d/", HTTP_PORT)
    srv.serve_forever()


_zeroconf = None   # held for the process lifetime so the mDNS advert persists
_zc_info = None


def _primary_lan_ip() -> str:
    """Best-effort primary outbound IPv4 of this host. No packets are sent —
    connect() on a UDP socket merely resolves the routing source address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 9))   # arbitrary unrouted dst; picks a route
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()


def start_mdns_advertisement():
    """Advertise http://<MDNS_NAME>.local on the LAN via mDNS so the dashboard
    is reachable by name instead of IP. No-op (with a log line) if disabled or
    if the optional `zeroconf` package is absent. The Zeroconf object is held in
    a module global so its background responder lives for the whole process."""
    global _zeroconf, _zc_info
    if not MDNS_ENABLED:
        return
    try:
        from zeroconf import Zeroconf, ServiceInfo
    except ModuleNotFoundError:
        import sys
        log.info("mDNS: `zeroconf` not installed for THIS interpreter (%s) — "
                 "skipping %s.local advert. If pip says it's already satisfied, "
                 "it went to a different Python; install into this one: "
                 "%s -m pip install zeroconf",
                 sys.executable, MDNS_NAME, sys.executable)
        return
    except ImportError as e:
        import sys
        log.warning("mDNS: `zeroconf` is present but failed to import under %s "
                    "(%s) — skipping %s.local advert. Usually a Python-version/"
                    "ABI mismatch (e.g. a C-extension not built for this Python); "
                    "run Grayline under a Python with a compatible zeroconf build.",
                    sys.executable, e, MDNS_NAME)
        return
    ip = MDNS_IP or _primary_lan_ip()
    hostname = f"{MDNS_NAME}.local."
    try:
        # Registering a _http._tcp service with server=<name>.local. publishes
        # the A record (<name>.local -> ip) that a browser needs to resolve
        # http://<name>.local, and makes Grayline browsable as an HTTP service.
        info = ServiceInfo(
            "_http._tcp.local.",
            f"{MDNS_NAME}._http._tcp.local.",
            addresses=[socket.inet_aton(ip)],
            port=HTTP_PORT,
            properties={"path": "/"},
            server=hostname,
        )
        _zeroconf = Zeroconf()
        _zeroconf.register_service(info)
        _zc_info = info
        log.info("mDNS: advertising http://%s:%d/ -> %s",
                 hostname.rstrip("."), HTTP_PORT, ip)
    except Exception as e:
        log.warning("mDNS: could not advertise %s (%s) — reach Grayline by IP",
                    hostname.rstrip("."), e)


def stop_mdns_advertisement():
    """Politely withdraw the mDNS advert on shutdown (best-effort)."""
    global _zeroconf
    if _zeroconf is not None:
        try:
            if _zc_info is not None:
                _zeroconf.unregister_service(_zc_info)
            _zeroconf.close()
        except Exception:
            pass
        _zeroconf = None


# ---------------- main ----------------
async def on_spot(spot, cluster_name):
    add_spot(spot, cluster_name)


async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    global _cty, _worked, _flex, _main_loop, _telnet_feed
    _main_loop = asyncio.get_running_loop()
    load_qrz_cache()  # initial load before any spots come in
    load_ja_pref_cache()  # JA prefecture cache for the WAJA pill
    try:
        _cty = CtyDat(str(CTY_DAT_PATH))
        log.info("cty.dat loaded: %d entities, %d prefixes", _cty.entity_count, _cty.prefix_count)
    except Exception as e:
        log.warning("cty.dat load failed (DXCC enrichment disabled): %s", e)
    try:
        dxmarathon.load()   # official CQ DX Marathon 346-entity / 40-zone list
        _worked = WorkedState(str(LOGBOOK_PATH))
        # Share Grayline's QRZ-derived JA prefecture cache so the WAJA scores grid
        # can resolve prefecture for FT8 QSOs that carry no ADIF STATE (e.g. JH0RNN
        # -> Niigata), matching what the live roster pill already shows. The ctor
        # already ran one reload(), so rebuild now that the cache is attached.
        _worked.ja_pref_lookup = _ja_pref_cache
        _worked.force_reload()
        _rebuild_marathon()   # current-year Marathon worked sets from the logbook
        _rebuild_wae()        # lifetime WAE worked/confirmed sets for the roster pill
    except Exception as e:
        log.warning("worked_state load failed (worked-status disabled): %s", e)

    def worked_state_reload_loop():
        while True:
            # Check every 30s. reload() is mtime-gated — when nothing changed it's
            # just 3 stat() calls and an early return, so frequent checks are
            # nearly free; the full re-merge only runs when a source file actually
            # changes (a QSO logged, QRZ/LoTW pull). Keeps the searchable log /
            # award sets within ~30s of a fresh QSO instead of up to 5 min.
            time.sleep(30)
            # Daily gridzilla_ffma_fetch.py cron rewrites data/ffma_rarity.json;
            # pick it up here (mtime-gated, ~free when unchanged).
            _maybe_reload_ffma_rarity()
            if _worked:
                if _worked.reload():
                    # If anything actually reloaded (mtime changed on either
                    # the QRZ JSON or the local Grayline ADIF), re-evaluate
                    # worked-state-derived fields on every cached spot so
                    # award pills reflect the freshest worked/confirmed data.
                    # Otherwise stale dxcc_band_status etc. baked in at
                    # ingest time would persist until each spot ages out.
                    _rebuild_marathon()   # keep Marathon year-sets in lockstep
                    _rebuild_wae()        # keep WAE sets in lockstep (before cache refresh uses them)
                    _refresh_cache_worked_status()
                    log.info("worked_state reloaded — cache statuses refreshed")

    def lotw_fetch_loop():
        """Periodic incremental pull of LoTW confirmations. Each tick appends
        new records to lotw_qsl.adi; the worked_state_reload_loop tick that
        follows picks up the file mtime change and re-merges into worked-state."""
        log.info("LoTW fetch loop armed (interval=%ds)", LOTW_FETCH_INTERVAL_SEC)
        # First tick: short delay so we don't fire concurrently with other
        # startup work (cty.dat load, worked-state initial merge).
        time.sleep(60)
        first = True
        while True:
            ok, n, msg = _do_lotw_fetch_once()   # shared with /api/sync/lotw
            if not ok:
                log.warning("LoTW: %s", msg)
                if "auth rejected" in msg:
                    return  # bad creds — stop the loop until restart (original behavior)
            elif n > 0:
                _sync_reload_after_fetch()        # surface new confirmations immediately
                log.info("LoTW: %s — worked-state refreshed", msg)
            elif first:
                log.info("LoTW: first tick — no new confirmations")
            first = False
            time.sleep(LOTW_FETCH_INTERVAL_SEC)

    # SDC / DX-cluster telnet feed: standard DX Spider node that re-broadcasts
    # GrayLine's filtered local spots (see add_spot). Started on the event loop
    # so broadcast_spot() writes from the same thread add_spot runs on.
    if TELNET_FEED_ENABLED:
        _telnet_feed = telnet_server.TelnetServer(
            host="0.0.0.0", port=TELNET_FEED_PORT, node_call=TELNET_FEED_NODE)
        await _telnet_feed.start()

    lotw_activity.start_background_refresh()   # loads cache instantly, refreshes if >7 days stale
    threading.Thread(target=serve_http, daemon=True).start()
    start_mdns_advertisement()   # publish http://<mdns_name>.local on the LAN
    threading.Thread(target=purge_loop, daemon=True).start()
    threading.Thread(target=qrz_cache_reload_loop, daemon=True).start()
    threading.Thread(target=qrz_lookup_worker, daemon=True).start()
    threading.Thread(target=worked_state_reload_loop, daemon=True).start()
    threading.Thread(target=psk_heard_loop, daemon=True).start()   # PSKReporter "who heard me" eye
    # peer_copies: "who within PEER_RADIUS_MI also copied this?" — PSKReporter MQTT
    # firehose filtered to local receivers; the control group for "is it me or the band?"
    if HOME_LATLON:
        _peer_sq = _nearby_grid_squares(HOME_LATLON, HOME_GRID, PEER_RADIUS_MI)
        peer_copies.configure(HOME_LATLON, PEER_RADIUS_MI, CALLSIGN,
                              _peer_sq, maidenhead_to_latlon, haversine_miles)
        peer_copies.start()
        log.info("peer_copies: started — %.0fmi radius of %s, %d pre-filter squares",
                 PEER_RADIUS_MI, HOME_GRID, len(_peer_sq))
        if PEER_SPOTS_ENABLED:
            threading.Thread(target=_peer_spot_loop, daemon=True).start()
            log.info("peer-spots: synthesizing Live-view spots from local-peer receptions (source PEER)")
    threading.Thread(target=dxcc_rarity_refresh_loop, daemon=True).start()
    threading.Thread(target=clublog_matches_refresh_loop, daemon=True).start()
    threading.Thread(target=adxo_refresh_loop, daemon=True).start()
    if LOTW_FETCH_ENABLED:
        threading.Thread(target=lotw_fetch_loop, daemon=True).start()

    client = dxcluster.DXClusterClient(
        host=GOCLUSTER_HOST,
        port=GOCLUSTER_PORT,
        callsign=CALLSIGN,
        on_spot=on_spot,
        name="GOCLUSTER",
        login_commands=LOGIN_COMMANDS,
    )

    # Flex integration:
    # Phase 1 — connect, subscribe to slice updates, expose /active_bands
    # Phase 2 — band-filtered panadapter injection: any non-FT spot whose
    #   band has an active slice gets queued, then pushed to the radio at
    #   a rate limit (FLEX_INJECT_RATE_SEC) that keeps the API channel
    #   well clear of the audio-DPC saturation point.
    flex_task = None
    flex_inject_task = None
    global _flex_inject_queue
    if FLEX_ENABLED:
        _flex = flexradio.FlexRadioClient(host=FLEX_HOST, port=FLEX_PORT)
        _flex_inject_queue = asyncio.Queue(maxsize=1000)
        flex_task = asyncio.create_task(_flex.run())
        flex_inject_task = asyncio.create_task(flex_inject_worker())

    # WSJT-X UDP listener: ingests local FT8/FT4 decodes as WSJTX-LOCAL
    # spots (priority-ranked above external sources) and tracks per-client
    # dial state for click-to-tune audio-offset math.
    wsjtx_task = None
    if WSJTX_ENABLED:
        wsjtx_task = asyncio.create_task(wsjtx_listener_task())

    # N1MM / SDC-Connectors QSO-logged listener: marks stations worked in real
    # time when you log a contest QSO in N1MM or SDC (reuses the WSJT-X ingest
    # pipeline). Lets award pills flip live during a contest run.
    n1mm_task = None
    if N1MM_ENABLED:
        n1mm_task = asyncio.create_task(n1mm_listener_task())

    try:
        await client.connect()
    finally:
        stop_mdns_advertisement()
        for t in (flex_task, flex_inject_task, wsjtx_task, n1mm_task):
            if t and not t.done():
                t.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
