#!/bin/sh
# Run on the Docker *host* from the project directory.
# Default: check only. Apply only with: APPLY_UPDATE=1 ./scripts/check-and-update.sh
set -eu
cd "$(dirname "$0")/.."
export UPDATE_ROOT="$(pwd)"
python3 -m relay.ctl check-update || status=$?
status=${status:-0}
if [ "$status" -eq 0 ]; then
  exit 0
fi
if [ "${APPLY_UPDATE:-}" != "1" ]; then
  echo "Update available. Review, then: APPLY_UPDATE=1 $0"
  exit 2
fi
APPLY_UPDATE=1 python3 -m relay.ctl update
docker compose build relay
docker compose up -d relay
echo "Relay recreated. config.json, .env and data/ were not modified by the updater."
