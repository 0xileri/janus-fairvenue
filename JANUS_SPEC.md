# JANUS

Implementation specification v1.3 | 2026-11-29

v1.3 is v1.2 with the corrections listed in section 13 applied. If anything here conflicts with
the official rules or the pinned SDK source, those win. Section 14 lists every market parameter
JANUS treats as an assumption to validate.

**v1.3.1 (2026-11-29, after the live trial).** Where these points conflict with sections 6 and 7
below, they replace them.

| Area | Change |
| --- | --- |
| Entry price | Entries join the touch (external best ± `improve_ticks`) when it is strictly on the safe side of the mark. The place cap is mark ± `entry_min_mark_distance_ticks`, and the skewed reservation also caps it. The half-width formula is removed. |
| Retention | Behind-best and reprice cancels need a move of `max(requote_floor_ticks = 50, 0.25 * external half-spread)` and must wait `min_requote_seconds = 20`. A quote still at the touch is never repriced, and an LP refresh alone never pulls it. |
| Restriction hysteresis | A resting order is cancelled only once it is `restriction_cancel_ticks = 3` through the mark (exits: past their bound). |
| Hourly flatten | Mandatory: the last 180 s of every hour cancel entries and reduce toward flat. The IOC in the last 30 s fires at 2+ steps. |
| Fee mode | PNL by default, set at day open when flat with no working orders. Leverage stays opt-in. |

**v1.3.2 (2026-12-04, after the 30 Nov outage).** Two fixes:

| Area | Change |
| --- | --- |
| Failed account read | When an account read fails (including the re-read after a cancel), JANUS signs nothing that tick. After a read deadline the SDK keeps the old call running for up to 15 s and refuses every call as `busy`, and the account view is stale anyway. The next tick reads again. The dead man's switch covers working orders meanwhile. |
| Busy refusal | A `failed` result with reason `busy` or `deadline` ends the batch. Nothing was signed, and every later intent would be refused the same way. |
| Expired key | Once `expires_at_ms` passes, JANUS makes no public reads, account reads or actions. It journals `key_expired` once and waits for the incoming key. The only exception is exact-original recovery. The swap skips kill_all, because an expired key cannot sign, and orders older than the 90 s stop have already expired. |

**v1.3.3 (2026-12-04, after the no-fill investigation).** Measurement only. Quoting and risk
are unchanged.

| Area | Change |
| --- | --- |
| Public trade log | Each public read parses the latest prints (the server keeps 50). Each new print is journaled once in `trades` with a verdict for where JANUS stood on the maker side when it happened. `reached`: JANUS's best working order on that side was at or inside the taker's price. `behind`: the taker filled at better prices. `no_quote`: no order on that side. `blind`: the print came more than 30 s after the last good public read (PC asleep, reads failing). `not_running`: before this process started. JANUS's side comes from its own order state at each change, so it lags the book by up to one signed round trip. |
| Status and report | `status` shows today's prints and taker orders by verdict. `report` adds a "Public trades" section. Prints with the same time and taker side count as one taker order. |

**v1.3.4 (2026-12-05, uptime for the scoring days).** Quoting, sizes and loss limits are
unchanged.

| Area | Change |
| --- | --- |
| Key expiry | Warn from `key_warn_minutes = 180` before expiry: every 30 min, then every 5 in the last 30 (`key_expiring` in the journal and log, `status`, health line). Quote until `key_expiry_margin_seconds = 120` before expiry (was 300, now the minimum). Then REDUCE: cancel entries and go flat, with a reduce-only IOC from one step. Sign nothing in the last 90 s. |
| Rotation | After the swap: the next read includes the context, re-check the fee mode like day open (`settings_rechecked`, PNL re-set if the account reverted), and arm the new key's dead man's switch before any entry. A failed reopen retries every 15 s and signs nothing meanwhile. |
| Day open | The first read of a new day no longer resets a day open that already ran. |
| Liveness | `heartbeat.json` (0600) after every completed tick. systemd notify: READY at start; WATCHDOG after every completed tick, account read and signed request; STOPPING at shutdown. A tick that raises sends no ping. |
| Service | `Type=notify`, `WatchdogSec=60`, `Restart=always` (10 s to 2 min backoff, no start limit). Exit status 75 after a STOP-file stop, never restarted. |
| Health | `janus health`: one line (mode, state, tick age, key minutes left, position, working, last stamp, fills and starts today). Every 5 min from a timer. Optional Telegram alerts from a 0600 file: start or restart, tick older than 2 min, missed stamp, key under 90 min. Never logs the token. |

