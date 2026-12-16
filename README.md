# poopreal

Bybit mainnet trader based on poopec v1.0.0. One service evaluates each configured USDT or USDC linear perpetual and manages one position per ticker. All three oscillators use BTCUSDT data. USDT and USDC pairs use the same one-vote Snapshot tunnel rule. Fresh book or margin at 60 or above votes long and 40 or below votes short. Opposite votes block entry. The five-hour spot retest supports either side and is optional. Book snapshots must arrive within 10 seconds. Book and margin votes expire 10 minutes after receipt. The first receipt of each new Bitget hourly reading persists across restarts. Each position uses the existing leverage, full-position SL/TP, optional trailing stops, and SQLite recovery.

Set `POOPEC_EXECUTION_PAIRS=DOGEUSDT` for the default configuration. To add a ticker later, append its symbol to the comma-separated list and restart the service. Existing single-pair configurations using `POOPEC_EXECUTION_PAIR` still work. The plural setting takes precedence.

Each new entry targets **the current settlement wallet balance × 0.9 / configured ticker count**, rounded down to the contract quantity step. With one ticker this targets 90%. With two USDT tickers and a 1,000 USDT wallet, each targets 450 USDT. Idle tickers still count. USDC contracts read the USDC wallet and use the same total ticker count. Changing the list affects future entries only.

## Set up on the VPS

Place this project in a permanent directory and run the following there with uv installed:

```sh
sh install.sh
vim ~/.config/poopreal/live.env
```

Set the live Unified Account API key and secret, the execution ticker list, and positive POOPEC_STOP_PCT and POOPEC_TARGET_PCT values below 100. A value of 1 represents 1%. The installer creates a separate service and keeps existing credentials on subsequent installs.

Verify the resolved perpetual, wallet balance, and whether each selected symbol has an open position or orders with a read-only request:

```sh
uv run --locked --env-file "$HOME/.config/poopreal/live.env" poopreal account
```

Start live order submission explicitly, then inspect logs:

```sh
systemctl --user enable --now poopreal.service
journalctl --user -u poopreal.service -f
```

Stop the worker with `systemctl --user stop poopreal.service`. Existing exchange orders and positions remain on Bybit. Per-ticker journals live under ~/.local/state/poopreal (or under XDG_STATE_HOME). The original single-ticker journal continues in its existing location. Each journal is bound to the key, ticker and exit settings. Before switching those, reconcile pending entries and verify the old symbol is flat with no open orders. Stop the service and archive its state directory before restarting with a new configuration.

Run offline tests with `uv run --locked python -m unittest discover -s tests`.
