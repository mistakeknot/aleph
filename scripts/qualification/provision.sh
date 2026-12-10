#!/usr/bin/env bash
# Provisioning phase of a qualification run: fill CACHE_DIR with the pinned
# artifacts in artifacts.json. This is the only phase with network access.
#
#   scripts/qualification/provision.sh CACHE_DIR
#
# It runs provision.mjs in its own systemd user unit, never as root. The unit
# drops every variable the user manager would pass in, starts from an empty
# environment apart from PATH and HOME, and keeps every path read-only except
# CACHE_DIR, which must be a plain absolute path.
set -euo pipefail

if [[ $# -ne 1 || ! $1 =~ ^/[A-Za-z0-9._/-]+$ || /$1/ == */../* || /$1/ == */./* ]]; then
  echo "usage: $0 /absolute/cache/dir" >&2
  exit 2
fi
if [[ $(id -u) -eq 0 ]]; then
  echo "provision.sh refuses to run as root" >&2
  exit 2
fi

cache_dir=$1
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
node_bin=${NODE:-$(command -v node)}
mkdir -p -m 0700 "$cache_dir"
manager_env=$(systemctl --user show-environment | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | tr '\n' ' ')

exec systemd-run --user --wait --pipe --collect --quiet \
  --expand-environment=no \
  --unit="qualification-provision-$$" \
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
  "$node_bin" "$script_dir/provision.mjs" --cache "$cache_dir"
