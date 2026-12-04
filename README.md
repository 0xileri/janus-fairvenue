# JANUS

JANUS is a BTCUSDC maker bot for the FairVenue TS2 season 2 native **TESTNET**: Arbitrum Sepolia
(421614), mock USDC only, no real funds. It aims for genuine maker volume while keeping:
- daily PnL above 0;
- an hourly Sharpe ratio above 1;
- tight inventory;
- steady uptime.

The specification is [JANUS_SPEC.md](JANUS_SPEC.md) (v1.3), and build progress is in
[BUILD_STATUS.md](BUILD_STATUS.md). Code-complete does not mean profitable or prize-ready.

## How it works

```text
public native_market + signed account()
  -> ECHO      market state, two kinds of freshness, external book, LP refresh, volatility
  -> PULSE     mark-anchored post-only quotes, inventory skew, bounded exits, quote retention
  -> SENTINEL  states, loss stops, flatten windows, dead man's switch, entry invariants
  -> executor  one signed request at a time, priority order, command budget, backoff
  -> journal   SQLite (WAL, redacted) -> AUTOPSY markouts, fill intensity, reports
```

**Quoting**
- Fair value is the oracle mark. Each side **joins the touch**: it improves the LP's best by
  one tick (`improve_ticks = 1`) whenever that price is strictly on the safe side of the mark
  (bid below, ask above).
- The place cap is mark ± 1 tick. If the touch would be unsafe, the quote sits at the cap.
  Inventory skew steps the heavy side back from the touch and caps entries at the skewed
  reservation. Reduce-only exits may sit up to 3 bps through the mark.
- Each quote is one lot (the live `step_size`). The soft and hard caps are 3 and 5 lots.

**Quote retention** (to cut churn, since each signed action takes about 4 s)
- A touch quote, meaning one that is still the best price on its side, is never repriced. An LP
  ladder refresh on its own never pulls it.
- A quote that is behind the external best, or that needs repricing, is cancelled only when:
  - it has moved at least `max(requote_floor_ticks, fraction × external half-spread)`, with
    defaults of 50 ticks and 0.25, which is 5 USDC on a 40 USDC LP spread; **and**
  - at least `min_requote_seconds` (20 s) have passed since that side last changed.
- Restriction cancels have hysteresis. A resting entry goes only once it is
  `restriction_cancel_ticks` (3) through the mark, so a one-tick mark wiggle never cancels it.

**Flattening**
- The last 3 minutes of **every UTC hour** always cancel entries and reduce toward flat. In
  the last 30 seconds, a reduce-only IOC fires if inventory is still 2 steps or more.
- The last 10 minutes of every UTC day always work toward flat.

**Signed-request safety**
- `outcome_unknown` locks all signing until `recover_original()` resolves the request.
- `not_placed` is final. The next request is built fresh.
- A cancel never proves that no fill happened. JANUS re-reads the account before replacing an
  order.

## Install (Linux, WSL or a VPS)

The SDK needs POSIX file ownership checks. On Windows, run JANUS inside WSL.

```bash
# 1. The pinned native SDK (fairvenue-schema6-agent 0.4.7), never from PyPI
git clone https://github.com/FairVenue/fairvenue-agent-kit.git
cd fairvenue-agent-kit
git checkout --detach cfe897df2ab29153630e83a8365d95ca41ebc07e
test "$(git rev-parse HEAD)" = cfe897df2ab29153630e83a8365d95ca41ebc07e
sha256sum experimental/native-testnet/fairvenue_schema6/deployments/arbitrum-sepolia-ts2.json
#   expect ba25da81e3ebc9f6679a184993dbc4a64fd089684f54e174e8ad654b725232d4
python3.12 -m venv ~/venv && . ~/venv/bin/activate
python -m pip install ./experimental/native-testnet

# 2. JANUS (standard library only)
cd /path/to/janus
python -m pip install --no-deps -e .
python -m unittest discover -s tests -t .
```

On this PC the SDK is already installed in WSL at `~/fairvenue/agent-kit/.native-venv`, pinned
and tested. Run JANUS with
`~/fairvenue/agent-kit/.native-venv/bin/python -m janus ...` from
`/mnt/c/Users/HP/fairvenue/janus`.

## Configure

1. Copy `config.example.toml` to `config.toml` (it is gitignored) and review every value. All
   market parameters are assumptions to validate (spec section 14).
2. **Operator approval.** Set `[approval] operator_approved = true` and fill in `evidence`, only
   for an origin and pins the operator approved. Without both, every network command refuses.
3. **Key.** Give JANUS its **own** key. Never share one with another bot or the MCP server.
   1. Open https://app.fairvenue.xyz/?setup=api-key#native-agent-key.
   2. Click **Create API key & download JSON**.
   3. Move the file owner-only to the path in `FAIRVENUE_BOT_KEY_PATH` (`install -m 600`), then
      delete the download.

   Never open, print or paste the key.
4. Copy `.env.example` to a 0600 env file that holds paths only, and load it
   (`set -a; . ~/.janus/janus.env; set +a`).

**Fee mode defaults to PNL.** At each UTC day open, JANUS sets the fee mode to PNL with one
signed account command if it isn't PNL already. It does this only when it is flat with no
working orders and admission allows settings. To turn this off, set
`[settings] allow_fee_mode_change = false`.