- Rules: https://fairvenue.xyz/hackathon/rules
- Key page: https://app.fairvenue.xyz/?setup=api-key#native-agent-key
- SDK: https://github.com/FairVenue/fairvenue-agent-kit

## 1. Mission

JANUS is a standalone BTCUSDC market-making bot for FairVenue's TS2 season 2 native TESTNET
(Arbitrum Sepolia, mock USDC). It aims for top maker volume while staying eligible on each UTC
scoring day: PnL > 0 and annualized hourly Sharpe > 1. A local research journal supports the
separate $255 contribution prize, which can stack with one trading prize. Only one trading prize
can be won per account.

Testnet only. JANUS never does any of the following:
- trade on a real-money venue;
- put an LLM in the live loop;
- use a second account;
- self-trade or wash trade;
- flood the API;
- add a directional overlay or a martingale;
- add any trading strategy other than the one described here.

Scoring days are 10, 11 and 12 December 2026 (UTC), each scored separately. In WAT (UTC+1) the
window runs from 10 Dec 01:00 to 13 Dec 00:59:59. Each scoring day starts with the same testnet
balance (about 1,000 mock USDC; always read it, never assume it). Only fills signed with a
season 2 bot key from "Create API key & download JSON" count. Pre-scoring API volume only breaks
ties. The event runs only with 50+ participants.

The objective is to maximize genuine maker filled notional, subject to:
- a positive day;
- Sharpe eligibility;
- tight inventory;
- uptime.

JANUS never trades just to make volume or to shape returns.

## 2. SDK pin, operator approval and credentials

Use Python 3.12 (3.11 at minimum) with `fairvenue-schema6-agent`, installed from
`experimental/native-testnet` and imported as `fairvenue_schema6`. Use only the standard library,
SQLite and that SDK. Never install the legacy root `fairvenue` V0 package, or any same-named
PyPI package, as the trading client.

Pin, verified against the official repository on 2026-11-29:

| Item | Value |
| --- | --- |
| Commit | `cfe897df2ab29153630e83a8365d95ca41ebc07e` (2026-11-28 22:49 UTC, "Update Agent Kit for December hackathon"), the head of `main` when verified |
| Package | `fairvenue-schema6-agent` 0.4.7 |
| Artifact | `experimental/native-testnet/fairvenue_schema6/deployments/arbitrum-sepolia-ts2.json` |
| SHA-256 | `ba25da81e3ebc9f6679a184993dbc4a64fd089684f54e174e8ad654b725232d4`, the same in the GitHub contents API and the local checkout |
| Deployment | chain 421614, settlement `0xfd5e17a1a722e0890669aa8c71a024ea4e4277bd`, config hash `0x416ca6d7eeae85857f387b55e829052eb6474065874774f299e09c0484364bbd`, `api_url` `https://app.fairvenue.xyz/` |

A newer reviewed commit of the same package (0.4.7 or later) replaces the pin only if the user
supplies it. After `git checkout --detach`, `git rev-parse HEAD` must equal the pin. Copy the
artifact to an owner-only path and load it with
`load_native_testnet_installation(path, expected_sha256=...)`. A hash mismatch fails closed.
Never pin `main` and never invent a hostname.

**Operator approval (kept from the SDK docs).** The SDK may connect only to a native API origin
and pins that the operator has separately approved. JANUS enforces this in config:
`approval.operator_approved = true`, plus a non-empty `approval.evidence` naming where the
approval was published (for example the operator's connection brief or hackathon setup page for
this exact origin and these pins). Without both, `observe`, `dry-run`, `live` and `flatten`
refuse before any network call. Offline tests and development never need it.

**Credentials.** The user creates keys in the browser. JANUS never creates, downloads, prints,
pastes or parses a key file. The SDK reads it.

| Environment variable | What it points to |
| --- | --- |
| `FAIRVENUE_BOT_KEY_PATH` | the current bot key, mode 0400 or 0600 |
| `FAIRVENUE_BOT_KEY_INCOMING_PATH` | optional renewed key waiting to be swapped in. The default is `incoming.json` beside the current key |
| `FAIRVENUE_INSTALLATION_PATH` | the pin file |
| `FAIRVENUE_CUSTODY_DIR` | a dedicated 0700 directory. Each key gets its own custody database at `<dir>/<agent id>/original.sqlite` |

