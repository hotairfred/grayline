# WSJT-X Multicast + `grayline.local` (mDNS)

Two related conveniences for running Grayline alongside other WSJT-X consumers
(GridTracker, a second logger) and for reaching the dashboard without memorizing
the server's IP.

- **Multicast RX** — Grayline now *joins* a WSJT-X multicast group, so it hears a
  multicast UDP feed reliably instead of by luck.
- **mDNS advert** — Grayline publishes `http://grayline.local` on the LAN, so you
  can bookmark that instead of `http://192.168.x.y:8080`.

Both are **on by default** and both are **additive** — if you don't use multicast,
nothing changes; if `zeroconf` isn't installed, the mDNS advert is simply skipped.

---

## 1. WSJT-X multicast

### Why this exists

WSJT-X can send its UDP stream (decodes, status, heartbeat) in one of three ways:

| Mode | "UDP Server" address in WSJT-X | Who hears it |
|------|-------------------------------|--------------|
| **Unicast** | a single IP (e.g. `192.168.1.50`) | only that host |
| **Broadcast** | `255.255.255.255` or the subnet broadcast | everyone on the subnet |
| **Multicast** | a group like `224.0.0.1` | everyone who **joins the group** |

Multicast is the usual choice when you want **several** programs to consume the
same feed at once — e.g. GridTracker on one machine and Grayline on another.

