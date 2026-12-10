import fcntl
import os
from pathlib import Path
import pwd
import socket
import stat
import subprocess
import sys


def backend():
    if sys.platform == 'linux':
        return 'linux'
    if sys.platform == 'darwin':
        return 'macos'
    raise ValueError('unsupported platform')


def account(user):
    try:
        return pwd.getpwnam(user)
    except KeyError as exc:
        raise ValueError('unknown operator login') from exc


def host_key(name):
    return name.split('.', 1)[0].casefold()


def host_name():
    return host_key(socket.gethostname())


def identity(user, writing=False, argv=None):
    info = account(user)
    uid = os.getuid()
    if uid == 0:
        if info.pw_uid == 0:
            raise ValueError('operator must have a non-root login')
        if backend() == 'macos':
            raise ValueError('run as ' + user)
        if writing:
            if argv is None:
                raise ValueError('write requires operator process')
            return subprocess.run(['runuser', '-u', user, '--', *argv]).returncode
    elif uid != info.pw_uid:
        raise ValueError('run as ' + user)
    return None


def expand(value, user):
    if value == '~' or value.startswith('~/'):
        return str(Path(account(user).pw_dir) / value[2:])
    if value and not Path(value).is_absolute():
        raise ValueError('path must be absolute or operator-relative')
    return value


def durable_sync(fd):
    if backend() == 'macos':
        try:
            fcntl.fcntl(fd, getattr(fcntl, 'F_FULLFSYNC', 51))
        except OSError:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise
            os.fsync(fd)
    else:
        os.fsync(fd)
