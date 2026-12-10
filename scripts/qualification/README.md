# Qualification runs

A qualification run executes the full test suite on a Linux guest with no
network. Two tests need release archives that they normally download: the frp
tunnel tests (frpc and frps 0.71.0) and the desktop app's Electron install
(Electron 44.10.2). These scripts fetch those archives once, in a separate
provisioning phase, and check each one against a pinned sha256, so the test
phase can stay fully offline.

## Files

- `artifacts.json` is the manifest: each archive's URL, its sha256 and its
  path inside the cache, plus the three hosts provisioning may contact.
- `provision.mjs` fetches and verifies the archives. With `--verify` it only
  checks an existing cache and uses no network.
- `lib.sh` holds the path and environment checks both scripts share.
- `provision.sh` runs the provisioning phase.
- `run.sh` runs the test phase.
- `packages/scripts/test/qualification-artifacts.test.mjs` fails when the
  manifest drifts from the frp pins in `packages/frp-client/src/binary.ts`,
  `FRP_VERSION`, the desktop app's Electron version, the lockfile entry or
  Electron's bundled `checksums.json`. It also covers provisioning's
  fail-closed behavior.

## Provisioning phase

```sh
scripts/qualification/provision.sh /abs/cache
```

- Runs `provision.mjs` in its own systemd user unit. It refuses to run as
  root.
- The cache directory must be a plain absolute path: letters, digits, `.`,
  `_`, `-` and `/`, with no `.` or `..` component, at least two levels below
  `/`, with no symlink anywhere in it, and owned by the user running the
  script. Repeated or trailing slashes are folded away first.
- The unit unsets every variable the user manager would pass in
  (`UnsetEnvironment=`), and then starts `provision.mjs` with an environment
  that is empty apart from `PATH` and `HOME`.
  `provision.mjs` also refuses to fetch if a variable whose name looks like a
  credential is set.
- The script reads the user manager's variable names again after the unit
  ends, and fails if any name appeared in between, because a variable added
  while the unit started was not unset. This narrows the race but cannot
  close it: a variable added and removed again inside that window is not
  seen.
- The filesystem is read-only except the cache directory (`ProtectSystem=strict`,
  `ProtectHome=read-only`, `ReadWritePaths=` the cache, and read-only empty
  `/tmp` and `/var/tmp`).
- It requests only the fixed URLs in the manifest, over https.
- It follows redirects by hand, and only to the manifest's allowed hosts:
  github.com, release-assets.githubusercontent.com and registry.npmjs.org.
- Any other host, any non-200 answer, more than five redirects or any sha256
  mismatch fails the run.
- Files are written atomically. An archive that misses its pin is never
  written.

If GitHub moves its release asset host, provisioning fails closed. The fix is a
reviewed change to `artifacts.json`.

## Test phase

```sh
cd /abs/checkout   # dependencies already installed
scripts/qualification/run.sh /abs/cache /abs/run-dir [-- command...]
```

The default command is
`xvfb-run -a pnpm exec turbo run test --concurrency=1 --force`:

- `xvfb-run` gives the Electron launch test a display, so it runs instead of
  skipping. The script stops if `xvfb-run` is missing.
- `--force` turns off turbo's cache reads, so every test task runs inside the
  confined unit instead of replaying an earlier result.

The script does the following:

1. Verifies the cache offline and stops on any missing archive or mismatch.
2. Creates a fresh private `HOME` for this run (`RUN_DIR/home.XXXXXX`, mode
   0700), copies only the manifest's archives into `HOME/.cache`, verifies the
   copies, and sets `XDG_CACHE_HOME` to it. Concurrent runs never share a
   `HOME`, and the script removes it when the run ends.
   - The frp test fixture reads `~/.cache/bb-frp/<version>/`.
   - `@electron/get` reads `$XDG_CACHE_HOME/electron/<hash>/`, where the
     hash is the sha256 of the release directory URL. It checks the archive
     against Electron's bundled checksums before use.
3. Creates a short private directory (`/tmp/aq.XXXXXX`, mode 0700), mounts it
   at `/tmp/aq` inside the unit as `TMPDIR`, and removes it when the run
   ends. A Unix socket path must fit in 108 bytes, and a long
   `TMPDIR` breaks the tests that bind sockets under it.
4. Runs the command in a systemd user unit with:
   - `PrivateNetwork=yes`: loopback only, no DNS;
   - `CPUAffinity=0-7`;
   - `Nice=19`;
   - idle IO scheduling;
   - its own empty `/tmp` (`PrivateTmp=yes`) with only the run's `TMPDIR`
     mounted in, so `xvfb-run` puts its X socket there and the host's X and
     other sockets under `/tmp` are out of reach;
   - an empty read-only `/run`, which hides the host's resolver socket, the
     system and session buses and everything under `/run/user`;
   - empty read-only `/var`, `/srv`, `/mnt`, `/media` and `/opt`, and its own
     empty `/dev/shm`, so sockets and shared memory the host keeps there are
     out of reach;
   - an empty `/home` (`ProtectHome=tmpfs`) with only the checkout and the
     run's `HOME` mounted back;
   - every variable from the user manager unset, and an environment limited
     to `PATH`, `HOME`, `XDG_CACHE_HOME`, `TMPDIR`, `CI`, `LANG` and the two
     pnpm settings below (plus `DISPLAY` and `XAUTHORITY` from `xvfb-run`);
   - `npm_config_manage_package_manager_versions=false` and
     `npm_config_package_manager_strict_version=true`: pnpm does not try to
     download the version named in `packageManager`, and stops unless it is
     exactly that version. The guest must already have that pnpm on `PATH`,
     outside `/home`, `/tmp`, `/run`, `/var`, `/srv`, `/mnt`, `/media` and
     `/opt`, which the unit hides.

The checkout and the run directory must pass the same path checks as the
cache directory, and neither may be under `/tmp`, `/var/tmp` or `/run`, which
the unit replaces. As in provisioning, the script fails if the user manager
gained a variable while the unit started.

Both scripts stop their unit if they exit early or receive `SIGHUP`, `SIGINT`
or `SIGTERM`, and `run.sh` then removes the run's `HOME` and `TMPDIR`. A
`SIGKILL` cannot be trapped: after one, the unit runs on until its command
ends, and its directories stay behind.

The script adds no timeout and changes none. Test timeouts stay as the suite
defines them.
