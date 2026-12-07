"""Authenticating gate for a loopback-only app on its own origin (Game Shelf): same identity/policy code as the platform."""
import contextlib
import http.client
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform import gate  # noqa: E402
from support import OWNER, whois_for, write_config  # noqa: E402

ORIGIN = 'https://gate.test.ts.net'


class FakeUpstream:
    def __init__(self, status=200, body=b'{"ok":true}', fail=False):
        self.status, self.body, self.fail, self.requests = status, body, fail, []

    def __call__(self, port):
        up = self
        class Conn:
            def request(self, method, path, body=None, headers=None):
                if up.fail:
                    raise OSError('refused')
                up.requests.append((port, method, path, body, dict(headers)))
            def getresponse(self):
                r = Mock(); r.status = up.status; r.read = lambda n: up.body
                r.getheaders = lambda: [('Content-Type', 'application/json'), ('Connection', 'keep-alive'), ('X-Shelf', '1')]
                return r
            def close(self): pass
        return Conn()


class GateHarness:
    def __init__(self, test, update=None, device_api=None, upstream=None):
        self.stack = contextlib.ExitStack(); test.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = {'schema': 1, 'origin': ORIGIN, 'owner_login': OWNER, 'authorization_expires_at': '2099-01-01T00:00:00Z',
                    'devices': ['nMac', 'nPad'], 'device_api': False, 'upstream_port': 4317}
        if update: update(self.cfg)
        self.path = self.folder / 'gate.json'; write_config(self.path, self.cfg)
        self.device, self.machine = 'nPad', True
        proxy = self.stack.enter_context(patch.object(gate, 'VerifiedProxy'))
        proof = proxy.return_value.__enter__.return_value
        proof.whois.side_effect = lambda address: whois_for(self.device, address, self.machine)
        self.upstream = upstream or FakeUpstream()
        self.server = gate.GateServer(str(self.folder / 'g.sock'), self.path, device_api, connect=self.upstream)
        t = threading.Thread(target=self.server.serve_forever, daemon=True); t.start()
        self.stack.callback(t.join); self.stack.callback(self.server.server_close); self.stack.callback(self.server.shutdown)

    def request(self, method, path, extra=None, body=None):
        h = {'Host': 'localhost', 'Tailscale-User-Login': OWNER, 'X-Forwarded-Host': 'gate.test.ts.net',
             'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '100.64.0.1'}
        h.update(extra or {}); h = {k: v for k, v in h.items() if v is not None}
        c = http.client.HTTPConnection('unix', timeout=5)
        c.sock = socket.socket(socket.AF_UNIX); c.sock.connect(str(self.folder / 'g.sock'))
        c.request(method, path, body=body, headers=h)
        r = c.getresponse(); data = r.read(); c.close()
        return r.status, dict(r.getheaders()), data


class GateTests(unittest.TestCase):
    def test_authorized_request_forwarded_with_loopback_host_and_identity_stripped(self):
        h = GateHarness(self)
        s, hdrs, body = h.request('GET', '/api/library?x=1', {'X-Shelf-Token': 'abc'})
        self.assertEqual((s, body), (200, b'{"ok":true}'))
        port, method, path, _, fwd = h.upstream.requests[0]
        self.assertEqual((port, method, path), (4317, 'GET', '/api/library?x=1'))
        self.assertEqual(fwd['Host'], '127.0.0.1:4317')
        self.assertEqual(fwd.get('X-Shelf-Token'), 'abc')
        for k in fwd:
            self.assertFalse(k.lower().startswith(('tailscale-', 'x-forwarded')), k)
        self.assertNotIn('Connection', hdrs)

    def test_write_requires_exact_origin_and_is_rewritten_to_loopback(self):
        h = GateHarness(self)
        self.assertEqual(h.request('POST', '/api/x', body=b'{}', extra={'Content-Type': 'application/json'})[0], 403)
        self.assertEqual(h.request('POST', '/api/x', body=b'{}', extra={'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(h.upstream.requests, [])
        s, _, _ = h.request('POST', '/api/x', body=b'{"a":1}', extra={'Origin': ORIGIN, 'Content-Type': 'application/json'})
        self.assertEqual(s, 200)
        fwd = h.upstream.requests[0][4]
        self.assertEqual(fwd['Origin'], 'http://127.0.0.1:4317'); self.assertEqual(h.upstream.requests[0][3], b'{"a":1}')

    def test_unknown_or_unlisted_device_never_reaches_upstream(self):
        h = GateHarness(self)
        h.device = 'nStranger'
        self.assertEqual(h.request('GET', '/')[0], 403)
        h.device = 'nPad'; h.machine = False
        self.assertEqual(h.request('GET', '/')[0], 403)
        self.assertEqual(h.upstream.requests, [])

    def test_remote_device_needs_device_api_evidence(self):
        h = GateHarness(self)
        h.machine = None  # LocalAPI omits MachineAuthorized for remote peers
        self.assertEqual(h.request('GET', '/')[0], 403)
        api = Mock(); api.verify.return_value = True
        h2 = GateHarness(self, lambda c: c.update(device_api=True), device_api=api)
        h2.machine = None
        self.assertEqual(h2.request('GET', '/')[0], 200)
        api.verify.return_value = False
        self.assertEqual(h2.request('GET', '/')[0], 403)

    def test_header_spoofing_and_wrong_origin_host_denied(self):
        h = GateHarness(self)
        for extra in [{'X-Forwarded-Host': 'gate.test.ts.net:10002'}, {'X-Forwarded-Proto': 'http'}, {'Host': 'gate.test.ts.net'},
                      {'Tailscale-User-Login': 'other@example.test'}, {'Sec-Fetch-Site': 'cross-site'}, {'Tailscale-User-Login': None}]:
            with self.subTest(extra=extra):
                self.assertIn(h.request('GET', '/', extra)[0], (401, 403))
        self.assertEqual(h.upstream.requests, [])

    def test_limits_paths_and_upstream_failure(self):
        h = GateHarness(self)
        self.assertEqual(h.request('GET', '/a/../b')[0], 404)
        # oversized declared length is refused before any body is read (client sends headers only)
        self.assertEqual(h.request('POST', '/x', extra={'Origin': ORIGIN, 'Content-Length': str(gate.MAX_BODY + 1)})[0], 413)
        self.assertEqual(h.upstream.requests, [])
        h2 = GateHarness(self, upstream=FakeUpstream(fail=True))
        self.assertEqual(h2.request('GET', '/')[0], 502)

    def test_expired_or_invalid_policy_denies_live_without_restart(self):
        h = GateHarness(self)
        self.assertEqual(h.request('GET', '/')[0], 200)
        h.cfg['authorization_expires_at'] = '2000-01-01T00:00:00Z'; write_config(h.path, h.cfg)
        self.assertEqual(h.request('GET', '/')[0], 503)
        h.path.write_text('{bad'); self.assertEqual(h.request('GET', '/')[0], 503)
        self.assertEqual(len(h.upstream.requests), 1)

    def test_config_validation(self):
        good = {'schema': 1, 'origin': ORIGIN, 'owner_login': OWNER, 'authorization_expires_at': '2099-01-01T00:00:00Z',
                'devices': ['nMac'], 'device_api': True, 'upstream_port': 4317}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'g.json'
            for bad in [{'origin': 'https://x.ts.net:10002'}, {'origin': 'http://x.ts.net'}, {'origin': 'https://example.com'},
                        {'devices': []}, {'upstream_port': 80}, {'device_api': 'yes'}, {'extra': 1}]:
                with self.subTest(bad=bad):
                    write_config(p, {**good, **bad}); self.assertRaises(ValueError, gate.load, p)
            write_config(p, good); self.assertEqual(gate.load(p).upstream_port, 4317)
            p.chmod(0o644); self.assertRaises(ValueError, gate.load, p)


if __name__ == '__main__':
    unittest.main()
