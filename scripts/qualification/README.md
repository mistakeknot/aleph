# Offline qualification

The launcher boots a private copy of a prepared Linux x86-64 raw disk twice.
The first boot downloads the pinned archives. Only a successful first boot can
start the second, which has no network device. The disk contains the guest OS,
toolchain, runner, checkout and installed dependencies. QEMU exposes the disk,
a write-only-from-the-guest's-perspective serial log (stdin is closed), the
phase selector and an exit-status device. It exposes no host directory,
management channel, shared filesystem or forwarded socket.

## Host interface

    scripts/qualification/run.sh /path/to/image.raw IMAGE_SHA256 PROVISION_TAP

The host operator supplies the independently recorded digest of the approved
image and an already configured, dedicated provisioning TAP. The TAP must be
attached only to the restricted provisioning network. Its egress policy and
the provenance of the image are operator inputs. A bridge to the general host
network is unsuitable. Record the image digest, runner revision, checkout
revision, launcher exit status and serial output with each result.

The launcher needs Python 3, GNU cp, QEMU/KVM, space for a private raw disk in
/var/tmp and an unprivileged machine account with access to its assigned TAP
and KVM. Assign CPUs 0–7, nice 19 and idle I/O to the launcher's containing
service and use control-group kill mode. Each boot has eight virtual CPUs and
16 GiB RAM. Reserve capacity and the TAP before launch. The launcher verifies
the digest of the private copy before booting. On HUP, INT or TERM it reaps
the foreground child before discarding its disk. If the launcher is forcibly
killed, the containing service owns termination and stale-disk cleanup.

## Prepared image

Install guest.py, provision.mjs and artifacts.json under /opt/qualification,
owned by root, and enable qualification.service in the guest image. The image
must have the qemu_fw_cfg driver, /dev/port, serial console, /proc, systemd,
and a working CA store. Provisioning uses the guest's network configuration.
The offline boot must reach multi-user.target with only loopback. Keep the
image credential-free, with no host mounts, guest agents, remote filesystems,
checkout startup hooks or other network clients. The trusted image builder
pins the checkout, installs its exact dependencies guest-locally and records
the resulting disk digest. Keep transient sockets and host configuration out
of these inputs.

Create an unprivileged qualification user with a private group and no
administrative privileges. Put the writable checkout at /work/checkout. Leave
/var/lib/qualification and /tmp/aq absent. Supply /usr/bin/node, the pnpm
version from packageManager, Xvfb, xauth and the checkout's build and test
prerequisites. The service creates the private home and cache on the first
boot. It invokes the root-owned downloader directly as the qualification user
with explicit PATH and HOME. That process reads only manifest URLs, checks
each HTTPS redirect against the three allowed hosts, and verifies SHA-256
before publishing. The Linux cache walker opens directories without following
symlinks and publishes through a held parent directory descriptor.

On the second boot the service checks that only loopback exists, creates a
short private TMPDIR, and verifies the archives offline. It runs the existing
suite with Xvfb's authentication cookie at the private home's .Xauthority:

    xvfb-run -a -f "$HOME/.Xauthority" pnpm exec turbo run test --concurrency=1 --force

The guest service synchronizes disk writes before reporting success via
isa-debug-exit. Status 33 from QEMU signifies success. A normal poweroff, a
failed bootstrap, a signal or a failed command cannot advance the run as a
successful phase. Suite timeouts remain those of the checkout.

## Fixture checks

    pnpm exec turbo run test --filter=@bb/scripts -- qualification-artifacts.test.mjs

The Linux fixtures exercise cache path replacement, argument and environment
construction, and cancellation without starting a VM or contacting any host.
The manifest checks compare the archive pins with frp-client, the lockfile and
Electron's bundled checksums. A full qualification also requires the approved
image and host network attachment.
