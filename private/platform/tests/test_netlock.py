"""Egress lock: structure, real enforcement in a child process, and fail-closed startup."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lifeos_platform import netlock  # noqa: E402
from lifeos_platform import server as srv  # noqa: E402
from support import base_config, write_config  # noqa: E402

LINUX64 = platform.system() == 'Linux' and platform.machine() == 'x86_64'


class FilterProgramTests(unittest.TestCase):
    def test_program_jumps_stay_inside_and_end_in_returns(self):
        prog = netlock.socket_filter_program()
        self.assertLessEqual(len(prog), 64)
        for pc, (code, jt, jf, k) in enumerate(prog):
            if code in (netlock.JEQ_K, netlock.JGE_K):
                self.assertLess(pc + 1 + jt, len(prog))
                self.assertLess(pc + 1 + jf, len(prog))
        self.assertTrue(all(code == netlock.RET_K for code, *_ in prog[-5:]))
        self.assertEqual(prog[0], (netlock.LD_W_ABS, 0, 0, netlock.OFF_ARCH))


class ApplyPreconditionTests(unittest.TestCase):
    def test_refuses_when_threads_exist(self):
        ev = threading.Event()
        t = threading.Thread(target=ev.wait); t.start()
        try:
            with self.assertRaisesRegex(netlock.NetlockError, 'before any thread'):
                netlock.apply()
        finally:
            ev.set(); t.join()

    def test_refuses_without_landlock_network_abi(self):
        for abi in (0, 1, 3):
            with self.subTest(abi=abi), patch.object(netlock, 'landlock_abi', return_value=abi), \
                    patch.object(netlock.threading, 'active_count', return_value=1):
                with self.assertRaisesRegex(netlock.NetlockError, 'Landlock network rules unavailable'):
                    netlock.apply()

    def test_refuses_other_platforms(self):
        with patch.object(netlock.platform, 'machine', return_value='aarch64'):
            with self.assertRaisesRegex(netlock.NetlockError, 'unsupported platform'):
                netlock.apply()

    def test_transport_requires_verifying_tls(self):
        import ssl
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        with self.assertRaises(netlock.NetlockError):
            netlock.https_transport('api.example.test', context=ctx)


    def test_connect_order_prefers_ipv4_and_is_bounded(self):
        import socket as so
        addrs = [(so.AF_INET6, f'2001:db8::{i}') for i in range(5)] + [(so.AF_INET, f'192.0.2.{i}') for i in range(5)]
        order = netlock.connect_order(addrs)
        self.assertEqual([f for f, _ in order], [so.AF_INET] * 3 + [so.AF_INET6] * 3)
        self.assertEqual(order[0], (so.AF_INET, '192.0.2.0'))
        self.assertEqual(netlock.connect_order([(so.AF_INET6, '2001:db8::1')]), [(so.AF_INET6, '2001:db8::1')])


CHILD = r'''
import json, socket, sys
sys.path.insert(0, sys.argv[1])
from lifeos_platform import netlock
st = netlock.apply()
srv = socket.socket(socket.AF_UNIX); srv.close()   # AF_UNIX still allowed
print(json.dumps(st))
'''


@unittest.skipUnless(LINUX64 and netlock.landlock_abi() >= 4, 'needs Linux x86_64 with Landlock ABI >= 4')
class RealEnforcementTests(unittest.TestCase):
    """Runs apply() in a throwaway child process (the lock is irreversible for that process)."""

    def test_child_lock_applies_and_self_test_observes_every_denial(self):
        r = subprocess.run([sys.executable, '-I', '-c', CHILD, str(ROOT)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        st = json.loads(r.stdout)
        self.assertGreaterEqual(st['landlock_abi'], 4)
        self.assertEqual(st['tcp_connect_ports'], [443])
        self.assertEqual(st['self_test'], {
            'tcp_connect_non_443': 'EACCES', 'tcp_bind': 'EACCES', 'mptcp': 'EPROTONOSUPPORT', 'sctp': 'EPROTONOSUPPORT',
            'udp': 'EPROTONOSUPPORT', 'udp6': 'EPROTONOSUPPORT', 'raw': 'EPROTONOSUPPORT',
            'packet_family': 'EAFNOSUPPORT', 'io_uring': 'EPERM'})

    def test_threads_started_after_lock_inherit_it(self):
        code = CHILD.replace("print(json.dumps(st))", '''
import threading, errno
res = {}
def worker():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.connect(("127.0.0.1", 9)); res["r"] = "connected"
    except OSError as e:
        res["r"] = errno.errorcode[e.errno]
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM); res["u"] = "created"
    except OSError as e:
        res["u"] = errno.errorcode[e.errno]
t = threading.Thread(target=worker); t.start(); t.join()
print(json.dumps(res))''')
        r = subprocess.run([sys.executable, '-I', '-c', code, str(ROOT)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {'r': 'EACCES', 'u': 'EPROTONOSUPPORT'})


class FailClosedStartupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        cfg = base_config(folder)
        cfg.pop('wine_source')
        cfg['resources']['wine']['enabled'] = False
        cfg['resources']['home']['device_api'] = True
        self.config = folder / 'platform.json'
        write_config(self.config, cfg)
        creds = folder / 'creds'; creds.mkdir(mode=0o700)
        for name in ('tailscale-oauth-id', 'tailscale-oauth-secret'):
            (creds / name).write_text('fixture-not-a-credential\n'); (creds / name).chmod(0o600)
        self.env = patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(creds)})
        self.env.start(); self.addCleanup(self.env.stop)
        self.sock = folder / 'platform.sock'

    def test_lock_failure_refuses_to_start_and_opens_no_socket(self):
        with patch.object(netlock, 'apply', side_effect=netlock.NetlockError('Landlock network rules unavailable (ABI 0)')), \
                patch.object(srv, 'PlatformServer') as server:
            with self.assertRaisesRegex(SystemExit, 'egress lock unavailable'):
                srv.main(['--config', str(self.config), '--socket', str(self.sock)])
            server.assert_not_called()
        self.assertFalse(self.sock.exists())

    def test_lock_applied_before_server_and_transport_pinned(self):
        order = []
        with patch.object(netlock, 'apply', side_effect=lambda: order.append('lock') or {'landlock_abi': 8, 'tcp_connect_ports': [443]}), \
                patch.object(srv, 'PlatformServer') as server, \
                patch.object(netlock, 'https_transport', side_effect=lambda host: order.append(f'transport:{host}') or (lambda *a: None)):
            server.side_effect = lambda *a, **k: order.append('server') or (_ for _ in ()).throw(KeyboardInterrupt())
            with self.assertRaises(KeyboardInterrupt):
                srv.main(['--config', str(self.config), '--socket', str(self.sock)])
        self.assertEqual(order, ['lock', 'transport:api.tailscale.com', 'server'])

    def test_wine_with_device_api_runs_under_the_lock_with_locked_transport(self):
        cfg = json.loads(self.config.read_text())
        cfg['resources']['wine']['enabled'] = True
        cfg['wine_source'] = {'source_page': 'a' * 32, 'source_parent': 'b' * 32}
        write_config(self.config, cfg)
        creds = Path(os.environ['CREDENTIALS_DIRECTORY'])
        (creds / 'notion-token').write_text('ntn_' + 'x' * 40 + '\n'); (creds / 'notion-token').chmod(0o600)
        order = []
        reader = type('R', (), {'transport': None})()
        fake_server = type('S', (), {'reader': reader, 'release': 'r', 'egress': None,
                                     '__enter__': lambda self: self, '__exit__': lambda self, *a: None,
                                     'serve_forever': lambda self: (_ for _ in ()).throw(KeyboardInterrupt())})()
        with patch.object(netlock, 'apply', side_effect=lambda: order.append('lock') or {'landlock_abi': 8, 'tcp_connect_ports': [443]}), \
                patch.object(netlock, 'https_transport', side_effect=lambda host, **k: order.append(f'transport:{host}') or (lambda *a: None)), \
                patch.object(srv, 'PlatformServer', side_effect=lambda *a, **k: order.append('server') or fake_server):
            with self.assertRaises(KeyboardInterrupt):
                srv.main(['--config', str(self.config), '--socket', str(self.sock)])
        self.assertEqual(order, ['lock', 'transport:api.tailscale.com', 'server', 'transport:api.notion.com'])
        self.assertTrue(callable(reader.transport))

    def test_wine_without_device_api_still_locks_before_any_egress(self):
        cfg = json.loads(self.config.read_text())
        cfg['resources']['home']['device_api'] = False
        cfg['resources']['wine']['enabled'] = True
        cfg['wine_source'] = {'source_page': 'a' * 32, 'source_parent': 'b' * 32}
        write_config(self.config, cfg)
        creds = Path(os.environ['CREDENTIALS_DIRECTORY'])
        (creds / 'notion-token').write_text('ntn_' + 'x' * 40 + '\n'); (creds / 'notion-token').chmod(0o600)
        with patch.object(netlock, 'apply', side_effect=netlock.NetlockError('no landlock')), patch.object(srv, 'PlatformServer') as server:
            with self.assertRaisesRegex(SystemExit, 'egress lock unavailable'):
                srv.main(['--config', str(self.config), '--socket', str(self.sock)])
            server.assert_not_called()

    def test_missing_or_unsafe_credentials_refuse_start_before_lock_or_socket(self):
        creds = Path(os.environ['CREDENTIALS_DIRECTORY'])
        for case in ('missing', 'unsafe'):
            with self.subTest(case=case):
                f = creds / 'tailscale-oauth-secret'
                if case == 'missing':
                    f.unlink()
                else:
                    f.write_text('fixture\n'); f.chmod(0o644)
                with patch.object(netlock, 'apply', return_value={'landlock_abi': 8, 'tcp_connect_ports': [443]}), \
                        patch.object(srv, 'PlatformServer') as server:
                    with self.assertRaises((SystemExit, ValueError, FileNotFoundError)):
                        srv.main(['--config', str(self.config), '--socket', str(self.sock)])
                    server.assert_not_called()
                f.write_text('fixture-not-a-credential\n'); f.chmod(0o600)
        self.assertFalse(self.sock.exists())

    def test_invalid_or_unsafe_policy_refuses_start(self):
        for case in ('json', 'mode', 'unknown-key'):
            with self.subTest(case=case):
                good = self.config.read_text()
                if case == 'json':
                    self.config.write_text('{not json')
                elif case == 'mode':
                    self.config.chmod(0o644)
                else:
                    c = json.loads(good); c['extra'] = 1; self.config.write_text(json.dumps(c))
                with patch.object(netlock, 'apply') as lock, patch.object(srv, 'PlatformServer') as server:
                    with self.assertRaises(Exception):
                        srv.main(['--config', str(self.config), '--socket', str(self.sock)])
                    lock.assert_not_called(); server.assert_not_called()
                self.config.write_text(good); self.config.chmod(0o600)

    def test_no_credentials_directory_refuses_start(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CREDENTIALS_DIRECTORY', None)
            with patch.object(srv, 'PlatformServer') as server:
                with self.assertRaisesRegex(SystemExit, 'no protected credential directory'):
                    srv.main(['--config', str(self.config), '--socket', str(self.sock)])
                server.assert_not_called()

    def test_no_device_api_means_no_lock_and_no_ip(self):
        cfg = json.loads(self.config.read_text())
        cfg['resources']['home']['device_api'] = False
        write_config(self.config, cfg)
        with patch.object(netlock, 'apply') as lock, patch.object(srv, 'PlatformServer') as server:
            server.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                srv.main(['--config', str(self.config), '--socket', str(self.sock)])
            lock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
