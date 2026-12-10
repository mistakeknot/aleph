#!/usr/bin/env bash
# Provisioning phase of a qualification run: fill CACHE_DIR with the pinned
# artifacts in artifacts.json. This is the only phase with network access.
#
#   scripts/qualification/provision.sh CACHE_DIR
#
# It runs provision.mjs in its own systemd user unit, never as root. The unit
# drops every variable the user manager would pass in, starts from an empty
# environment apart from PATH and HOME, and keeps every path read-only except
# CACHE_DIR. CACHE_DIR must pass qualification_dir in lib.sh.
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 /absolute/cache/dir" >&2
  exit 2
fi
if [[ $(id -u) -eq 0 ]]; then
  echo "provision.sh refuses to run as root" >&2
  exit 2
fi

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$script_dir/lib.sh"
cache_dir=$(qualification_dir "$1")
node_bin=${NODE:-$(command -v node)}
manager_env=$(qualification_manager_env)

unit="qualification-provision-$$"
trap 'systemctl --user stop -- "$unit" 2>/dev/null || true' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

status=0
systemd-run --user --wait --pipe --collect --quiet \
  --expand-environment=no \
  --unit="$unit" \
  -p ProtectSystem=strict \
  -p ProtectHome=read-only \
  -p "ReadWritePaths=$cache_dir" \
  -p "UnsetEnvironment=$manager_env" \
  -p TemporaryFileSystem=/tmp:ro \
  -p TemporaryFileSystem=/var/tmp:ro \
  -p NoNewPrivileges=yes \
  -p Nice=19 \
  -p IOSchedulingClass=idle \
  /usr/bin/env -i \
  PATH=/usr/bin:/bin \
  HOME="$cache_dir" \
  "$node_bin" "$script_dir/provision.mjs" --cache "$cache_dir" </dev/null &
wait "$!" || status=$?
qualification_manager_env_unchanged "$manager_env"
exit "$status"
