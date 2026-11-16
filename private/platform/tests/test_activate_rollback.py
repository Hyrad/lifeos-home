"""deploy/activate.py: a run without --keep must always end with the baseline restored.

Serve, systemd, sudo and the filesystem locations are simulated; nothing touches the real host.
"""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import types
import unittest

DEPLOY = Path(__file__).resolve().parents[1] / 'deploy'
PORT = 10002
HOST = 'host.example.ts.net'
BASELINE = {'TCP': {'10000': {'HTTPS': True}},
            'Web': {f'{HOST}:10000': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:4173'}}}}}


def load():
    spec = importlib.util.spec_from_file_location('activate_under_test', DEPLOY / 'activate.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeHost:
    """Minimal model of tailscaled Serve + the user's systemd manager."""

    def __init__(self, mod, root, faults=()):
        self.mod, self.faults = mod, set(faults)
        self.serve = json.loads(json.dumps(BASELINE))
        self.unit_active = False
        self.calls = []
        mod.UNIT_DST = root / 'systemd/user/lifeos-platform.service'
        mod.SOCK = root / 'run/lifeos-platform/platform.sock'
        mod.ROOT = root / 'share/lifeos-platform'
        mod.CONFIG = root / 'config/platform.json'
        mod.STATE = root / 'state'
        (mod.ROOT / 'releases/R1').mkdir(parents=True)
        self.release = str(mod.ROOT / 'releases/R1')
        mod.existing_routes = lambda cfg, port: {'https://HOST:10000/': [200, 'abc']}
        mod.time.sleep = lambda s: None
        mod.run = self.run

    def done(self, args, rc=0, out=''):
        return subprocess.CompletedProcess(args, rc, out, '')

    def fail(self, args):
        raise subprocess.CalledProcessError(1, args)

    def run(self, *args, check=True):
        self.calls.append(args)
        a = list(args)
        sudo = a[:2] == ['sudo', '-n']
        if sudo:
            a = a[2:]
        if a[:4] == ['tailscale', 'serve', 'status', '--json']:
            return self.done(args, out=json.dumps(self.serve))
        if a[:2] == ['tailscale', 'serve']:
            if sudo and 'sudo-expired' in self.faults:
                return self.fail(args)
            if a[-1] == 'off':
                if 'off-fails' in self.faults:
                    return self.fail(args)
                self.serve['TCP'].pop(str(PORT), None)
                self.serve['Web'].pop(f'{HOST}:{PORT}', None)
            else:
                if 'add-fails' in self.faults:
                    return self.fail(args)
                self.serve['TCP'][str(PORT)] = {'HTTPS': True}
                target = 'unix:/elsewhere.sock' if 'foreign-handler' in self.faults else a[-1]
                self.serve['Web'][f'{HOST}:{PORT}'] = {'Handlers': {'/': {'Proxy': target}}}
            return self.done(args)
        if a[0] == 'systemctl':
            verb = a[2]
            if verb == 'start':
                if 'start-fails' in self.faults:
                    return self.fail(args)
                self.unit_active = True
                self.mod.SOCK.parent.mkdir(parents=True, exist_ok=True)
                self.mod.SOCK.touch()
            elif verb == 'stop':
                self.unit_active = False
                if self.mod.SOCK.exists():
                    self.mod.SOCK.unlink()
            elif verb == 'is-active':
                return self.done(args, out='active\n' if self.unit_active else 'inactive\n')
            elif verb == 'daemon-reload' and 'reload-fails' in self.faults:
                return self.done(args, rc=1) if not check else self.fail(args)
            return self.done(args)
        if a[0] == 'ss':
            return self.done(args)
        if str(a[1]).endswith('stage.py'):
            return self.done(args)
        if 'check-config' in a:
            return self.done(args, out='{}')
        if str(a[1]).endswith('accept.py'):
            if 'accept-interrupt' in self.faults:
                os.kill(os.getpid(), signal.SIGINT)
            if 'accept-sigterm' in self.faults:
                os.kill(os.getpid(), signal.SIGTERM)
            if 'accept-sighup' in self.faults:
                os.kill(os.getpid(), signal.SIGHUP)
            return self.done(args, rc=1 if 'accept-fails' in self.faults else 0, out='log')
        raise AssertionError(f'unexpected command {args}')


class RehearsalAlwaysRollsBack(unittest.TestCase):
    def setUp(self):
        self.saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        for s, h in self.saved.items():
            signal.signal(s, h)
        self.tmp.cleanup()

    def rehearse(self, *faults, keep=False):
        mod = load()
        host = FakeHost(mod, self.root, faults)
        mod.UNIT_SRC = self.root / 'unit.template'
        mod.UNIT_SRC.write_text('[Service]\n')
        mod.SUDO_SERVE = True
        args = types.SimpleNamespace(port=PORT, release=host.release, evidence=str(self.root / 'ev'), keep=keep)
        try:
            rc = mod.activate(args)
        except SystemExit as e:
            rc = e
        return mod, host, rc

    def assert_baseline(self, mod, host):
        self.assertEqual(host.serve, BASELINE)
        self.assertFalse(host.unit_active)
        self.assertFalse(mod.UNIT_DST.exists())
        self.assertFalse(mod.SOCK.exists())
        self.assertFalse((mod.ROOT / 'current').is_symlink())

    def rollback_record(self):
        return json.loads((self.root / 'ev/rollback.json').read_text())

    def test_success_without_keep_rolls_back(self):
        mod, host, rc = self.rehearse()
        self.assertEqual(rc, 0)
        self.assert_baseline(mod, host)
        self.assertTrue(all(v for k, v in self.rollback_record().items() if k not in ('steps', 'errors', 'serve_sha256')))

    def test_failures_roll_back_and_return_nonzero(self):
        for fault in ('start-fails', 'add-fails', 'accept-fails', 'sudo-expired'):
            with self.subTest(fault=fault):
                self.tearDown(); self.setUp()
                mod, host, rc = self.rehearse(fault)
                self.assertEqual(rc, 1)
                self.assert_baseline(mod, host)
                self.assertTrue((self.root / 'ev/activation-failure.json').exists())

    def test_signals_during_activation_roll_back(self):
        for fault in ('accept-interrupt', 'accept-sigterm', 'accept-sighup'):
            with self.subTest(fault=fault):
                self.tearDown(); self.setUp()
                mod, host, rc = self.rehearse(fault)
                self.assertEqual(rc, 1)
                self.assert_baseline(mod, host)
                self.assertIn('signal', (self.root / 'ev/activation-failure.json').read_text())

    def test_failed_serve_removal_still_removes_unit_and_link_and_fails_loudly(self):
        mod, host, rc = self.rehearse('accept-fails', 'off-fails')
        self.assertIsInstance(rc, SystemExit)
        self.assertIn('ROLLBACK INCOMPLETE', str(rc))
        self.assertFalse(mod.UNIT_DST.exists())
        self.assertFalse(host.unit_active)
        self.assertFalse((mod.ROOT / 'current').is_symlink())
        rec = self.rollback_record()
        self.assertFalse(rec['serve_equals_baseline'])
        self.assertTrue(rec['errors'])

    def test_foreign_handler_is_left_alone_but_unit_removed(self):
        mod, host, rc = self.rehearse('foreign-handler')
        self.assertIsInstance(rc, SystemExit)
        self.assertIn(f'{HOST}:{PORT}', host.serve['Web'])  # not ours: never removed
        self.assertFalse(mod.UNIT_DST.exists())
        self.assertFalse(host.unit_active)
        self.assertFalse((mod.ROOT / 'current').is_symlink())
        self.assertTrue(any('not the platform socket' in e for e in self.rollback_record()['errors']))

    def test_daemon_reload_failure_does_not_skip_link_restore(self):
        mod, host, rc = self.rehearse('reload-fails')
        self.assertIsInstance(rc, SystemExit)
        self.assertFalse((mod.ROOT / 'current').is_symlink())
        self.assertFalse(mod.UNIT_DST.exists())

    def test_existing_release_link_is_restored(self):
        mod = load()
        host = FakeHost(mod, self.root)
        (mod.ROOT / 'releases/R0').mkdir()
        (mod.ROOT / 'current').symlink_to('releases/R0')
        mod.UNIT_SRC = self.root / 'unit.template'
        mod.UNIT_SRC.write_text('[Service]\n')
        args = types.SimpleNamespace(port=PORT, release=host.release, evidence=str(self.root / 'ev'), keep=False)
        self.assertEqual(mod.activate(args), 0)
        self.assertEqual(os.readlink(mod.ROOT / 'current'), 'releases/R0')

    def test_keep_leaves_it_active(self):
        mod, host, rc = self.rehearse(keep=True)
        self.assertEqual(rc, 0)
        self.assertTrue(host.unit_active)
        self.assertIn(f'{HOST}:{PORT}', host.serve['Web'])


if __name__ == '__main__':
    unittest.main()
