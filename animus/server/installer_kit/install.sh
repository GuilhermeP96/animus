#!/usr/bin/env bash
set -euo pipefail
umask 077

install_dir=${ANIMUS_INSTALL_DIR:-"$HOME/.local/animus"}
if [[ $EUID -eq 0 && -z "${ANIMUS_INSTALL_DIR:-}" ]]; then install_dir=/opt/animus; fi
python=${ANIMUS_PYTHON:-python3}
if [[ -x "$install_dir/.venv/bin/python" ]]; then python="$install_dir/.venv/bin/python"; fi
if ! "$python" -c 'import sys; sys.exit(not ((3, 11) <= sys.version_info[:2] <= (3, 14)))'; then
    echo 'Install 64-bit Python 3.11 through 3.14, then run the Animus installer again.' >&2
    exit 1
fi
if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
    here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    if [[ -f "$here/peer.env" ]]; then
        exec "$python" "$here/bootstrap.py" "$here/peer.env"
    fi
fi
hub=${ANIMUS_HUB_URL%/}
if [[ ! "$hub" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
    echo 'Enter the HTTPS origin of your Animus Hub.' >&2
    exit 1
fi
temporary=$(mktemp -d)
trap 'rm -f -- "$temporary/bootstrap.py"; rmdir -- "$temporary"' EXIT
curl --proto '=https' -fsS "$hub/api/peers/bootstrap/bootstrap.py" -o "$temporary/bootstrap.py"
"$python" "$temporary/bootstrap.py"
