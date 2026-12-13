#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
uv_bin=$(command -v uv || echo "$HOME/.local/bin/uv")
"$uv_bin" sync --project "$project" --locked
config="$HOME/.config/poopreal"
mkdir -p "$config" "$HOME/.config/systemd/user"
if [ ! -e "$config/live.env" ]; then
    (umask 077; set -C; cat "$project/live.env.example" > "$config/live.env")
fi
cat > "$HOME/.config/systemd/user/poopreal.service" <<UNIT
[Unit]
Description=Single-ticker Bybit mainnet trader
[Service]
EnvironmentFile="%h/.config/poopreal/live.env"
ExecStart="$project/.venv/bin/poopreal" trade --loop
Restart=on-failure
RestartSec=30
[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