**Custody, one namespace per key (correction to v1.2).** The SDK binds a custody database to
the key's grant, so a database can never serve a second key. A key's folder is created with
`initialize=True` only the first time that key is seen. On every later launch the folder exists
and `initialize=False` is used. An existing folder whose database is missing fails closed: it
is never recreated. Folders are never deleted. Rules that always hold:
- one process per key;
- one exclusive process lock per state directory;
- the SDK's own custody lock is held at all times.

**Key lifetime (verified on 2026-11-29).** TS2 keys expire 24 hours after creation, and
`max_expiry_ms` equals `expires_at_ms`, so a key cannot be extended. JANUS stops new risk 2
minutes before its key expires (5 minutes before v1.3.4). It swaps in a renewed key when one appears at the incoming path:
1. Resolve any pending original under the old key.
2. Kill all orders (skipped once the old key has expired, since it can no longer sign).
3. Retire the old key file, keeping its custody folder.
4. Reopen on the new key.

A refused incoming key (from another season or deployment) is set aside. The current key stays.
Once the key has expired, JANUS makes no reads or actions and only waits for the incoming key
(v1.3.2).

## 3. Native API rules

JANUS uses an adapter around the pinned SDK only, with method signatures confirmed in that
checkout.

- `snapshot()` returns the signed context, admission and `next_nonce`. It places no order.
- `account(with_context=...)` is a signed view. It returns:
  - wallet, reserved and locked margin;
  - realized PnL and funding paid;
  - the position and its entry price;
  - the latest 64 orders and fills;
  - the book and the mark, with `mark.observed_at_ms`;
  - `history` counts, without pagination;
  - fee mode and leverage, only from the context.

  JANUS persists every ACK and fill it sees. FairLag-held orders hide side, price and size.
- `submit(action, lifetime_ms=...)` signs one action. Only one signed request is in flight at a
  time. The queue holds intents, never pre-signed bodies, and each intent is revalidated against
  the newest state just before signing.
- Maker quotes are `LIMIT`, `GTC`, `post_only=true`. Prices and sizes are exact decimal strings on
  the live `tick_size` and `step_size`, re-read every snapshot and never hard-coded. Nothing is
  rounded silently, and off-grid input is rejected locally.
- There is no modify. To change an order, cancel it by its ACK `order_id`, reconcile `account()`,
  then place again.
- A `reduce_only` order must be sized at or under the reconciled position. The exchange refuses
  an oversized reduce-only order rather than clipping it. JANUS keeps at most one reduce-only
  order per side.
- `kill_all` runs on shutdown, on key rotation and on hard risk events, whenever admission allows
  it.
- `accepted` means journaled, not filled. Fills come only from `account()`. A cancel ACK never
  proves that no fill happened: the position is always re-read.
- `not_placed` reasons are definitive: `rejected`, `invalid_request`, `rate_limited`,
  `admission_closed`. JANUS handles the cause, then builds a fresh request. `rate_limited` gets a
  jittered exponential backoff, starting at 3 s and capped at 60 s. The SDK exposes no
  `Retry-After`, so none is honored.
- `outcome_unknown`, a timeout, a 5xx or an unverifiable reply keeps custody, and JANUS calls only
  `recover_original()`. It sends no second signed action and does not resend, reprice, re-sign,
  rotate keys or reset custody until recovery resolves. Recovery is an absolute signing lock.
- While admission is closed, only cancels and kill-all are signed. Reduce-only orders are also
  allowed when the only reason is `mark_lagging`. `funding_owed` allows cancels only. The reasons
  come from `last_context()["admission"]["reasons"]`.
- The public book comes from `POST /api/v1/info` with `{"type":"native_market"}` and the
  `X-FairVenue-Testnet-Deployment` header. No V0 WebSockets, `market_id` 0 or cookies are used.
- Margin: an order reserves `max(limit, mark) * size / leverage` at admission. Position margin is
  `size * mark / leverage`.
- Self-trade prevention cancels our incoming order if it would match our own resting order. Our
  bid never meets or crosses our ask, and that includes unresolved intents.
- Lifetimes:
  - GTC: `quote.gtc_lifetime_seconds`, default 90. It must be at least 10 s.
  - IOC, FOK, MARKET, fee mode, leverage and dead man's switch: 15 to 30 s (default 20). The
    server rejects a one-shot order that expires more than 60 s after admission.
- Dead man's switch: armed from the wall clock with a deadline 90 s ahead, refreshed every 30 s
  on the same queue. The signed context exposes no armed deadline, so an accepted arm counts as
  armed. A rejected arm protects nothing. Firing disarms it. After a failed arm, no new risk is
  placed until an arm is accepted.
