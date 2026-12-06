"""Start-time release integrity (PLATFORM-04 production unit, ExecStartPre).

The service refuses to start unless:
  * the release directory's manifest SHA256 equals the owner-pinned value in a protected file
    outside the release (written by the deploy procedure; absence or mismatch = refuse);
  * every file listed in the manifest exists with the recorded SHA256 and nothing extra exists;
  * no file or directory in the release is writable.
Output is one sanitized JSON line; no paths beyond the release name.
"""
import hashlib
import json
import os
from pathlib import Path
import stat


class ReleaseCheckError(RuntimeError):
    pass


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _read_pin(pin_path):
    p = Path(pin_path)
    try:
        s = p.lstat()
    except FileNotFoundError:
        raise ReleaseCheckError('release pin missing') from None
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise ReleaseCheckError('release pin unsafe')
    value = p.read_text().strip()
    if len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
        raise ReleaseCheckError('release pin malformed')
    return value


def verify(release_dir, pin_path):
    release = Path(release_dir).resolve(strict=True)
    pin = _read_pin(pin_path)
    manifest_path = release / 'manifest.json'
    if _sha(manifest_path) != pin:
        raise ReleaseCheckError('manifest does not match the pinned release')
    manifest = json.loads(manifest_path.read_text())
    expected = manifest.get('files')
    if not isinstance(expected, dict) or not expected:
        raise ReleaseCheckError('manifest has no file list')
    actual = {}
    for p in sorted(release.rglob('*')):
        mode = p.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ReleaseCheckError('symlink inside release')
        if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
            raise ReleaseCheckError('writable entry inside release')
        if stat.S_ISREG(mode) and p != manifest_path:
            actual[str(p.relative_to(release))] = _sha(p)
    if release.stat().st_mode & 0o222:
        raise ReleaseCheckError('release directory writable')
    if actual != expected:
        raise ReleaseCheckError(f'{len(set(actual) ^ set(expected)) or sum(actual[k] != expected[k] for k in actual)} file(s) differ')
    return {'release': release.name, 'verified_files': len(actual), 'manifest_sha256': pin}
