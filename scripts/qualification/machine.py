#!/usr/bin/python3 -I
import argparse
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

CLEAN_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
SUCCESS = 33


def machine_command(phase, tap):
    if phase not in ("provision", "test") or not re.fullmatch(r"[a-zA-Z0-9_-]{1,15}", tap):
        raise ValueError("invalid machine configuration")
    network = ["-nic", "none"] if phase == "test" else [
        "-netdev", f"tap,id=egress,ifname={tap},script=no,downscript=no",
        "-device", "virtio-net-pci,netdev=egress",
    ]
    return [
        "/usr/bin/qemu-system-x86_64", "-no-user-config", "-nodefaults",
        "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "8", "-m", "16384",
        "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
        "-drive", "file=disk.raw,format=raw,if=virtio,cache=writeback",
        "-device", "isa-debug-exit,iobase=0xf4,iosize=4",
        "-fw_cfg", f"name=opt/qualification/phase,string={phase}", *network,
    ]


class Cancelled(Exception):
    pass


class Run:
    def __init__(self):
        self.cancelled = False

    def cancel(self, signum, frame):
        self.cancelled = True

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def execute(self, argv, directory, expected, spawn=subprocess.Popen):
        self.check()
        child = spawn(argv, cwd=directory, env=CLEAN_ENV, stdin=subprocess.DEVNULL,
                      close_fds=True, start_new_session=True)
        try:
            while True:
                self.check()
                try:
                    code = child.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            self.check()
            if code != expected:
                raise RuntimeError(f"{Path(argv[0]).name} exited {code}, expected {expected}")
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()

    def qualify(self, image, digest, tap, scratch="/var/tmp"):
        commands = [machine_command(phase, tap) for phase in ("provision", "test")]
        with tempfile.TemporaryDirectory(prefix="qualification-", dir=scratch) as directory:
            self.execute(["/usr/bin/cp", "--sparse=always", "--reflink=auto", "--",
                          str(image.resolve(strict=True)), "disk.raw"], directory, 0)
            actual = hashlib.sha256()
            with (Path(directory) / "disk.raw").open("rb") as disk:
                while block := disk.read(8 << 20):
                    self.check()
                    actual.update(block)
            if actual.hexdigest() != digest:
                raise ValueError("prepared disk digest mismatch")
            for command in commands:
                self.execute(command, directory, SUCCESS)


def main():
    parser = argparse.ArgumentParser(description="Boot a private qualification disk twice")
    parser.add_argument("image", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("provision_tap")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("use the unprivileged machine account")
    run = Run()
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, run.cancel)
    try:
        run.qualify(args.image, args.sha256, args.provision_tap)
    except (Cancelled, OSError, RuntimeError, ValueError) as error:
        sys.exit(f"qualification failed: {error or 'cancelled'}")


if __name__ == "__main__":
    main()
