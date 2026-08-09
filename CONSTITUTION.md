# The Grayline Constitution

Grayline is a headless, award-aware DX-cluster consumer built for one operator's
shack first, then generalized. It has grown mostly through AI-assisted
development (Claude Code), which means its coherence can't rely on a single
person holding every decision in their head — it has to be *written down*. This
document is that contract.

It exists for a specific reason: Grayline is full of hard-won invariants that are
**easy to "fix" back into bugs** if you don't know why they're there. The
distance-from-the-spotter model, the local-wins-then-hands-off rule, the
worked-vs-confirmed split — each of those looks like it could be simplified until
you understand the case it's defending against. This Constitution names those
rules so that neither a well-meaning contributor nor a stray agent quietly
reverts one. If a change violates an article here, the change is wrong, not the
article — unless the operator amends the article first (see *Precedence &
Amendment*).

The deep "why" behind Parts I–II lives in
**[docs/theory-of-operation.md](docs/theory-of-operation.md)**. This document is
the binding summary; that one is the reasoning.

---

## Part I — What Grayline Is (Identity & Scope)

**Article 1 — Consumer and display layer, never a logger.**
Grayline *consumes* validated spots, *enriches* them, and *displays* them with an
award scoreboard. It is **not** a logger and **not** a spot producer of record.
Your loggers (WSJT-X, N1MM, station logbook, QRZ, LoTW) stay authoritative.
Grayline **reads from your logs and never writes back to them.** Keeping the log
correct is the logger's job; that boundary is deliberate and permanent.

**Article 2 — Personal shack first, generality second.**
Grayline was built for a specific operator's grails (FFMA, 6 m DXCC, low-band
DX) and generalized afterward as a courtesy — not as its mission. Generality is
welcome where it costs nothing, but "make Grayline a general-purpose _____" is
out of scope by default. Scope-expanding requests are declined by pointing here,
not by relitigating each one.

**Article 3 — Not a competitor to GridTracker; a different segment.**
Grayline is not positioned against GridTracker/GT2 or any other tool — it serves
a narrower, more opinionated slice (the serious per-band/per-award DXer running
headless). Where Grayline mines upstream open source, it does so with attribution
(see [NOTICE](NOTICE)). Where a feature is generally useful beyond Grayline's
niche, the preferred path is to feed it *toward* the broader tools, not to grow
Grayline into one.

**Article 4 — Anti-broadcast, not anti-share.**
Grayline is public and BSD-licensed on purpose, and sharing it with an individual
operator who'd benefit is welcome. Actively *broadcasting* or promoting it is
not a project goal — being findable is enough. This is a deliberate stance, not
neglect; contributions and forks are fine, marketing pressure is not the point.

**Article 5 — AS-IS, and it can key your transmitter.**
The optional FlexRadio integration commands tuning and can initiate transmit.
A bug or bad state could key the rig, move it out of band, or tune into a bad
load — with an amp in line, that risks real damage. Grayline ships **AS-IS with
no warranty** ([LICENSE](LICENSE)). TX-capable code paths are held to a higher
bar of caution than display code, and the operator's physical safety interlocks
are never assumed away.

---

## Part II — Inviolable Product Invariants

These encode the design. Change the code that implements them only if you can
show the invariant still holds afterward.

**Article 6 — Distance is measured from the spotter, not the DX.**
The single most important design decision. A spot's relevance is "did a receiver
*near me* just hear this?" — because a co-located spotter is a reference receiver
for my own propagation. Any change that reintroduces DX-distance ranking as the
primary signal breaks the reason Grayline exists.
*(theory-of-operation §2)*

**Article 7 — Nearest-spotter-wins is sticky.**
A spot's stored distance is the **nearest** spotter ever seen for it, not the
most recent. A later, farther report refreshes recency (still active) but must
**not** push the spot back outside your radius. Liveness and distance are
separate facts. *(theory-of-operation §2)*

**Article 8 — Local wins while live, then hands off.**
> **Local always wins. The moment it stops winning, someone else can still spot it.**

A live local decode (your WSJT-X, your skimmer) is the truth: highest precedence,
precise frequency, click-to-tune that matches the live decode. Nothing overwrites
a *live* local decode. But the instant local *ceases* to win, the spot must
neither vanish nor freeze — it **hands off** to whoever else still hears it, at
the correct live frequency. A cache entry's **liveness (is it recent?) and its
data (freq, source, tune target) are not the same thing**; never keep a stale
local entry "alive" by stamping someone else's timestamp on it — that
manufactures a fresh-looking zombie pointing at a dead frequency. Re-read this
article before any dedup/precedence change. *(theory-of-operation §6)*

