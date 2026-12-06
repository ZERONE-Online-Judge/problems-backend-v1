#!/usr/bin/env bash
set -euo pipefail
# One deployment entry point: never recreate the retained public anchor via
# the legacy Compose project after blue/green has been installed.
exec python3 "$(dirname -- "$0")/bluegreen.py" "$@"