Leverage never changes unless you opt in with `allow_leverage_change = true` and a
`target_leverage`.

## Commands

```bash
python -m janus observe --config config.toml           # public reads + journal only
python -m janus dry-run --config config.toml --once    # signed reads, prints would-quotes
python -m janus dry-run --config config.toml           # same, looping; never signs an action
python -m janus live    --config config.toml --confirm-testnet [--flatten-on-stop]
python -m janus flatten --config config.toml --confirm-testnet
python -m janus status  --config config.toml           # local journal, no secrets, today's public trades
python -m janus report  --config config.toml --day 2026-12-10
python -m unittest discover -s tests -t .
```

- `dry-run` never places, cancels, changes settings or arms the dead man's switch. If a path
  variable is missing, it says which one and exits without any network call.
- `live` starts in recovery and reconciliation, never straight into quoting.
- `report` writes reproducible Markdown to `~/.janus/reports/`, for a possible
  `[Hackathon analysis]` issue. JANUS never opens issues itself.
- **Public trades.** JANUS journals every venue trade it sees, with where its own quote stood
  on the maker side: `reached`, `behind`, `no_quote`, `blind` (it wasn't reading the market) or
  `not_running`. Use this to see why a trade didn't fill JANUS. `status` and `report` count
  them by taker order.

## Stop

Any of these runs the same shutdown:
- the file `~/.janus/STOP`;
- Ctrl-C;
- `SIGTERM`, which is what `systemctl stop janus` sends.

The shutdown takes no new risk, resolves any pending original, kills all orders, flattens if you
started with `--flatten-on-stop`, writes a final snapshot and exits. Delete `STOP` before
starting again. The dead man's switch cancels working orders within 90 seconds if the process
dies. It never closes positions: for that, use `flatten`.

## Daily key renewal

TS2 keys expire 24 hours after creation and can't be extended. JANUS stops new risk 5 minutes
before expiry. Once the key has expired, JANUS makes no reads or actions. It journals
`key_expired` once and waits for a renewed key. To renew, run `deploy/renew-key.sh
[downloads_dir]` and click **Create API key & download JSON**. The script moves the new key
owner-only to the incoming path. Within a few seconds, JANUS:
1. resolves any pending original;
2. kills its orders (skipped if the old key has already expired, since it can't sign);
3. retires the old key to `keys/retired/`, keeping its custody folder;
4. carries on with the new key.

**Failed reads.** If an account read fails, JANUS signs nothing that tick and reads again on
the next one. After a read deadline, the SDK refuses every call as `busy` for up to 15 s. A
`busy` or `deadline` refusal also ends the current batch, because nothing was signed and the
rest would be refused too.

On a VPS, run `deploy/renew-key-remote.sh HOST` in WSL on the computer whose browser downloads
the key. It streams the new key over SSH into the server's incoming path, owner-only, and
deletes the download. Use `--first` for the server's very first key.

## Deploy on a Linux VPS

Ubuntu 24.04 with IPv4, ideally in the venue's region. With the server's SSH key on the PC:

1. **Prepare the server** (as root, once). This runs `deploy/vps-bootstrap.sh`, which turns on
   UTC time sync, SSH keys only, a firewall with SSH only, 1 GB swap and a `janus` user without
   sudo, and installs the pinned SDK into `/home/janus/venv` after checking the pins' SHA-256:
   `ssh -i ~/.ssh/janus_tokyo root@HOST 'cat >/root/vps-bootstrap.sh && bash /root/vps-bootstrap.sh' < deploy/vps-bootstrap.sh`
   On AWS (Lightsail, EC2) log in as `ubuntu` and use `sudo bash` instead (see the script's header).
2. **Install JANUS**: `deploy/vps-install.sh HOST` (on AWS: `JANUS_ADMIN=ubuntu deploy/vps-install.sh HOST`). It copies the committed HEAD as a git bundle,
   plus the local `config.toml`, runs the tests on the server and writes a paths-only
   `~/.janus/janus.env` (0600). The first time, it also installs `janus.service`, which
   **starts in observe mode**. Later runs never replace or restart an existing unit.
3. **Key**: `deploy/renew-key-remote.sh HOST --first`, then check it with
   `python -m janus dry-run --config config.toml --once` on the server.
4. **Go live** only after stopping every other JANUS on the same account. Edit `ExecStart` in
   `/etc/systemd/system/janus.service` to the live line, then run
   `systemctl daemon-reload && systemctl restart janus` as root.

## Files

```text
janus/            source: cli, config, models, sdk_adapter, echo, pulse, sentinel,
                  autopsy, scoring, journal, engine
tests/            offline tests (fake SDK adapter, no network, no keys)
deploy/           systemd unit and key renewal helper
~/.janus/         state (0700): janus.sqlite, logs/, reports/, janus.lock, STOP
custody dir       one folder per key, <agent id>/original.sqlite. Never delete or copy it.
```

## Rules JANUS keeps

- TESTNET only, mock tokens.
- No real-money venues, no second account, no wash or self-trading, no artificial volume or
  returns, no martingale, no API flooding.
- It never prints or logs keys, seeds, signatures or signed envelopes.
- It never resends a request whose outcome is unknown.
- Season 2 proves fills, deposits and withdrawals. Cancels, kill-all and the dead man's switch
  are enforced by the operator's matching code, not by the proof.
