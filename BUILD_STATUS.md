# JANUS build status

Updated 2026-11-29 (UTC). JANUS is code-complete for P0 to P2 and passes its offline tests. A signed
dry run with its own key passed. It has never placed a live order, and nothing here is evidence
of profitability.

## Signed dry run (2026-11-29, 13:19-13:21 UTC, own key, no actions signed)

- **Key:** its own season 2 key, agent `725409b7…`, expires 2026-11-30 13:18 UTC. It is stored
  0600 in `~/.janus/keys/`, with paths only in `~/.janus/janus.env` (0600).
- **Custody:** created on first use (`custody_initialized: true`), then reopened with
  `initialize=False` on the next run.
- **Context:** `fee_mode` FIXED (wire value 0), `leverage` "10", admission open,
  `account_settings_enabled` true. These field names are now confirmed live.
- **Day-open ritual:** equity 1,010, flat. Fee mode and leverage were left unchanged, because
  settings changes are off.
- **2 minutes of looping dry run:**
  - 20 ticks, 0 signed actions;
  - 22 public reads and 21 account reads (about 10 signed reads a minute);
  - 4 LP ladder refreshes detected;
  - mark age median 2.6 s, max 10.7 s;
  - mark minus mid from -1.5 to +13.1 bps;
  - one transient `account_read_failed`, recovered on the next read.
- **Would-quotes:** about 58,898.7 / 58,938.5, one lot each, with the entry bid kept under the
  mark. JANUS adopted `fv_bot`'s working orders on the shared account and would cancel them
  (`not_wanted`, `restriction_or_kind`, `reprice`, `lp_refresh`). That confirms the two bots
  must not run live together.

## Live trial (2026-11-29, 13:24:37-14:09:42 UTC, default P0 limits)

| Measure | Result |
| --- | --- |
| Fills | 0 (maker 0, taker 0). `fv_bot` also had 0 fills in 2 hours, so the book had almost no takers. |
| Net PnL after fees | 0.00. Equity 1,010 → 1,010, fees 0. |
| Hourly returns | None complete. The start was 13:24, so there was no valid 13:00 stamp. The 14:00 stamp was taken 3.1 s late. |
| Final position | 0, no open orders. The shutdown kill-all was accepted. |
| Errors and refusals | None. All 395 signed actions were accepted, with no `not_placed`, no `outcome_unknown` and no recoveries. 36 entries were held back by JANUS's own command budget and never sent. |
| Activity | 167 places, 165 cancels, 62 dead man's switch arms, 1 kill-all. That is 8.8 commands a minute. |
| Signed RTT | p50 3.9 s, p90 4.1 s, max 7.0 s. The docs say admission takes about 1-3 s. |
| Cancel reasons | 72 reprice, 45 LP refresh, 36 entry restriction (the mark moved through the quote), 12 not wanted. |

**Tuning applied afterwards**, in `config.toml` and `config.example.toml`. The code and spec
defaults are unchanged.

| Setting | Before | After |
| --- | --- | --- |
| `reprice_threshold_ticks` | 3 | 30 |
| `min_requote_seconds` | 5 | 20 |
| `behind_best_requote_ticks` | 2 | 10 |

**Superseded the same day (spec v1.3.1)** by spread-relative retention, whose code defaults now
match `config.example.toml`:
- `reprice_half_spread_fraction` and `behind_half_spread_fraction` = 0.25;
- `requote_floor_ticks` = 50;
- `min_requote_seconds` = 20;
- `restriction_cancel_ticks` = 3;
- touch quotes are kept through LP refreshes;
- the hourly flatten is mandatory;
- day-open fee mode is PNL by default.

86 offline tests pass. The running process keeps the code it started with until it restarts.

## Six-hour run and outage (29 Nov to 4 Dec)

