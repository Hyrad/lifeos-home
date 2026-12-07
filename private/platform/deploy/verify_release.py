#!/usr/bin/python3
"""PLATFORM-04 release trust anchor. Standalone (stdlib only), installed OUTSIDE the release it verifies.

Production layout (installed by the deploy procedure with sudo, root:root, read-only):
    /etc/lifeos-platform/verify-release.py   (this file, 0444)
    /etc/lifeos-platform/release.sha256      (owner-approved manifest SHA256, 0444)
The production unit runs it as ExecStartPre with /usr/bin/python3 -I, so neither the code nor the pin can be
changed by the unprivileged service user or by any process running as that user.

Refuses (exit 1, one JSON line) unless:
  * the anchor files (this script and the pin) and their directory are owned by the expected owner
    (--anchor-owner root: uid 0) and not writable by group/other (and, for root, not owned by the caller);
  * the pin is exactly one lowercase SHA256;
  * the release's manifest.json hashes to the pin;
  * every manifest file exists with its recorded SHA256, nothing extra exists, no symlinks, nothing writable.
Never imports anything from the release. Output contains the release name only, no other paths.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys


class Refused(Exception):
    pass


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def root_is_mapped():
    """False inside a user namespace that does not map uid 0 (e.g. a sandboxed user-manager unit), where root-owned
    files appear as the overflow uid and ownership cannot be verified strictly."""
    try:
        for line in Path('/proc/self/uid_map').read_text().splitlines():
            inside, outside, count = (int(x) for x in line.split())
            if inside <= 0 < inside + count and outside == 0:
                return True
        return False
    except (OSError, ValueError):
        return False


def check_anchor(path, owner_uid, what):
    try:
        s = Path(path).lstat()
    except FileNotFoundError:
        raise Refused(f'{what} missing') from None
    if stat.S_ISLNK(s.st_mode):
        raise Refused(f'{what} is a symlink')
    if s.st_uid != owner_uid:
        raise Refused(f'{what} not owned by the anchor owner')
    if s.st_mode & 0o022:
        raise Refused(f'{what} writable by group/other')


def read_pin(pin, owner_uid):
    check_anchor(Path(pin).parent, owner_uid, 'anchor directory')
    check_anchor(pin, owner_uid, 'release pin')
    if not stat.S_ISREG(Path(pin).lstat().st_mode):
        raise Refused('release pin is not a regular file')
    value = Path(pin).read_text().strip()
    if len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
        raise Refused('release pin malformed')
    return value


def verify(release_dir, pin, owner_uid, self_path=None):
    if self_path is not None:
        check_anchor(self_path, owner_uid, 'verifier')
    expected_sha = read_pin(pin, owner_uid)
    release = Path(release_dir).resolve(strict=True)
    manifest_path = release / 'manifest.json'
    if _sha(manifest_path) != expected_sha:
        raise Refused('manifest does not match the pinned release')
    manifest = json.loads(manifest_path.read_text())
    expected = manifest.get('files')
    if not isinstance(expected, dict) or not expected:
        raise Refused('manifest has no file list')
    actual = {}
    for p in sorted(release.rglob('*')):
        mode = p.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise Refused('symlink inside release')
        if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
            raise Refused('writable entry inside release')
        if stat.S_ISREG(mode) and p != manifest_path:
            actual[str(p.relative_to(release))] = _sha(p)
    if release.stat().st_mode & 0o222:
        raise Refused('release directory writable')
    if actual != expected:
        raise Refused('release content differs from manifest')
    return {'release_ok': True, 'release': release.name, 'verified_files': len(actual), 'manifest_sha256': expected_sha}


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument('--release', required=True)
    p.add_argument('--pin', required=True)
    p.add_argument('--anchor-owner', choices=['root', 'self'], required=True,
                   help='root for production (/etc/lifeos-platform); self only for tests')
    a = p.parse_args(argv)
    owner = 0 if a.anchor_owner == 'root' else os.getuid()
    try:
        if a.anchor_owner == 'root' and os.getuid() == 0:
            raise Refused('must not run as root')
        if a.anchor_owner == 'root' and not root_is_mapped():
            raise Refused('root is not mapped in this namespace (sandboxed); run outside the sandbox (ExecStartPre=+)')
        out = verify(a.release, a.pin, owner, self_path=os.path.realpath(__file__))
    except Refused as e:
        print(json.dumps({'release_ok': False, 'reason': str(e)})); return 1
    except (OSError, ValueError) as e:
        print(json.dumps({'release_ok': False, 'reason': type(e).__name__})); return 1
    print(json.dumps(out)); return 0


if __name__ == '__main__':
    sys.exit(main())
