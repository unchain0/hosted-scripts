#!/usr/bin/env bash
set -euo pipefail

: "${UA_DIR:?UA_DIR is required}"
: "${UA_DATA_DIR:?UA_DATA_DIR is required}"

state_dir="${UA_AUTOMATION_STATE_DIR:-$HOME/.local/state/upload-assistant-auto-upload}"
lock="$state_dir/update.lock"
mkdir -p "$state_dir"
chmod 700 "$state_dir"
exec 9>"$lock"
flock -n 9 || exit 0

for unit in qui-auto-upload.service qui-mam-auto-upload.service; do
    systemctl --user is-active --quiet "$unit" && exit 0
done

[ "$(git -C "$UA_DIR" branch --show-current)" = "development" ]
[ -z "$(git -C "$UA_DIR" status --porcelain)" ]
previous="$(git -C "$UA_DIR" rev-parse HEAD)"
git -C "$UA_DIR" pull --ff-only origin development
[ "$(git -C "$UA_DIR" rev-parse HEAD)" != "$previous" ] || exit 0

if ! "$UA_DIR/.venv/bin/pip" install -r "$UA_DIR/requirements.txt"; then
    git -C "$UA_DIR" reset --hard "$previous"
    "$UA_DIR/.venv/bin/pip" install -r "$UA_DIR/requirements.txt"
    exit 1
fi

if ! (cd "$UA_DIR" && UA_DATA_DIR="$UA_DATA_DIR" "$UA_DIR/.venv/bin/python" - <<'PY'
from data.config import config
from src.configvalidator import validate_config
valid, errors, _warnings = validate_config(config)
raise SystemExit(0 if valid else 1)
PY
); then
    git -C "$UA_DIR" reset --hard "$previous"
    "$UA_DIR/.venv/bin/pip" install -r "$UA_DIR/requirements.txt"
    exit 1
fi

if ! (cd "$UA_DIR" && UA_DATA_DIR="$UA_DATA_DIR" "$UA_DIR/.venv/bin/python" upload.py --help >/dev/null); then
    git -C "$UA_DIR" reset --hard "$previous"
    "$UA_DIR/.venv/bin/pip" install -r "$UA_DIR/requirements.txt"
    exit 1
fi
