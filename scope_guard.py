"""Portable local-volume boundary; reject redirection before probing its target."""
import ctypes
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

LOCAL_FILESYSTEMS = {'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs', 'tmpfs',
                     'ramfs', 'overlay', 'aufs', 'apfs', 'hfs', 'ufs', 'f2fs',
                     'vfat', 'exfat', 'ntfs', 'ntfs3'}


def local_spelling(value):
    """Normalize only unambiguous Windows extended drive paths, never UNC/devices."""
    value = str(value)
    if os.name == 'nt' and re.match(r'^\\\\\?\\[A-Za-z]:\\', value):
        plain = value[4:]
        # Extended paths preserve spellings ordinary Win32 paths may reinterpret.
        # Reject those instead of silently changing the file being addressed.
        if '/' in plain or any(part in ('.', '..') or part.endswith((' ', '.')) or ':' in part
               or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)',part,re.I)
               for part in plain[3:].split('\\') if part):
            raise ValueError('Ambiguous extended Windows path')
        return plain
    return value


def _windows_local_volume(anchor):
    kernel = ctypes.windll.kernel32
    # Accept fixed/removable local disks; reject network drives and SUBST redirections.
    if kernel.GetDriveTypeW(str(anchor)) not in (2, 3):
        return False
    device = ctypes.create_unicode_buffer(32768)
    if not kernel.QueryDosDeviceW(str(anchor).rstrip('\\'), device, len(device)):
        return False
    return device.value.startswith(('\\Device\\HarddiskVolume', '\\Device\\Volume'))


def _unescape_mount(value):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)


def _posix_mounts():
    if sys.platform.startswith('linux'):
        rows = Path('/proc/self/mountinfo').read_text(encoding='utf-8').splitlines()
        return [(_unescape_mount(row.split()[4]), row.split(' - ', 1)[1].split()[0])
                for row in rows]
    if sys.platform == 'darwin':
        output = subprocess.run(['/sbin/mount'], capture_output=True, text=True,
                                check=True, timeout=3).stdout
        mounts = []
        for line in output.splitlines():
            match = re.match(r'.+ on (.+) \(([^, )]+)', line)
            if match:
                mounts.append((match[1], match[2]))
        return mounts
    return []  # Unknown platforms fail closed.


def _posix_local_volume(path, mounts=None):
    if mounts is None:
        mounts = _posix_mounts()
    matches = [(mount, kind) for mount, kind in mounts
               if path == Path(mount) or Path(mount) in path.parents]
    return bool(matches) and max(matches, key=lambda item: len(item[0]))[1] in LOCAL_FILESYSTEMS


def local_path_allowed(cwd):
    if not isinstance(cwd, str) or not cwd or '\x00' in cwd:
        return False
    try:
        cwd = local_spelling(cwd)
    except ValueError:
        return False
    normalized = cwd.replace('\\', '/')
    if normalized.startswith('//') or '\\' in cwd and os.name != 'nt':
        return False
    if any(part.casefold() in {'.history', '..'} for part in normalized.split('/')):
        return False
    p = Path(cwd)
    if not p.is_absolute():
        return False
    try:
        if os.name == 'nt':
            if not _windows_local_volume(p.anchor):
                return False
        else:
            mounts = _posix_mounts()
            if not _posix_local_volume(p, mounts):
                return False
        for part in reversed((p, *p.parents)):
            # Classify each mount before lstat; an automounted/network child is excluded.
            if os.name != 'nt' and not _posix_local_volume(part, mounts):
                return False
            try:
                info = part.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
                return False
        return True
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False


def scope_path():
    return Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex'))) / 'kb-scope.json'


def machine_scope():
    path = scope_path()
    if not local_path_allowed(str(path)):
        raise ValueError('Scope configuration must be local and non-redirected')
    if not path.exists():
        return {'include_roots': [], 'exclude_roots': [], 'exclude_names': []}
    if path.stat().st_size > 65536:
        raise ValueError('Scope configuration exceeds 64KB')
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    keys = {'include_roots', 'exclude_roots', 'exclude_names'}
    if not isinstance(config, dict) or set(config) - keys:
        raise ValueError('Invalid machine-local scope fields')
    for key in keys:
        values = config.setdefault(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError('Scope fields must contain nonempty strings')
        for value in values:
            if key == 'exclude_names':
                if '/' in value or '\\' in value or value in ('.', '..'):
                    raise ValueError('Excluded names must be single path components')
            elif not Path(value).is_absolute() or '..' in Path(value).parts:
                raise ValueError('Scope roots must be absolute paths without parent traversal')
    return config


def _within(path, root):
    # Lexical comparison only: never resolve an excluded target or network share.
    return Path(os.path.normcase(local_spelling(path))).is_relative_to(Path(os.path.normcase(local_spelling(root))))


def _excluded(path, config):
    return (any(_within(path, root) for root in config['exclude_roots']) or
            any(part.casefold() in {v.casefold() for v in config['exclude_names']} for part in path.parts))


def allowed(cwd):
    if not isinstance(cwd, str) or not cwd:
        return False
    try:
        cwd = local_spelling(cwd)
        # Apply exclusions before any filesystem inspection of the target.
        if _excluded(Path(cwd), machine_scope()):
            return False
        return local_path_allowed(cwd)
    except (OSError, ValueError, TypeError):
        return False


def project_allowed(cwd):
    if not isinstance(cwd, str) or not cwd:
        return False
    try:
        cwd = local_spelling(cwd)
        config = machine_scope()
        path = Path(cwd)
        if _excluded(path, config):
            return False
        if config['include_roots'] and not any(_within(path, root) for root in config['include_roots']):
            return False
        return local_path_allowed(cwd)
    except (OSError, ValueError, TypeError):
        return False


def check(cwd):
    if not allowed(str(cwd)):
        raise ValueError('Outside local-volume KB scope or redirected/excluded path')