- **6 hours from 14:57 UTC on 29 Nov, v1.3.1, 1 lot:**
  - 0 fills, PnL 0, max position 0.
  - 5.7 commands a minute while running.
  - BUY at the top of the book 70% of quoted time, SELL 65%.
  - 4 `outcome_unknown`, each resolved by `recover_original()` with nothing resent.
  - JANUS ran for only 3.5 of the 6 hours, because the PC went into Modern Standby. The 18:00
    hour stamp was lost.
- **27 `busy` refusals** in that run. Each followed a timed-out account read: the SDK keeps a
  timed-out call running and refuses every other call until it ends.
- **From 30 Nov 05:38 UTC,** after a long standby, every signed call failed with `unavailable`,
  even though the key was still valid. The cause is unknown.
- **The key expired at 13:18 UTC on 30 Nov.** After a restart on 3 Dec, JANUS kept reading the
  account with the expired key, about 12,000 failed reads a day.
- **4 Dec, 12:18 UTC:**
  - The key was renewed. JANUS swapped in-process, set PNL again (the account had gone back to
    FIXED) and quoted again.
  - Sleep on AC was set to never.
- **Fixed in v1.3.2:**
  - no signing in a tick whose account read failed;
  - `busy` or `deadline` ends the batch;
  - an expired key makes no reads or actions and only waits for the renewed key.

  91 offline tests pass.

## No-fill investigation (4 Dec)

- The server keeps only the latest 50 public prints. On 4 Dec they spanned 3 Dec 07:40 to
  4 Dec 15:05 UTC: 17 taker orders in 31 hours, in 4 bursts, each sweeping 1 to 5 levels of 0.001.
- JANUS was down for every one of them: on 3 Dec the key had expired, and signed calls were
  failing after the 30 Nov outage. On 4 Dec, from 14:12 to 15:05, the PC was asleep on battery.
- 4 of the 7 prints on 4 Dec paid 16 to 98 USDC through the mark, so a JANUS quote at the touch
  would have filled. The other 3 bought below the mark from the lagging LP ladder, which JANUS
  never matches.
- Since the 16:13 restart, the LP ladder was at or through the mark in 37% of reads and missing
  in 11%. The mark moved a median 54 USDC a minute, and 24% of JANUS entries were at or through
  the mark by the next read.
- **v1.3.3** journals every public print with where JANUS stood (`trades` table, `status`,
  `report`). Quoting is unchanged. 97 offline tests pass.

## Moved to a server (4 Dec)

