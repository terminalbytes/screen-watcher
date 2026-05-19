#!/usr/bin/env bash
# Toggle a single Kasa-controlled outlet from the command line.
# Useful as a manual override or for testing without running the full daemon.
#
# Override defaults with env vars:
#   KASA_HOST       static IP of the Kasa device (default: 192.168.1.100)
#   KASA_OUTLET     name of the outlet to toggle (default: "Standing Lamp")
#   KASA_CLI        path to the python-kasa CLI binary (default: ./venv/bin/kasa)
set -euo pipefail
HOST="${KASA_HOST:-192.168.1.100}"
CHILD="${KASA_OUTLET:-Standing Lamp}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KASA="${KASA_CLI:-$DIR/venv/bin/kasa}"
"$KASA" --host "$HOST" device toggle --name "$CHILD"
