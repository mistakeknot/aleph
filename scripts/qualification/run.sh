#!/usr/bin/env bash
# Test phase of a qualification run: run the suite offline against a cache
# filled by provision.sh.
#
#   scripts/qualification/run.sh CACHE_DIR RUN_DIR [-- COMMAND...]
#
# CHECKOUT is the current directory; it must already have its dependencies
# installed. COMMAND defaults to the full turbo test suite under xvfb-run, one
# task at a time, with turbo's cache reads off so every task really runs.
#
# What this does:
# - verifies the cache against artifacts.json with no network, and stops on
#   any missing file or sha256 mismatch;
# - gives each run a fresh private 0700 HOME under RUN_DIR, copies the pinned
#   archives into HOME/.cache, verifies the copies, and sets XDG_CACHE_HOME to
#   it, so the frp test fixture and Electron's installer find their archives
#   at their default locations;
# - gives the run a short private 0700 TMPDIR, /tmp/aq inside the unit (Unix
#   socket paths must stay under 108 bytes), and removes it afterwards;
# - runs COMMAND in a systemd user unit with no network (PrivateNetwork=yes),
#   CPUs 0-7, Nice 19 and idle IO, after dropping every variable the user
#   manager would pass in. The unit gets its own /tmp and /dev/shm, and
#   empty read-only /run, /var, /srv, /mnt, /media and /opt, and an empty
#   /home apart from the checkout and the run's HOME, so the host's resolver,
#   buses, shared memory and other Unix sockets are out of reach. It adds no
#   timeout and changes none;
# - tells pnpm not to fetch another pnpm version and to stop unless it is the
#   exact version in package.json's packageManager field. The test phase is
#   offline, so the guest must already have that pnpm on PATH.
#
# The checkout and RUN_DIR must pass qualification_dir in lib.sh, and neither
# may be under /tmp, /var/tmp or /run, which the unit replaces. Directories
# under the other masked paths are mounted back.
set -euo pipefail

usage() {
  echo "usage: $0 /absolute/cache/dir /absolute/run/dir [-- command...]" >&2
  exit 2
}
[[ $# -ge 2 ]] || usage
cache_arg=$1
run_arg=$2
shift 2
if [[ $# -gt 0 ]]; then
  [[ $1 == -- ]] || usage
  shift
fi
if [[ $# -eq 0 ]]; then
  if ! command -v xvfb-run >/dev/null; then
    echo "run.sh needs xvfb-run so the Electron tests run instead of skipping" >&2
    exit 2
  fi
  set -- xvfb-run -a pnpm exec turbo run test --concurrency=1 --force
fi
if [[ $(id -u) -eq 0 ]]; then
  echo "run.sh refuses to run as root" >&2
  exit 2
fi

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$script_dir/lib.sh"
cache_dir=$(qualification_dir "$cache_arg")
run_dir=$(qualification_dir "$run_arg")
checkout=$(qualification_dir "$(pwd)")
for dir in "$checkout" "$run_dir"; do
  case $dir/ in
    /tmp/* | /var/tmp/* | /run/* | /var/run/*)
      echo "run.sh cannot use a directory under /tmp, /var/tmp or /run: $dir" >&2
      exit 2
      ;;
  esac
done
node_bin=${NODE:-$(command -v node)}

"$node_bin" "$script_dir/provision.mjs" --cache "$cache_dir" --verify

unit="qualification-run-$$"
unit_started=
run_home=
run_tmp=
cleanup() {
  if [[ -n $unit_started ]]; then
    systemctl --user stop -- "$unit" 2>/dev/null || true
  fi
  case $run_tmp in
    /tmp/aq.??????) rm -rf -- "$run_tmp" ;;
  esac
  case $run_home in
    "$run_dir"/home.??????) rm -rf -- "$run_home" ;;
  esac
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
run_home=$(mktemp -d "$run_dir/home.XXXXXX")
run_tmp=$(mktemp -d /tmp/aq.XXXXXX)
chmod 0700 "$run_home" "$run_tmp"

while IFS= read -r relative; do
  # shellcheck disable=SC2174
  mkdir -p -m 0700 "$run_home/.cache/$(dirname "$relative")"
  cp --preserve=mode,timestamps -- "$cache_dir/$relative" "$run_home/.cache/$relative"
done < <("$node_bin" -e 'for (const a of JSON.parse(require("node:fs").readFileSync(process.argv[1], "utf8")).artifacts) console.log(a.cachePath)' "$script_dir/artifacts.json")
"$node_bin" "$script_dir/provision.mjs" --cache "$run_home/.cache" --verify
manager_env=$(qualification_manager_env)

env_args=(
  "PATH=$PATH"
  "HOME=$run_home"
  "XDG_CACHE_HOME=$run_home/.cache"
  "TMPDIR=/tmp/aq"
  "CI=1"
  "LANG=${LANG:-C.UTF-8}"
  "npm_config_manage_package_manager_versions=false"
  "npm_config_package_manager_strict_version=true"
)

status=0
unit_started=1
systemd-run --user --wait --pipe --collect --quiet \
  --expand-environment=no \
  --unit="$unit" \
  --working-directory="$checkout" \
  -p "UnsetEnvironment=$manager_env" \
  -p PrivateNetwork=yes \
  -p PrivateTmp=yes \
  -p "TemporaryFileSystem=/run:ro /var:ro /srv:ro /mnt:ro /media:ro /opt:ro" \
  -p TemporaryFileSystem=/dev/shm \
  -p ProtectHome=tmpfs \
  -p "BindPaths=$checkout $run_home $run_tmp:/tmp/aq" \
  -p CPUAffinity=0-7 \
  -p Nice=19 \
  -p IOSchedulingClass=idle \
  /usr/bin/env -i "${env_args[@]}" "$@" </dev/null &
wait "$!" || status=$?
qualification_manager_env_unchanged "$manager_env"
exit "$status"