**Article 9 — Grid never regresses to blank.**
A grid rides only in an FT8 **CQ** or grid-reply; mid-QSO decodes carry none.
The **effective grid** never regresses: this decode's grid wins (so rovers
update), else the last decoded grid, else the QRZ-cached grid. A live decode
beats a cached value, but a grid-less decode never erases a known grid.
*(theory-of-operation §6)*

**Article 10 — Worked ≠ confirmed, and confirmation *source* is tracked.**
"Worked" and "confirmed" come from **different sources** and are never collapsed.
Grayline tracks *how* each QSO was confirmed — **LoTW / paper card / eQSL** —
because award programs disagree (ARRL takes card but not eQSL; Triple Play takes
LoTW only; CQ takes all three). One flattened "confirmed" flag would miscount.
The **LoTW mirror is the confirmation truth**, not QRZ's flags — QRZ can miss
contacts LoTW confirms. *(theory-of-operation §4)*

**Article 11 — Confirmed DXCC entity is ground truth.**
Where a confirmation carries a resolved DXCC entity number, that is the truth;
do **not** override it with a `cty.dat` re-derivation. `cty.dat` fills gaps and
enriches unconfirmed spots — it does not get to relabel a confirmed QSO. (A stale
`cty.dat` exception once invented a phantom entity by doing exactly this.)

**Article 12 — Per-band award scope, ARRL by default.**
"Needed" is band-dependent: **HF → DXCC×band**, **6 m → both DXCC×band *and*
grids**, **2 m and up → grids (VUCC)**. Mode-specific DXCCs (CW/Phone/Digital)
are tracked **entity-level, any band** — the real ARRL grain, not band×mode
(which is no award at all). ARRL scopes ship **on by default**; CQ (WAZ) and JARL
(WAJA) are **opt-in**. Don't collapse the per-band scopes into one flat "needed."
*(theory-of-operation §5)*

**Article 13 — Worked-state is derived, never a stored "clear."**
The worked/needed model is recomputed from the log sources on every reload. There
is **no** naive "clear the log" or persistent worked-flag store to drift out of
sync — the sources are the truth and the state is a projection of them. Never add
a manual clear that could desync the projection from its sources.

---

## Part III — How Grayline Is Built (Practice)

**Article 14 — Evidence over assertion.**
Verify against the source; don't recite from memory or habit. Read the line
before you call it a bug; check the file before you claim its contents; pull the
real number before you quote it. Confidence is not evidence.

**Article 15 — Demonstrated fixes, and validate before you destroy.**
A fix is backed by a real reproduction against real data, not by argument. Before
any destructive rebuild (`--reset`, overwrite, prune), **pull to a temp copy and
diff against the authoritative source first.** There is no test suite — the
theory-of-operation invariants and real logs are the oracle, so exercise them.

**Article 16 — The operator outranks the agents.**
Grayline is AI-built, but the operator's call and the operator's stated memory
win over an agent's partial-evidence reinterpretation. When agent inference and
operator memory conflict, surface the conflict — don't silently "correct" the
operator. TX safety, award truth, and scope are the operator's to decide, never
automated away.

**Article 17 — Let the computer do the math.**
Prefer parameterized truth (compute the WPX prefix, the grid distance, the DXCC
resolution) over hand-maintained lookup lists an operator must babysit. If a fact
can be derived, derive it.

**Article 18 — Mine, don't adopt.**
Port the *correct logic* from upstream open source and trim it to Grayline's
setup; attribute it in [NOTICE](NOTICE). Do **not** inherit a dependency's
generic config layer, abstractions, or scope just to reuse one algorithm. Reused
code clones live in `vendor/` for reference and are never shipped wholesale.

**Article 19 — Quiet competence; no manufactured drama.**
Answer what's asked; don't overwhelm or brag. When something breaks or someone
goes quiet, default to the boring explanation ("people are busy," "the branch was
stale") before inventing a story. Report outcomes plainly — including failures.

**Article 20 — Git discipline.**
Branch before working on `master`; commit before a rebase; merge often; stash
before a history rewrite; validate before a destructive pull. Never edit the
authoritative NAS copy directly. Secrets (`secrets.json`, `config.json`) are
gitignored — only their `*.example` templates are committed; never commit a key.

---

## Precedence & Amendment

- **Precedence.** When a conflict arises: **the operator** decides; then **this
  Constitution**; then the code. Code that contradicts an article is a bug to
  fix, not a precedent to follow.
- **Amendment.** Articles change by the operator amending *this document first*,
  then the code — not by a commit quietly diverging from it. An article that has
  earned an exception should be rewritten to describe the new rule, so the next
  reader (human or agent) still finds a truthful contract.
- **When in doubt**, re-read [docs/theory-of-operation.md](docs/theory-of-operation.md)
  and [AGENTS.md](AGENTS.md). If the answer isn't there, ask the operator rather
  than guess.
