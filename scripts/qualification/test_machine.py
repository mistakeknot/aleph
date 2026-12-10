import hashlib
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import guest
import machine


class MachineTest(unittest.TestCase):
    def test_device_boundary(self):
        shared = [
            "/usr/bin/qemu-system-x86_64", "-no-user-config", "-nodefaults",
            "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "8", "-m", "16384",
            "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
            "-drive", "file=disk.raw,format=raw,if=virtio,cache=writeback",
            "-device", "isa-debug-exit,iobase=0xf4,iosize=4",
        ]
        for phase, devices in [
            ("provision", ["-netdev", "tap,id=egress,ifname=fixture,script=no,downscript=no",
                           "-device", "virtio-net-pci,netdev=egress"]),
            ("test", ["-nic", "none"]),
        ]:
            self.assertEqual(machine.machine_command(phase, "fixture"), shared + [
                "-fw_cfg", f"name=opt/qualification/phase,string={phase}", *devices,
            ])
        with self.assertRaises(ValueError):
            machine.machine_command("provision", "tap,extra")

    def test_phase_environment(self):
        with patch.dict(os.environ, {"QUALIFICATION_FIXTURE": "marker"}):
            with tempfile.TemporaryDirectory() as directory:
                machine.Run().execute([sys.executable, "-I", "-c",
                    "import os; assert 'QUALIFICATION_FIXTURE' not in os.environ"], directory, 0)
            [(argv, env, cwd)] = guest.phase_command("provision")
            self.assertEqual(set(env), {"PATH", "HOME"})
            self.assertEqual(argv[0], "/usr/bin/node")
            self.assertEqual(cwd, guest.HOME)
            verify, suite = guest.phase_command("test")
            self.assertIn("--verify", verify[0])
            self.assertEqual(suite[0][suite[0].index("-f") + 1], str(guest.HOME / ".Xauthority"))
            self.assertEqual(suite[0][-2:], ["--concurrency=1", "--force"])

    def test_cancellation_reaps_before_return(self):
        for stage in ("submission", "active"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                run = machine.Run()
                children = []

                def launch(argv, **kwargs):
                    if stage == "submission":
                        run.cancel(signal.SIGTERM, None)
                    child = subprocess.Popen(argv, **kwargs)
                    children.append(child)
                    if stage == "active":
                        wait = child.wait
                        def cancel_on_wait(timeout=None):
                            if timeout is not None:
                                run.cancel(signal.SIGTERM, None)
                                raise subprocess.TimeoutExpired(argv, timeout)
                            return wait()
                        child.wait = cancel_on_wait
                    return child

                with self.assertRaises(machine.Cancelled):
                    run.execute(["/bin/sleep", "300"], directory, 0, launch)
                self.assertEqual(len(children), 1)
                self.assertEqual(children[0].returncode, -signal.SIGKILL)

    def test_failed_provision_discards_private_disk_and_skips_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "fixture.raw"
            image.write_bytes(b"fixture image")
            run = machine.Run()
            execute = run.execute
            boots = []

            def fake_boot(argv, cwd, expected):
                if argv[0] == "/usr/bin/cp":
                    return execute(argv, cwd, expected)
                disk = Path(cwd) / "disk.raw"
                self.assertEqual(disk.read_bytes(), image.read_bytes())
                disk.write_bytes(b"provisioned")
                boots.append(disk)
                raise RuntimeError("fixture phase failure")

            with patch.object(run, "execute", fake_boot), self.assertRaisesRegex(RuntimeError, "phase failure"):
                run.qualify(image, hashlib.sha256(image.read_bytes()).hexdigest(), "fixture", directory)
            self.assertEqual(len(boots), 1)
            self.assertFalse(boots[0].exists())
            self.assertEqual(image.read_bytes(), b"fixture image")

    def test_each_run_sees_only_its_private_disk(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as marker:
            source = Path(directory) / "checkout"
            source.mkdir()
            marker.bind(str(source / "fixture.sock"))
            image = source / "base.raw"
            image.write_bytes(b"clean")
            run = machine.Run()
            execute = run.execute
            provisioned = []

            def boot(argv, cwd, expected):
                if argv[0] == "/usr/bin/cp":
                    return execute(argv, cwd, expected)
                disk = Path(cwd) / "disk.raw"
                self.assertEqual(list(Path(cwd).iterdir()), [disk])
                self.assertFalse(any(str(source) in arg for arg in argv))
                if "name=opt/qualification/phase,string=provision" in argv:
                    self.assertEqual(disk.read_bytes(), b"clean")
                    provisioned.append(disk)
                    disk.write_bytes(b"pinned fixture")
                else:
                    self.assertEqual(disk, provisioned[-1])
                    self.assertEqual(disk.read_bytes(), b"pinned fixture")
                    self.assertEqual(argv[-2:], ["-nic", "none"])

            with patch.object(run, "execute", boot):
                for _ in range(2):
                    run.qualify(image, hashlib.sha256(b"clean").hexdigest(), "fixture", directory)
            self.assertEqual(len(set(provisioned)), 2)
            self.assertTrue(all(not disk.exists() for disk in provisioned))
            self.assertEqual(image.read_bytes(), b"clean")


if __name__ == "__main__":
    unittest.main()
