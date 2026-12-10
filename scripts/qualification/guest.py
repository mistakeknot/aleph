#!/usr/bin/python3 -I
import os
from pathlib import Path
import pwd
import subprocess
import traceback

INSTALL = Path("/opt/qualification")
HOME = Path("/var/lib/qualification")
CACHE = HOME / ".cache"
CHECKOUT = Path("/work/checkout")
PHASE = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/qualification/phase/raw")


def phase_command(phase):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(HOME)}
    verify = ["/usr/bin/node", str(INSTALL / "provision.mjs"), "--cache", str(CACHE)]
    if phase == "provision":
        return [(verify, env, HOME)]
    if phase != "test":
        raise ValueError("unknown machine phase")
    env.update(XDG_CACHE_HOME=str(CACHE), TMPDIR="/tmp/aq", CI="1", LANG="C.UTF-8",
               npm_config_manage_package_manager_versions="false",
               npm_config_package_manager_strict_version="true")
    suite = ["/usr/bin/taskset", "-c", "0-7", "/usr/bin/nice", "-n", "19",
             "/usr/bin/ionice", "-c3", "/usr/bin/xvfb-run", "-a", "-f",
             str(HOME / ".Xauthority"), "pnpm", "exec", "turbo", "run", "test",
             "--concurrency=1", "--force"]
    return [(verify + ["--verify"], env, HOME), (suite, env, CHECKOUT)]


def qualify():
    phase = PHASE.read_bytes().decode("ascii").rstrip("\x00")
    commands = phase_command(phase)
    account = pwd.getpwnam("qualification")
    if account.pw_uid == 0 or account.pw_gid == 0:
        raise ValueError("unprivileged qualification account required")
    if phase == "test" and {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        raise RuntimeError("offline boot has an unexpected interface")
    private = [HOME, CACHE] if phase == "provision" else [Path("/tmp/aq")]
    for directory in private:
        directory.mkdir(mode=0o700)
    for directory in reversed(private):
        os.chown(directory, account.pw_uid, account.pw_gid)
    for argv, env, cwd in commands:
        subprocess.run(argv, cwd=cwd, env=env, user=account.pw_uid,
                       group=account.pw_gid, extra_groups=[], umask=0o077,
                       stdin=subprocess.DEVNULL, check=True)


if __name__ == "__main__":
    result = 0x11
    try:
        qualify()
        os.sync()
        result = 0x10
    except Exception:
        traceback.print_exc()
    finally:
        with open("/dev/port", "wb", buffering=0) as port:
            port.seek(0xf4)
            port.write(bytes([result]))