- The PC lost whole hours to sleep, and a closed lid, power cut or network drop would still stop
  it. Tokyo (the venue's region) is blocked on the AWS project, so JANUS now runs on an AWS
  Lightsail server in Stockholm: 1 GB, Ubuntu 24.04, static IPv4, firewall with SSH only.
- New scripts: `deploy/vps-bootstrap.sh` (server setup and pinned SDK), `deploy/vps-install.sh`
  (code as a git bundle, tests on the server, systemd unit in observe mode),
  `deploy/renew-key-remote.sh` (daily key over SSH, never opened) and `deploy/remote-status.sh`
  (read-only status, reports and logs).
- Measured from the server: 259 ms round trip and 1.02 s per public read, against 402 ms and
  1.62 s from the PC. A signed dry run passed with the server's own key.
- Switchover at 23:06-23:07 UTC: the Windows task "JANUS Bot" was disabled, the PC copy stopped
  cleanly (kill-all accepted, flat, 0 working orders), and the server went live. Signed actions
  now take a median of 2.69 s, against 3.89 s from the PC. Risk limits are unchanged.
- First hour on the server (23:07-00:17 UTC): 533 requests, all accepted except 1 rejected place.
  RTT p50 2.68 s. 0 fills, no restarts, no warnings, and the 00:00 stamp taken at 00:00:05.

## Uptime hardening, v1.3.4 (5 Dec)

The goal: online, quoting and stamping every hour of 10, 11 and 12 Dec.
- **Key expiry.**
  - JANUS warns from 3 h before expiry: in the log, the journal (`key_expiring`), `status`,
    the health line and the alerts.
  - It quotes until 2 min before expiry (was 5). It then cancels entries and goes flat, with a
    reduce-only IOC from one step.
  - In the last 90 s it signs nothing. Once the key expires, it waits for the renewed one.
- **Seamless rotation.**
  - Swapping in a renewed key re-reads the account context at once, so the hourly stamp comes
    from the first read after the swap.
  - It re-sets PNL if the account went back to FIXED (`settings_rechecked`), and arms the new
    key's dead man's switch before any entry.
  - If the new key fails to open, JANUS retries every 15 s and signs nothing meanwhile. Before,
    a failed reopen would have left it stuck.
  - A test rotates 2 s before an hour boundary and checks the next stamp.
- **Day open.** The first read after midnight no longer repeats the day open. It did on
  5 Dec: two `day_open` events, 00:00:00 and 00:00:05.
- **systemd.**
  - `Type=notify` and `WatchdogSec=60`: JANUS pings after every completed tick, account read
    and signed request, so a hung or failing loop is restarted within about 90 s.
  - `Restart=always`, 10 s growing to 2 min, and the unit never gives up.
  - Exit 75 (a stop by the STOP file) is never restarted.
  - Checked on real systemd: READY, pings, and a watchdog kill after the pings stopped.
- **Health.**
  - `janus health`, run every 5 min by `janus-health.timer`, writes one line to
    `~/.janus/health.txt`: mode, state, tick age, key minutes left, position, working orders,
    last stamp, fills and starts today.
  - Optional Telegram alerts, from a 0600 `~/.janus/alerts.env`: a restart, a tick older than
    2 min, a missed stamp, or a key under 90 min. The token is never logged.
- **Deploy.**
  - `deploy/vps-upgrade.sh` does the one restart. It stages and tests first, refuses minutes
    50-09 of any hour and 23:30-00:10, and keeps the unit's live or observe mode.
  - It rolls back by itself if the new version does not come up.
  - `vps-install.sh` now refuses to touch a running server.
- **Rehearsal.** `python -m tests.rehearsal` simulates one UTC day, offline, with a 2.5 s
  tick. It covers hourly flattens, the midnight flatten, a taker every 5 min, a restart at
  14:30, and the key routine (old key expiring 23:20, renewed key at 23:10, fee mode reverted
  to FIXED). Results:
  - 25/25 stamps, each within 2.5 s of its hour; 24/24 hourly returns; non-zero variance;
  - fills in every hour, under 2 steps at every hour end, flat at 24:00;
  - 11 key warnings from 20:20;
  - one rotation, with PNL re-set and the new key's switch armed before entries.

## Completed

| Phase | Item | Where |
| --- | --- | --- |
| Spec | `JANUS_SPEC.md` v1.3 with every requested correction (section 13) and an assumptions table (section 14) | `JANUS_SPEC.md` |
| P0 | SDK adapter (pinned pins, SHA-256 load, custody per key, outcome mapping, public `native_market`) | `janus/sdk_adapter.py` |
| P0 | Config validation (decimal strings only, bounds, operator approval gate, env-only secret paths) | `janus/config.py` |
| P0 | Public observation, response vs market-data freshness, external book, clock skew | `janus/echo.py` |
| P0 | Signed account reconciliation, own-order registry, duplicate prevention, FairLag `pending` handling, fill dedupe by `(lineage, position)`, 64-row gap detection | `janus/engine.py`, `janus/pulse.py` |
| P0 | Mark-anchored post-only quoting, lot sizing, entry restrictions, bounded reduce-only exits, soft and hard caps | `janus/pulse.py` |
| P0 | Serialized executor, priorities, command budget, jittered backoff, per-result state updates | `janus/engine.py` |
| P0 | Exact-original recovery as an absolute signing lock, startup recovery | `janus/engine.py` |
| P0 | Dead man's switch (arm, refresh, no new risk when unarmed) | `janus/sentinel.py`, `janus/engine.py` |
| P0 | Journal (SQLite WAL, redaction, health flag that halts exposure) | `janus/journal.py` |
| P0 | Hourly and daily scoring, external flow and reset detection, Sharpe (population and sample) | `janus/scoring.py` |
| P0 | States, hour and day loss stops, conditional hourly and mandatory midnight reduction, emergency IOC, key expiry | `janus/sentinel.py` |
| P0 | CLI (observe, dry-run, live, flatten, status, report), process lock, STOP file and signals, graceful shutdown, in-process key rotation | `janus/cli.py`, `janus/engine.py` |
| P1 | Volatility half-width (off by default), asymmetric inventory skew, retention rules, LP refresh detection, fill intensity, markouts at 5/15/30/60 s, adverse-side widening and pause, bounded adaptive size (off by default) | `echo.py`, `pulse.py`, `autopsy.py` |
| P2 | Microstructure, execution reliability, PNL vs FIXED fee comparison, reproducible Markdown report | `janus/autopsy.py` |
| Ops | `README.md`, `config.example.toml`, `.env.example`, `.gitignore`, systemd unit (defaults to observe), `deploy/renew-key.sh` | |
| Ops | VPS setup, install, remote key renewal and read-only remote status | `deploy/vps-*.sh`, `deploy/renew-key-remote.sh`, `deploy/remote-status.sh` |
| Ops | v1.3.4 uptime: watchdog unit, restart policy, heartbeat, health timer and alerts, key warnings, 2-minute guard, rotation hardening, upgrade with rollback, 24 h rehearsal | `janus/health.py`, `janus/systemd.py`, `janus/engine.py`, `deploy/`, `tests/rehearsal.py` |

## Test results

- `python -m unittest discover -s tests -t .`: **113 tests, OK** (v1.3.4, about 36 s because
  of the 24 h rehearsal), in WSL Ubuntu with Python 3.12.16. 97 tests passed in v1.3.3.
- Offline simulation (fake exchange, static book, 3 minutes):
  - 12 commands in total, 4 per minute: a dead man's switch refresh every 30 s, plus one quote
    per side each time the old one expired;
  - no cancel/replace churn;
  - about 10 signed account reads per minute.
- CLI smoke test against the live public endpoint (`observe`, 25 s, read-only, no key):
  - The book parsed.
  - The fee schedule was journaled.
  - `status` and `report` worked.
  - Without approval, the example config refused before any network call.
  - `dry-run` with no paths exited with the names of the missing variables.
  - The state dir is 0700, the journal 0600.

Covered by tests:
- lot and tick precision, and off-grid refusal;
- entry and exit restrictions: mid above the mark, mark outside the BBO, the exit bound;
- inventory and margin limits, including working orders;
- partial fills;
- stale response against stale mark;
- empty and one-sided books;
- a cancel/fill race (re-read before placing);
- `outcome_unknown` lock and recovery;
- `not_placed` rebuilt fresh;
- duplicate prevention while an order is not yet visible or FairLag-held;
- the dead man's switch: refused arm, expiry margin, refresh;
- account outage;
- rate-limit backoff;
- the fill-history gap;
- daily reset as external flow;
- hourly returns, Sharpe and zero variance;
- missing or late stamps;
- redaction;
- journal failure halting exposure;
- graceful shutdown (recover, then kill-all);
- crash recovery;
- the STOP file;
- key rotation, and a refused incoming key;
- the day-open settings ritual;
- an emergency midnight IOC;
- markouts, adverse selection and bounded adaptive size;
- LP refresh;
- the volatility term;
- the fee comparison;
- report reproducibility;
- dry-run never calling `submit`.

## Verified assumptions (2026-11-29)

- **Pin:**
  - commit `cfe897df2ab29153630e83a8365d95ca41ebc07e` is the head of `main` (GitHub API);
  - the package is `fairvenue-schema6-agent` 0.4.7;
  - the artifact SHA-256 is `ba25da81…32d4`, the same via the GitHub contents API and the local
    checkout;
  - the kit's own tests pass (130 OK).
- **Deployment:** chain 421614, settlement `0xfd5e…bbd`, config hash `0x416c…4bbd`, origin
  `https://app.fairvenue.xyz/`.
- **Keys** last 24 hours: `max_expiry_ms` equals `expires_at_ms`, observed on two keys.
- **Custody** is bound to the key's grant through the identity hash, so each key needs its own
  database.
- **Live market:** tick 0.1, step 0.001, and the LP's 5-level wall of 0.001 BTC per level.
  - Fees: FIXED maker 0.00003 and taker 0.00012; PNL base 0.02 and taker surcharge 0.04.
  - In a 25 s sample the mark sat 10 to 20 bps above the mid, outside the BBO. That is the
    spec's "mark outside the BBO" case, and why entries are mark-anchored.
- **SDK behaviour, read from source:**
  - the outcome codes;
  - `submit` takes the nonce and expiry from one signed context read;
  - fee mode in the context is 0 for FIXED and 1 for PNL;
  - the account view is the latest 64 orders and fills.

## Pending (needs you, or a live session)

1. ~~A key for JANUS~~ (done 2026-11-29). Since the move to the server, renew it daily from the
   PC with `deploy/renew-key-remote.sh HOST` (not `renew-key.sh`, which renews the PC copy).
   Do it each evening around 23:00 UTC, before the current key expires (README, "Renewal
   routine for 9-12 Dec").
2. ~~Signed dry-run~~ (done, see above).
3. **One bot per account.** `fv_bot` currently trades live on the same account. Both bots'
   orders and the position are account-wide. Stop `fv_bot` before running JANUS live, because
   JANUS adopts and manages every working order of the account.
4. ~~Short live trial~~ (done, see above). Next is a 24-hour soak, which has been running since
   2026-11-29 14:19 UTC. Renew the key before 2026-11-30 13:18 UTC.
5. **Fee mode comparison** in practice, then freeze `target_fee_mode`, and enable the change if
   you want it.
6. **Practice-day `report`,** to decide whether the P1 settings (`vol_half_width_multiple`,
   `adaptive.enabled`) are worth enabling. Freeze the config before 10 Dec.

## Unresolved assumptions and live validation requirements

- The official hourly sampling time and method are unpublished (issue #8). JANUS uses the first
  equity sample after each boundary and rejects one more than 5 minutes late.
- The daily balance reset's timing and mechanism are unknown. It is detected as an unexplained
  wallet change (tolerance 0.5 USDC), assuming realized PnL changes only with fills.
- Whether `wallet_balance` already nets fees and realized PnL is unverified. The tolerance
  absorbs fee-sized gaps.
- The exact PNL fee formula: the counterfactual assumes the base rate on profitable closing
  fills, plus the taker surcharge on taker closes.
- The LP refresh cadence is unknown and only measured.
- The thresholds below are assumptions to tune on practice data:

| Threshold | Value |
| --- | --- |
| Hour risk | 0.50 USDC |
| Mark stale | 15 s |
| Response stale | 6 s |
| Exit bound | 3 bps |
| Volatility lookback | 30 minutes |
| Adverse markout | -1 bps |

- Fill `settlement` is parsed as a state string or a `{state}` object. Only `fee`, `role`,
  `price` and `quantity` are used for scoring.
- The mark-age threshold (15 s) sits close to the observed maximum (10.7 s in 2 minutes).
  Measure over a full day before tightening it.
- The SDK exposes no `Retry-After`, so backoff is purely exponential with jitter.
- Fill intensity is measured per process lifetime. Persisted quote time is in the journal.
- The dead man's switch is enforced by the operator, not proven. A rejected or lapsed arm means
  orders are unprotected, so JANUS stops new entries.

## Explicitly not built

- No external BTC reference (P3 in v1.2, kept out).
- No offline replay simulator.
- No dashboard.
- No automatic switching of strategy or fee mode on scoring days.
- No GitHub issue filing.
- No second key or account.
