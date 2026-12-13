# poopreal

Single-ticker Bybit mainnet trader based on poopec v1.0.0. One service runs one selected linear perpetual. DOGEUSDT is the default. BTCUSDT, BTCUSDC and DOGEUSDC are also supported. All three oscillators always use BTCUSDT data: BTC margin-loan growth, BTCUSDT linear order-book imbalance, and the BTCUSDT spot retest. USDC pairs additionally require the BTC spot retest confirmation. The bot targets 45% of the current settlement wallet balance, rounds quantity down to the exchange step, and uses the existing leverage setting. It maintains one position with full-position SL/TP, optional trailing stops, and the original SQLite recovery and duplicate-entry checks.

## Set up on the VPS

Place this project in a permanent directory and run the following there with uv installed:

```sh
sh install.sh
vim ~/.config/poopreal/live.env
```

Set the live Unified Account API key and secret, one POOPEC_EXECUTION_PAIR, and positive POOPEC_STOP_PCT and POOPEC_TARGET_PCT values below 100. A value of 1 represents 1%. The installer creates a separate service and keeps existing credentials on subsequent installs.

Verify the resolved perpetual, wallet balance, and whether the selected symbol has an open position or orders with a read-only request:

```sh
uv run --locked --env-file "$HOME/.config/poopreal/live.env" poopreal account
```

Start live order submission explicitly, then inspect logs:

```sh
systemctl --user enable --now poopreal.service
journalctl --user -u poopreal.service -f
```

Stop the worker with `systemctl --user stop poopreal.service`. Existing exchange orders and positions remain on Bybit. The journal lives in ~/.local/state/poopreal (or under XDG_STATE_HOME). It is bound to the key, ticker and settings. Before switching those, reconcile pending entries and verify the old symbol is flat with no open orders. Stop the service and archive its state directory before restarting with a new configuration.

Run offline tests with `uv run --locked python -m unittest discover -s tests`.