The catch: a program only receives multicast if it explicitly **joins the group**
with `IP_ADD_MEMBERSHIP`. GridTracker does this. Older Grayline did **not** — it
just bound `0.0.0.0:2237`. On some systems a plain bind happens to receive the
`224.0.0.1` "all-hosts" group anyway (a kernel quirk), which is why it sometimes
"used to work" — but that behavior is not guaranteed and quietly disappears after
an OS update, a move into a container/VM, or a network-stack change. GridTracker
kept working (it joins); Grayline went deaf (it didn't).

**Now Grayline joins the group too**, so a multicast feed is received
deterministically, the same way GridTracker receives it.

### WSJT-X side (unchanged — this is the standard multicast setup)

`File → Settings → Reporting → UDP Server`:

- **UDP Server:** `224.0.0.1`
- **UDP Server port number:** `2237`
- **Outgoing interfaces:** tick your LAN interface
- **Multicast TTL:** `1` is fine for a single LAN (don't raise it unless you know
  you need the feed routed, which is unusual).

### Grayline side

Nothing to do for the common case — the defaults already join `224.0.0.1:2237`.

Config keys (all optional, in `config.json`):

```jsonc
{
  "wsjtx_listen_port": 2237,              // the UDP port (WSJT-X default)
  "wsjtx_multicast_groups": ["224.0.0.1"],// groups to JOIN; [] = unicast/broadcast only
  "wsjtx_multicast_iface": "0.0.0.0"      // interface IP to join on; 0.0.0.0 = kernel picks
}
```

- To go back to the **old unicast-only** behavior, set
  `"wsjtx_multicast_groups": []`.
- Using a different group (e.g. `239.255.0.1`)? List it:
  `"wsjtx_multicast_groups": ["239.255.0.1"]`.
- **Unicast and broadcast still work** regardless of this setting — joining a
  multicast group is purely additive. You don't have to choose.

### Confirming it works

On startup you'll see a log line per joined group:

```
WSJT-X: joined multicast group 224.0.0.1 (iface 0.0.0.0) on udp/2237
```

Then decodes should appear in Grayline as usual. If you want to watch the wire:

```bash
# on the Grayline host (needs tcpdump + privileges):
sudo tcpdump -ni any udp port 2237
# you should see packets from your WSJT-X host to 224.0.0.1
```

---

## 2. `http://grayline.local` (mDNS / Bonjour)

### Why this exists

So you can open **`http://grayline.local`** (or `:8080`) from any device on the
same network instead of looking up the server's IP. Grayline advertises itself
over mDNS (the same "zero-config" / Bonjour mechanism Apple devices, printers,
and Chromecasts use).

### One-time setup: install the optional dependency

mDNS uses the optional [`zeroconf`](https://pypi.org/project/zeroconf/) package.
It's listed in `requirements.txt`. Install it:

```bash
pip install zeroconf
# or, with the full set:
pip install -r requirements.txt
```

If `zeroconf` is **not** installed, Grayline just logs one line and skips the
advert — everything else runs normally, you simply reach it by IP.

### Config keys (optional, in `config.json`)

```jsonc
{
  "mdns_enabled": true,     // master switch
  "mdns_name": "grayline",  // publishes "<name>.local" -> use "grayline" for grayline.local
  "mdns_ip": ""             // "" = auto-detect the primary LAN IP (recommended)
}
```

Set `mdns_name` to something else if you run more than one instance on the same
LAN (e.g. `"grayline-shack"` → `grayline-shack.local`).

### Confirming it works

On startup:

```
mDNS: advertising http://grayline.local:8080/ -> 192.168.1.50
```

Then from any device on the same LAN:

```bash
ping grayline.local
# or just open http://grayline.local:8080/ in a browser
```

Client-side mDNS support:

- **macOS / iOS** — built in (Bonjour). Works out of the box.
- **Windows 10/11** — built in. Works out of the box.
- **Linux desktop** — needs an mDNS resolver (`avahi-daemon` + `libnss-mdns`,
  which most desktop distros already have). Headless/server Linux may not
  resolve `.local` names until you install those.
- **Android** — resolves `.local` in most modern browsers; some apps don't.

### Important: mDNS is link-local only

`.local` resolution uses link-local multicast (`224.0.0.251:5353`) which is **not
routed**. That means:

- ✅ Works for devices on the **same LAN/subnet** as the Grayline host.
- ❌ Does **not** work across a router/VLAN boundary.
- ❌ Does **not** work over **Tailscale/VPN** (no multicast). Over Tailscale,
  keep using the Tailscale IP (e.g. `http://100.x.y.z:8080`).

---

## Multi-homed hosts (LAN + Tailscale/VPN)

If the Grayline box has more than one interface (a LAN NIC *and* a
Tailscale/VPN interface), the auto-detect may pick the wrong one:

- **Multicast join** — set `"wsjtx_multicast_iface"` to the **LAN IP** of the host
  so the group join lands on the interface WSJT-X's traffic actually arrives on
  (otherwise the kernel may join on the VPN interface and miss the feed).
- **mDNS advert** — set `"mdns_ip"` to the **LAN IP** so `grayline.local` resolves
  to the address LAN clients can reach (not the VPN address).

On a normal single-NIC host, leave both at their defaults (`"0.0.0.0"` / `""`)
and auto-detect does the right thing.

---

## Upgrading an existing install (the "git pull and restart")

```bash
cd /path/to/grayline
git pull
pip install -r requirements.txt   # picks up the optional `zeroconf`
# restart Grayline however you run it (systemd unit, screen/tmux, etc.)
```

No config changes are required — the defaults enable both features. WSJT-X keeps
its existing multicast setup; Grayline now hears it, and `grayline.local` lights
up on the LAN.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---------|--------------------|
| No decodes from a multicast WSJT-X | Confirm the startup log shows `joined multicast group …`. Check WSJT-X "Outgoing interfaces" is ticked. On a multi-homed host set `wsjtx_multicast_iface` to the LAN IP. |
| Decodes work from one WSJT-X but not another | That instance is probably still set to **unicast** a different IP, or to broadcast on a different interface. Point it at `224.0.0.1:2237`. |
| `grayline.local` won't resolve | Is `zeroconf` installed? (`pip show zeroconf`). Is the client on the **same subnet** (not across a router / not over Tailscale)? On headless Linux clients, install `avahi-daemon` + `libnss-mdns`. |
| `grayline.local` resolves to the wrong IP | Multi-homed host — set `mdns_ip` to the LAN IP. |
| Name collision (another device already claims `grayline.local`) | Set a different `mdns_name`. |
| Want the old behavior | `"wsjtx_multicast_groups": []` disables the join; `"mdns_enabled": false` disables the advert. |
