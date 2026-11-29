#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

ROLE="${1:-web}"
if [ "$#" -gt 0 ]; then
    shift
fi

export TZ="${TZ:-Asia/Shanghai}"
export CHAOXI_RUNTIME_DIR="${CHAOXI_RUNTIME_DIR:-/var/lib/chaoxi/runtime}"
export CHAOXI_ANALYSIS_SOCKET="${CHAOXI_ANALYSIS_SOCKET:-$CHAOXI_RUNTIME_DIR/analysis.sock}"
export CHAOXI_CONFIG_PATH="${CHAOXI_CONFIG_PATH:-/var/lib/chaoxi/config/config.json}"
export CHAOXI_DB_PATH="${CHAOXI_DB_PATH:-/var/lib/chaoxi/db/chaoxi_insight.sqlite3}"

install -d -m 700 "$CHAOXI_RUNTIME_DIR"
install -d -m 700 "$(dirname "$CHAOXI_ANALYSIS_SOCKET")"
install -d -m 700 "$(dirname "$CHAOXI_CONFIG_PATH")"
install -d -m 700 "$(dirname "$CHAOXI_DB_PATH")"
install -d -m 755 static/storage static/upload log

if [ ! -f "$CHAOXI_CONFIG_PATH" ]; then
    cp deploy/docker/config.default.json "$CHAOXI_CONFIG_PATH"
    chmod 600 "$CHAOXI_CONFIG_PATH"
fi

# Seed built-in models without overwriting user uploads.  Docker copies image
# content into a newly created named volume, but a volume that already exists
# would otherwise hide models added by a later image release.
if [ -d /opt/chaoxi-seed/upload ]; then
    cp -an /opt/chaoxi-seed/upload/. static/upload/ 2>/dev/null || true
fi

# Deployment-level overrides.  Values not provided stay exactly as saved in
# config.json, so the UI remains the source of truth after first boot.
.venv/bin/python - "$CHAOXI_CONFIG_PATH" <<'PY'
import json
import os
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)

changed = False
mapping = {
    "CHAOXI_EXTERNAL_HOST": ("host", str),
    "CHAOXI_PUBLIC_BASE_URL": ("publicBaseUrl", str),
    "CHAOXI_MEDIA_PUBLIC_BASE_URL": ("mediaPublicBaseUrl", str),
}
for env_key, (config_key, convert) in mapping.items():
    raw = os.environ.get(env_key, "").strip()
    if raw:
        value = convert(raw)
        if data.get(config_key) != value:
            data[config_key] = value
            changed = True
sip = dict(data.get("sipServer") or {})
if os.environ.get("CHAOXI_SIP_IP", "").strip():
    value = os.environ["CHAOXI_SIP_IP"].strip()
    if sip.get("sipServerIp") != value:
        sip["sipServerIp"] = value
        data["sipServer"] = sip
        changed = True
if os.environ.get("CHAOXI_SIP_PORT", "").strip():
    try:
        value = int(os.environ["CHAOXI_SIP_PORT"])
    except ValueError:
        value = None
    if value and sip.get("sipServerPort") != value:
        sip["sipServerPort"] = value
        data["sipServer"] = sip
        changed = True

if changed:
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=4)
        handle.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
PY

case "$ROLE" in
    web|analysis)
        .venv/bin/python manage.py platform_check --fix-config \
            --write-env /var/lib/chaoxi/platform.env --quiet
        if [ "$ROLE" = "analysis" ] && [ "${CHAOXI_SKIP_DB_BOOTSTRAP:-0}" != "1" ]; then
            .venv/bin/python manage.py db_bootstrap --wait "${CHAOXI_DB_WAIT:-90}"
        fi
        exec ./deploy/ubuntu/run.sh "$ROLE" "$@"
        ;;
    web-dev|all)
        exec ./deploy/ubuntu/run.sh "$ROLE" "$@"
        ;;
    manage)
        exec .venv/bin/python manage.py "$@"
        ;;
    shell)
        exec /bin/bash "$@"
        ;;
    *)
        echo "用法: entrypoint.sh [web|analysis|web-dev|all|manage|shell]"
        exit 2
        ;;
esac