- Priority, highest first:
  1. exact-original recovery;
  2. emergency cancel or kill-all;
  3. dead man's switch renewal;
  4. risk-reducing orders;
  5. cancels of obsolete quotes;
  6. new entry quotes.

**Rate limits (shared with every participant, from the kit docs):** about 600 signed reads a
minute, about 120 commands a minute in total, and 60 orders and settings a minute per account.
Each order costs three signed calls (context, admit, lookup). JANUS keeps its own command budget
(`risk.max_commands_per_minute`, default 10) well under these limits.

Loop cadence:
- public market poll every 2 to 3 s;
- account reconcile after every signed action and at least every 5 s;
- signed context every 60 s.

No busy polling.

Known hazards that JANUS codes around:
- the 64-row fill cap;
- an opaque `rejected` for a post-only order that would cross;
- edge cases in cancel and recovery;
- requests left unresolved mid-admit;
- a mark outside the BBO;
- empty books;
- a public trade tape that lags.

## 4. Architecture

One process with four engines. Every live action passes SENTINEL. AUTOPSY never signs.

```text
public native_market + signed account()
        -> ECHO (market state, freshness, volatility, LP refresh)
        -> PULSE (quotes, retention)
        -> SENTINEL (states, risk gate, invariants)
        -> serialized executor -> SDK adapter -> TESTNET
        -> journal (SQLite) -> AUTOPSY (markouts, fill intensity, reports)
```

Source layout: `janus/` contains `cli.py`, `config.py`, `models.py`, `sdk_adapter.py`, `echo.py`,
`pulse.py`, `sentinel.py`, `autopsy.py`, `scoring.py`, `journal.py`, `engine.py`, plus `tests/`
and `deploy/`. There are no other services or dependencies.

## 5. ECHO

Each snapshot carries:
- the mark, the external best bid and ask (our own resting quantity removed), and depth;
- tick and step, read again every time;
- the fee schedule;
- equity and inventory;
- UTC wall time, plus a monotonic clock for durations.

Mid and spread are used only for logging and for the "is the book two-sided" check.

**Fair value is the mark.** On scoring days the live reservation price never blends in mid or
an external BTC feed. Equity is marked to the oracle, so such blends can put a bid above the
mark, which is an instant unrealized loss.

**Two kinds of freshness (correction).** JANUS keeps them separate:
- *Response freshness* is how old our latest successful reply is, measured on the local
  monotonic clock from receipt. A reply older than `market.response_stale_seconds` (default 6 s)
  is stale.
- *Market-data freshness* is how old the data inside the reply is: server time
  (`protocol_time_ms` or `observed_at_ms`) minus `mark_observed_at_ms`, so local clock skew drops
  out. A mark older than `market.mark_stale_seconds` (default 15 s) is stale, and so is any
  admission reason `mark_lagging`.

A fresh reply can still carry a stale mark. If either kind is stale, entry quotes are cancelled
and JANUS waits. If the book is empty or one-sided, JANUS cancels entries and waits. A gap of
more than 2 s between the local clock and the server is logged.

ECHO logs the mark against the mid, the age of the data, and LP ladder refreshes. A refresh is
counted when at least `market.lp_refresh_min_levels` (default 3) external levels change at once.
An observed refresh cadence is not a promised schedule.

Short-horizon volatility is the standard deviation of mark returns per √second over
`flatten.vol_lookback_minutes` (default 30). It feeds conditional flattening and the optional
dynamic width.

## 6. PULSE

All parameters are named, configurable and validated.

```text
step_qty        = live step_size
hard_qty        = inventory.hard_steps * step_qty
ratio           = clamp(position / hard_qty, -1, 1)
reservation     = mark * (1 - quote.inventory_skew_bps * ratio / 10000)
ext_half_spread = (external_best_ask - external_best_bid) / 2
half            = max(quote.min_half_width_ticks * tick,
                      quote.half_spread_capture * ext_half_spread,
                      quote.vol_half_width_multiple * sigma_60s * mark)   # last term 0 in P0
```

This resolves v1.2's two half-spread formulas. Its `0.25 * (ask - bid)` equals
`half_spread_capture = 0.5` of the half-spread, which is the default.

**Inventory skew, explicitly.** The heavy side is the side that adds to the position: BUY when
long, SELL when short. The light side reduces it.
- `quote.inventory_skew_bps` (default 2) moves the reservation against the position.
- `quote.heavy_widen_ticks_max` (default 4) widens the heavy side by `ceil(4 * |ratio|)` ticks.
- `quote.light_tighten_ticks_max` (default 2) tightens the light side by `floor(2 * |ratio|)` ticks.

