# shellcheck shell=bash
# Shared checks for provision.sh and run.sh. Source it; do not run it.

# Create DIR with mode 0700 if needed and print its path. DIR must be a plain
# absolute path (letters, digits, ".", "_", "-" and "/"), with no "." or ".."
# component and no symlink anywhere in it, at least two levels below "/", and
# owned by the current user. Nothing is created when the existing part of
# the path fails the symlink check. Anything else fails.
qualification_dir() {
  local raw=$1 dir
  if [[ ! $raw =~ ^/[A-Za-z0-9._/-]+$ || /$raw/ == */../* || /$raw/ == */./* ]]; then
    echo "not a plain absolute path: $raw" >&2
    return 2
  fi
  dir=$(printf '%s' "$raw" | tr -s /)
  dir=${dir%/}
  if [[ ! $dir =~ ^/[^/]+/[^/]+ ]]; then
    echo "too close to /: $raw" >&2
    return 2
  fi
  local existing=$dir
  while [[ -n $existing && ! -e $existing && ! -L $existing ]]; do
    existing=${existing%/*}
  done
  if [[ $(realpath -e -- "${existing:-/}") != "${existing:-/}" ]]; then
    echo "path has a symlink in it: $raw" >&2
    return 2
  fi
  # Only DIR itself must be private; parents it creates keep the umask.
  # shellcheck disable=SC2174
  if ! mkdir -p -m 0700 -- "$dir"; then
    echo "cannot create $dir" >&2
    return 2
  fi
  if [[ $(realpath -e -- "$dir") != "$dir" ]]; then
    echo "path has a symlink in it: $raw" >&2
    return 2
  fi
  if [[ ! -O $dir ]]; then
    echo "not owned by the current user: $dir" >&2
    return 2
  fi
  printf '%s\n' "$dir"
}

# Print the names of the variables the user manager passes to new units.
qualification_manager_env() {
  systemctl --user show-environment |
    sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | sort | tr '\n' ' '
}

# Fail if the user manager gained a variable since BEFORE was read: the new
# variable was not unset, so it may have reached the unit's first process.
qualification_manager_env_unchanged() {
  local before=$1 after
  after=$(qualification_manager_env)
  if [[ $after != "$before" ]]; then
    echo "the user manager's environment changed while the unit started; discard this result" >&2
    return 3
  fi
}
