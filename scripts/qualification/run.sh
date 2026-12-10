#!/usr/bin/env bash
# Test phase of a qualification run: run the suite offline against a cache
# filled by provision.sh.
#
#   scripts/qualification/run.sh CACHE_DIR RUN_DIR [-- COMMAND...]
#
# CHECKOUT is the current directory; it must already have its dependencies
# installed. COMMAND defaults to the full turbo test suite, one task at a time.
#
# What this does:
# - verifies the cache against artifacts.json with no network, and stops on
#   any missing file or sha256 mismatch;
# - gives the run a private HOME under RUN_DIR, copies the cache into
#   HOME/.cache and sets XDG_CACHE_HOME to it, so the frp test fixture and
#   Electron's installer find their archives at their default locations;
# - gives the run a short private 0700 TMPDIR under /tmp (Unix socket paths
#   must stay under 108 bytes) and removes it afterwards;
# - runs COMMAND in a systemd user unit with no network (PrivateNetwork=yes),
#   CPUs 0-7, Nice 19 and idle IO. It adds no timeout and changes none.
set -euo pipefail

usage() {
  echo "usage: $0 /absolute/cache/dir /absolute/run/dir [-- command...]" >&2
  exit 2
}
[[ $# -ge 2 && $1 == /* && $2 == /* ]] || usage
cache_dir=$1
run_dir=$2
shift 2
if [[ $# -gt 0 ]]; then
  [[ $1 == -- ]] || usage
  shift
fi
if [[ $# -eq 0 ]]; then
  set -- pnpm exec turbo run test --concurrency=1
fi
if [[ $(id -u) -eq 0 ]]; then
  echo "run.sh refuses to run as root" >&2
  exit 2
fi

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
checkout=$(pwd)
node_bin=${NODE:-$(command -v node)}

"$node_bin" "$script_dir/provision.mjs" --cache "$cache_dir" --verify

run_home=$run_dir/home
mkdir -p -m 0700 "$run_home/.cache"
cp -a "$cache_dir/bb-frp" "$cache_dir/electron" "$run_home/.cache/"

run_tmp=$(mktemp -d /tmp/aq.XXXXXX)
chmod 0700 "$run_tmp"
cleanup() {
  case $run_tmp in
    /tmp/aq.??????) rm -rf -- "$run_tmp" ;;
  esac
}
trap cleanup EXIT

env_args=(
  "PATH=$PATH"
  "HOME=$run_home"
  "XDG_CACHE_HOME=$run_home/.cache"
  "TMPDIR=$run_tmp"
  "CI=1"
  "LANG=${LANG:-C.UTF-8}"
)
if [[ -n ${DISPLAY:-} ]]; then
  env_args+=("DISPLAY=$DISPLAY")
fi

systemd-run --user --wait --pipe --collect --quiet \
  --expand-environment=no \
  --unit="qualification-run-$$" \
  --working-directory="$checkout" \
  -p PrivateNetwork=yes \
  -p CPUAffinity=0-7 \
  -p Nice=19 \
  -p IOSchedulingClass=idle \
  /usr/bin/env -i "${env_args[@]}" "$@"
