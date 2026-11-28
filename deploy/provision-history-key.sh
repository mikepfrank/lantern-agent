#!/bin/bash
# Provision only the hosted embedding credential. Never send the key to stdout.
set +x
set -euo pipefail
umask 077
if [[ $EUID != 0 || $# -gt 1 || ( $# == 1 && $1 != --from-login ) ]]; then
    echo 'Usage (as root): bash deploy/provision-history-key.sh [--from-login]' >&2
    exit 2
fi
install -d -m 0700 /etc/lantern
tmp=$(mktemp /etc/lantern/.embedding-key.XXXXXXXX)
trap 'rm -f -- "$tmp"' EXIT
if [[ ${1:-} == --from-login ]]; then
    sudo -n -iu lantern /usr/bin/printenv OPENAI_API_KEY > "$tmp"
else
    read -rsp 'Embedding API key: ' key < /dev/tty
    printf '\n' > /dev/tty
    printf '%s\n' "$key" > "$tmp"
    unset key
fi
/usr/bin/python3.12 -I - "$tmp" <<'PY'
from pathlib import Path
import sys

raw = Path(sys.argv[1]).read_bytes()
key = raw.removesuffix(b"\n")
if not key or len(raw) > 4096 or any(not 33 <= value <= 126 for value in key):
    sys.exit("The embedding credential is empty or invalid.")
PY
mv -Tf -- "$tmp" /etc/lantern/openai-embedding-key
echo 'Saved the worker embedding credential.'