**Price per side.**
```text
bid_fair = floor_tick(reservation - half - widen_bid*tick + tighten_bid*tick - adverse_bid*tick)
ask_fair = ceil_tick(reservation + half + widen_ask*tick - tighten_ask*tick + adverse_ask*tick)
bid      = min(external_best_bid + quote.improve_ticks*tick, bid_fair)
ask      = max(external_best_ask - quote.improve_ticks*tick, ask_fair)
```
A quote improves the external best by `improve_ticks` (default 1) only while that price is no
more aggressive than its fair price. JANUS is the quote other bots hit. It never takes the wall.

**Entry restrictions (strict).** An entry is an order that is not reduce-only.
- An entry bid must be at most `mark - quote.entry_min_mark_distance_ticks * tick` (default 1
  tick) and below the best ask.
- An entry ask must be at least `mark + distance` and above the best bid.
- If the only legal post-only price is on the wrong side of the mark, or would cross the far
  touch, that side is skipped.
- Our bid always stays below our own ask.
- Bids round down and asks round up.
- Size is `size_steps` whole steps (default 1, which is 0.001 BTC at today's step). It is never a
  USDC notional below one lot.

**Exits (bounded relaxation, correction).** A risk-reducing exit is `reduce_only=true`, sized at
or under the position, and post-only unless it is an emergency.
- It may sit up to `exit.max_through_mark_bps` (default 3 bps) on the wrong side of the mark. For
  example, a long position's exit ask may be as low as `mark * (1 - 3/10000)`.
- It never crosses the far touch.
- An emergency exit is a reduce-only IOC with `max_slippage_bps = exit.ioc_max_slippage_bps`
  (default 20) and the one-shot lifetime.

**Inventory caps.**
- At `inventory.soft_steps` (default 3), only the light side is quoted, as a reduce-only exit.
- At `inventory.hard_steps` (default 5), the heavy side is cancelled.
- No entry is placed if the position would breach the hard cap even if every working order
  filled.

**Quote retention and requoting (resolved).** Each side has at most one entry quote and at most
one reduce-only exit. A side waits while it has an unconfirmed or FairLag-held order.

Mandatory replacement ignores the minimum interval. It applies when the working order:
- is no longer wanted (state, caps or one-sided book);
- breaks a hard restriction (entry on the wrong side of the mark or crossing; exit outside its
  bound);
- has the wrong `reduce_only` flag for the desired quote;
- was left `quote.behind_best_requote_ticks` (default 2) or more behind the new external best by
  an LP ladder refresh.

Discretionary replacement happens only when both hold:
- the desired price has moved at least `quote.reprice_threshold_ticks` (default 3) from the
  working price;
- at least `quote.min_requote_seconds` (default 5) have passed since that side last changed.

A one-tick move alone never triggers a replacement unless the threshold is set to 1.
- **Expiry:** an order near the end of its lifetime is left to expire. A new one is placed only
  once `account()` no longer shows it working, so there is never a duplicate and no cancel is
  spent.
- **Replacement order:** the cancel goes first, then the account is reconciled, then the new
  order is placed. That way a cancel/fill race always uses the real position.

**Conditional hourly flattening (correction).** In the last `flatten.hour_window_seconds`
(default 180 s) of each UTC hour:
- JANUS computes the risk of holding into the next hour:
  `risk = |position| * mark * sigma_60s * sqrt(3600)` (one sigma over the next hour).
- If `|position| >= flatten.hour_min_steps` and `risk >= flatten.hour_risk_usdc` (default 0.50
  USDC), or the soft cap is reached, it enters REDUCE: no heavy-side entries, plus a reduce-only
  exit. Otherwise it keeps quoting normally.
- In the last `flatten.hour_emergency_seconds` (default 30 s), a reduce-only IOC fires only when
  both hold:
  - `|position| >= flatten.hour_emergency_min_steps` (default 2);
  - `risk >= flatten.hour_emergency_cost_multiple * cost`, where `cost = |position| *
    (external half-spread + max_slippage bound/2 + taker fee rate * mark)`.

Flattening protects the next hour's return. It is never used to rewrite the current one.

**Mandatory pre-midnight reduction (kept).** In the last `flatten.day_window_seconds` (default 600
s) of every UTC day, including 9 December:
- JANUS stops all entries and works the position toward flat with reduce-only post-only exits.
- In the last `flatten.day_emergency_seconds` (default 60 s), any remaining position of one step
  or more is closed with a reduce-only IOC.

## 7. SENTINEL

Starting values, in lots at today's step of 0.001. All are configurable.

| Setting | Default |
| --- | --- |
| Quote size | 1 step |
| Soft / hard inventory | 3 / 5 steps |
| Hourly loss stop | 3 USDC below hour-open equity |
| Daily loss stop | 8 USDC below day-open equity |
| Half-width | `max(3 ticks, 0.5 * external half-spread)` |
| Reprice threshold | 3 ticks |
| Minimum discretionary requote | 5 s |
| Market poll / account reconcile | 2.5 s / 5 s |
| Response stale / mark stale | 6 s / 15 s |
| GTC / one-shot lifetime | 90 s / 20 s |
| Dead man's switch | +90 s, refreshed every 30 s |
| Hour / midnight reduce window | 180 s (conditional) / 600 s (mandatory) |
| Command budget | 10 per minute |

**Leverage and fee mode.** They change only when the user enables
`settings.allow_leverage_change` or `settings.allow_fee_mode_change`. Both are off by default,
because the user's standing rule is to change them only when asked. Targets are
`settings.target_leverage` (default 1) and `settings.target_fee_mode`. A change is signed only
when the account is flat, has no working orders, and admission and account settings allow it.

**Fee mode comparison (correction).** During practice, AUTOPSY compares PNL and FIXED on
JANUS's own fills:
- the fees actually charged in the active mode;
- a counterfactual for the other mode, built from the live fee schedule;
- for PNL: `pnl_base_rate` times the profit of each closing fill, plus
  `pnl_taker_surcharge_rate` on taker closes, as documented;
- for FIXED: maker or taker rate times notional.

The PNL formula is an assumption to confirm against actual charges. Before 10 December, the
better mode on measured practice days is frozen into config. JANUS never switches mode on a
scoring day.

**Day-open ritual (every UTC day).**
1. Be flat from the midnight window. If not, keep reducing first.
2. OBSERVE: recover any pending original, then reconcile orders, position, admission, tick and
   step, and key expiry. A balance reset is never assumed to cancel orders or keep the fee mode
   and leverage.
3. If settings changes are allowed and the account is flat with no working orders, apply the
   frozen fee mode and leverage targets.
4. Stamp day-open equity after any reset. A reset jump is never a return.
5. Resume quoting after one clean snapshot.

**Sharpe eligibility is monitored and reported, never engineered (correction).** The v1.2
zero-variance guard is removed. JANUS reports live:
- whether 24 hourly returns are available;
- whether their variance is non-zero;
- PnL > 0 and Sharpe > 1 (population and sample).

A day with zero variance or missing stamps is reported as ineligible. Nothing in the quoting
logic reacts to it.

**States:** BOOTSTRAP, OBSERVE, QUOTE, REDUCE, PAUSED, RECOVERY, DAY_HALT, STOPPED.
- RECOVERY overrides every other state.
- An hourly stop flattens, then stays flat until the next hour. It resumes at base size, never
  larger.
- A day stop flattens, then stays flat until the next UTC day, still logging and heartbeating
  only while orders exist.
- If the exchange is down, state is preserved and no flatten is promised.
- Size is never increased to recover a loss.

**Invariants before every new entry:**
- valid pins;
- a fresh mark and a fresh account;
- admission open;
- no pending original;
- a healthy journal;
- a dead man's switch armed within its deadline;
- a key that is not expiring;
- a margin buffer: available margin at least `(1 + inventory.margin_buffer_fraction)` times the
  new reserve;
- no breach of the hard cap even if every working order fills.

An unrecognized state fails closed.

## 8. SCORING

These are local estimates. JANUS never claims an official rank.
- **Equity:** `wallet_balance + (mark - entry) * position_quantity` when there is a position and a
  mark. Otherwise `wallet_balance`.
- **External flow:** any wallet change not explained by realized PnL, funding and fees, beyond a
  tolerance (`scoring.flow_tolerance_usdc`, default 0.5). It is recorded and excluded from
  returns. The daily balance reset shows up here.
- **Hourly return:** `(E_end - E_start - flow) / E_start`, between stamps at UTC hour
  boundaries. A stamp is the first equity sample after the boundary, with its lag recorded. A day
  needs 25 stamps for 24 returns. Missing stamps are never invented.
- **Daily PnL:** day-end equity minus day-open equity, minus flows.
- **Sharpe:** `mean / stdev * sqrt(8760)`, with population and sample stdev both reported and no
  risk-free rate. Zero variance gives no Sharpe and the day is ineligible.
- **Maker volume:** the filled notional of unique fills that the exchange's `role` marks as
  maker. Taker volume is tracked separately. Fills are keyed by `(lineage, position)`. When the
  64-row cap may have hidden fills (history counts jumped and the rows are truncated), the gap is
  logged and volume is marked as a lower bound.

## 9. AUTOPSY

The journal is append-only SQLite in WAL mode, with redaction and transactions. A failed
critical write halts new exposure.

**Never logged:** seeds, signatures, key material, signed envelopes or full requests.

**Logged:**
- market snapshots: mark, mid, bid, ask, external best, both freshness ages, LP refresh flag;
- quote decisions and state transitions;
- requests: action, side, price, quantity, lifetime, outcome, reason, round-trip time;
- ACKs, rejects and recoveries;
- fills: role, fee, settlement state;
- public prints, each with where JANUS stood on the maker side (v1.3.3);
- markouts;
- equity samples and boundary stamps;
- fee mode at day open;
- admission reasons;
- resets.

**P1 measurements:**
- *Markouts:* the mark at 5, 15, 30 and 60 s after each fill, as signed bps. A future mark is
  never used in a past decision, and a price touch is not a fill.
- *Fill intensity:* fills per minute of quoting per side.
- *Adverse selection:* a side whose rolling 30 s markout over at least `adaptive.min_fills`
  fills is below `adaptive.adverse_markout_bps` is widened by `adaptive.adverse_widen_ticks`. If
  it stays adverse, the side is paused for `adaptive.adverse_pause_seconds`.
- *Bounded adaptive size:* between 1 and `adaptive.max_size_steps` (default 2). It goes up one
  step only after `adaptive.min_fills` clean fills with non-negative markouts and no loss stop
  that day. It falls straight back to 1 on any adverse signal or stop. It changes at most once an
  hour and is off by default until a P0 live trial.

**P2 report:** `report --day` writes reproducible Markdown from the journal alone:
- scoring and eligibility;
- maker and taker volume;
- fee comparison;
- microstructure: mark versus mid, spread, LP refresh intervals;
- execution reliability: outcomes, RTT percentiles, recoveries, rate limits.

The user can file it as `[Hackathon analysis]` by 12 Dec 2026 23:59 UTC. JANUS never opens
issues or publishes account data, and security-sensitive findings go only to
security@fairvenue.xyz. The report checks existing issues first. #8 already covers public
scoring auditability, so the report adds what #8 lacks: mark versus mid, LP refresh cadence,
admit RTT against FairLag, PNL against FIXED, and hourly equity reconstruction.

## 10. CLI and operations

```bash
python -m janus observe --config config.toml
python -m janus dry-run --config config.toml [--once]
python -m janus live    --config config.toml --confirm-testnet [--flatten-on-stop]
python -m janus flatten --config config.toml --confirm-testnet
python -m janus status  --config config.toml
python -m janus report  --config config.toml --day 2026-12-10
python -m unittest discover -s tests -t .
```

- `observe` makes public reads only and journals them.
- `dry-run` makes signed `snapshot()` and `account()` reads and logs the redacted context and the
  quotes it would place. It never places, cancels, changes settings or arms the dead man's
  switch. If a path is missing, it explains which one and exits without a network call.
- `live` needs `--confirm-testnet`. It starts in recovery and reconciliation, never straight
  into quoting.
- `flatten` cancels, closes with reduce-only orders, then exits.
- `status` and `report` read the local journal only. They never touch secrets.

A `STOP` file, SIGINT or SIGTERM leads to the same shutdown:
1. no new risk;
2. recover if needed;
3. kill-all;
4. flatten if `--flatten-on-stop`;
5. final snapshot;
6. exit.

The dead man's switch cancels orders, not positions.

Run JANUS on a small Linux VPS (or WSL) with a stable clock, owner-only secrets, the process
lock, and a systemd unit that defaults to `observe`. Live mode is an explicit change. A restart
goes into recovery, never straight into quotes.

## 11. Build order and tests

Make small steps and run `python -m unittest discover -s tests -t .` after each milestone. Unit
tests use no live network. Money is `Decimal` or decimal strings, never floats. Prose uses
hyphens, not em dashes. No profit claims.

- **P0:** the SDK adapter, config validation, public observation, signed reconcile, mark-anchored
  post-only quoting, lot-based caps, the serialized executor, exact-original recovery, the dead
  man's switch, rate-limit handling, the journal, hourly and daily scoring, UTC reset handling,
  the CLI and graceful shutdown.
- **P1:** dynamic and asymmetric spreads, inventory-adjusted quoting, quote retention, LP
  refresh detection, fill intensity, markouts, adverse selection and bounded adaptive size. All
  of it sits behind config, and P0 defaults stay the fallback.
- **P2:** microstructure, execution reliability, the fee comparison and the Markdown report.

Tests cover:
- lot and tick precision;
- entry and exit restrictions;
- inventory and margin limits;
- partial fills;
- stale responses against stale marks;
- empty and one-sided books;
- cancel/fill races;
- `not_placed` against `outcome_unknown`;
- duplicate prevention;
- dead man's switch expiry;
- outages and rate limits;
- missing fill history;
- daily resets;
- hourly returns, Sharpe and zero variance;
- redaction;
- graceful shutdown;
- crash recovery;
- dry-run never calling `submit`.

Calendar:

| Dates | Plan |
| --- | --- |
| 29-30 Nov | build and dry-run |
| 1-4 Dec | tiny live quotes and pre-scoring maker volume |
| 5-8 Dec | a 24-hour soak, then freeze the fee mode and P1 settings |
| 9 Dec | freeze, flat into midnight |
| 10-12 Dec | up before 00:00 UTC, renew keys before they expire, no mid-day rewrites unless broken, analysis filed by 12 Dec 23:59 UTC |

## 12. Builder rules and done

Build in the designated workspace. Do not do any of the following unless the user clearly asks
after a successful dry run:
- copy keys;
- create accounts;
- open GitHub issues;
- push;
- place live orders.

When credentials are missing, finish everything that works offline.

Done means:
- the P0-P2 source;
- pinned install instructions;
- an example config and an env template;
- green offline tests;
- docs for every command;
- the persistent journal and scoring;
- deployment instructions;
- `README.md` and `BUILD_STATUS.md`;
- an explicit list of unresolved assumptions.

Code-complete does not mean profitable or prize-ready.

## 13. Corrections applied in v1.3

| Area | Change |
| --- | --- |
| Lot sizing | Kept, using the live step. |
| SDK pin | Verified commit, version, artifact and SHA-256 against GitHub (section 2). |
| Operator approval | Restored as a config gate on every network command. Offline work does not need it. |
| Hourly flattening | Conditional on exposure, volatility, risk and cost. Pre-midnight reduction stays mandatory. |
| Mark restrictions | Strict for entries. Exits may go up to 3 bps through the mark. |
| Zero-variance guard | Removed. Eligibility is monitored and reported only. |
| Half-spread | One formula. Skew parameters named. |
| Fee mode | Compared in practice, then frozen. No fixed PNL default. Changes need user opt-in. |
| Freshness | Response freshness and market-data freshness are separate. |
| Requoting | Retention rules unified; expiry handled without cancels. |
| P1 | Fill intensity, markouts and bounded adaptive size kept. |
| Assumptions | Market parameters treated as configurable assumptions (section 14). |
| Keys and custody | Verified 24-hour key lifetime. Custody per key, with in-process rotation. |

## 14. Assumptions to validate live

| Assumption | Value | Basis |
| --- | --- | --- |
| Tick / step | 0.1 / 0.001 | `native_market` on 2026-11-29; re-read live |
| Book shape | LP 5-level wall, 0.001 BTC each, about 40 USDC wide | Observed; LP refresh cadence unknown |
| Fees | FIXED maker 0.00003, taker 0.00012; PNL base 0.02, taker surcharge 0.04 | `native_market` fee schedule; PNL formula to confirm against charges |
| FairLag | 100 ms; admit about 1-3 s | Docs and market rules; RTT to measure |
| Daily balance reset | Same balance each scoring day | Rules; mechanism and timing unknown, detected as external flow |
| Hourly stamps | Official equity sampling method unknown (issue #8) | JANUS uses the first sample after each boundary |
| Mark staleness | 15 s threshold | Assumption |
| Hour risk threshold | 0.50 USDC | Assumption |
| Volatility lookback | 30 minutes | Assumption |
| Exit bound | 3 bps through the mark | Assumption |
| Rate limits | 600 signed reads, 120 commands per minute, global | Kit docs; may change |
| Key lifetime | 24 hours | Observed on two keys; renew daily |
