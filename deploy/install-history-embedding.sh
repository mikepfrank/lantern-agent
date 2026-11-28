#!/bin/bash
# Install the optional CPU encoder from a reviewed source archive, independently of chat.
set -euo pipefail
umask 022
revision=${1:?Pass the full Git revision of this reviewed source archive}
[[ $EUID == 0 && $# == 1 && $revision =~ ^[0-9a-f]{40}$ ]] || {
    echo 'Run as root with a full lowercase Git revision.' >&2; exit 1;
}
src=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
base=/opt/lantern
release=$base/releases/$revision
encoder=$base/runtime/history-venv/bin/python
unit=lantern-history-embedding
test -f "$src/lantern/history_encoder_service.py"
test -r "$base/runtime/history-minilm/model.onnx"
test -r "$base/runtime/history-minilm/tokenizer.json"
"$encoder" -I -c 'import numpy, onnxruntime, tokenizers'
install -d -m 0755 "$base" "$base/releases"
install -d -m 0700 /etc/lantern
exec 9>"$base/.install.lock"
flock -n 9 || { echo 'Another Lantern installation is in progress.' >&2; exit 1; }
stage=$(mktemp -d "$base/.embedding.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
if [[ ! -d $release ]]; then
    install -d -m 0755 "$stage/release"
    /usr/bin/python3.12 -I "$src/deploy/pack-release.py" "$src" "$stage/release/lantern.pyz"
    chmod 0644 "$stage/release/lantern.pyz"
    mv -T -- "$stage/release" "$release"
fi
"$encoder" -I "$release/lantern.pyz" history-embedding-service --help >/dev/null
printf 'LANTERN_HISTORY_EMBEDDING_ARCHIVE=%s/lantern.pyz\n' "$release" > "$stage/release.env"
install -o root -g root -m 0600 "$stage/release.env" /etc/lantern/history-embedding-release.env
install -o root -g root -m 0644 "$src/deploy/$unit.socket" "$src/deploy/$unit.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now "$unit.socket"
systemctl try-restart "$unit.service"
systemctl is-active --quiet "$unit.socket"
sudo -u lantern /usr/bin/python3.12 -I - "$release/lantern.pyz" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
from lantern.history_encoder_client import SocketEncoder

SocketEncoder("/run/lantern-history-embedding.sock").encode(["Encoder readiness check."])
PY
printf 'Worker account verified a local embedding from release %s.\n' "$revision"
