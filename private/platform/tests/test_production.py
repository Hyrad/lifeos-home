"""PLATFORM-04 production pieces: start-time release pin, health probe invariants, production unit variant."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform import health_probe, release_check  # noqa: E402
from support import base_config, write_config  # noqa: E402
import test_activate_rollback as tar  # noqa: E402

DEPLOY = Path(__file__).resolve().parents[1] / 'deploy'


def make_release(root):
    rel = Path(root) / 'releases' / 'R-test'
    (rel / 'server').mkdir(parents=True)
    (rel / 'server' / 'run.py').write_text('print(1)\n')
    (rel / 'apps').mkdir()
    (rel / 'apps' / 'index.html').write_text('<h1>x</h1>')
    files = {str(p.relative_to(rel)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(rel.rglob('*')) if p.is_file()}
    (rel / 'manifest.json').write_text(json.dumps({'format': 1, 'files': files}))
    for p in sorted(rel.rglob('*'), reverse=True):
        os.chmod(p, 0o500 if p.is_dir() else 0o400)
    os.chmod(rel, 0o500)
    return rel, hashlib.sha256((rel / 'manifest.json').read_bytes()).hexdigest()


def unfreeze(rel):
    for p in [rel, *rel.rglob('*')]:
        os.chmod(p, 0o700 if p.is_dir() else 0o600)


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rel, self.sha = make_release(self.tmp.name)
        self.addCleanup(lambda: (unfreeze(self.rel), self.tmp.cleanup()))
        self.pin = Path(self.tmp.name) / 'release.sha256'
        self.pin.write_text(self.sha + '\n'); self.pin.chmod(0o600)

    def test_valid_release_passes(self):
        out = release_check.verify(self.rel, self.pin)
        self.assertEqual(out, {'release': 'R-test', 'verified_files': 2, 'manifest_sha256': self.sha})

    def expect_fail(self, text):
        with self.assertRaisesRegex(release_check.ReleaseCheckError, text):
            release_check.verify(self.rel, self.pin)

    def test_pin_missing_unsafe_malformed_or_mismatched(self):
        self.pin.chmod(0o644); self.expect_fail('unsafe')
        self.pin.chmod(0o600); self.pin.write_text('abc'); self.expect_fail('malformed')
        self.pin.write_text('0' * 64); self.expect_fail('does not match')
        self.pin.unlink(); self.expect_fail('missing')

    def test_tampered_extra_writable_or_symlinked_content_refused(self):
        unfreeze(self.rel)
        (self.rel / 'apps' / 'index.html').write_text('<h1>changed</h1>')
        for p in sorted(self.rel.rglob('*'), reverse=True):
            os.chmod(p, 0o500 if p.is_dir() else 0o400)
        os.chmod(self.rel, 0o500)
        self.expect_fail('differ')
        unfreeze(self.rel)
        (self.rel / 'apps' / 'index.html').write_text('<h1>x</h1>')
        self.expect_fail('writable')
        for p in sorted(self.rel.rglob('*'), reverse=True):
            os.chmod(p, 0o500 if p.is_dir() else 0o400)
        os.chmod(self.rel, 0o700); (self.rel / 'extra.js').write_text('x'); os.chmod(self.rel / 'extra.js', 0o400); os.chmod(self.rel, 0o500)
        self.expect_fail('differ')
        os.chmod(self.rel, 0o700); (self.rel / 'extra.js').unlink(); (self.rel / 'link').symlink_to('apps'); os.chmod(self.rel, 0o500)
        self.expect_fail('symlink')


class FakeResp(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode()); self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class HealthProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / 'platform.json'
        write_config(self.cfg, base_config(self.tmp.name))
        self.good = {'release': 'R1', 'apps': {'home': 'ready', 'cooking': 'ready'},
                     'domains': {'device-api': 'ok', 'egress': 'tcp-443-only', 'wine-supplies': 'not-configured',
                                 'cooking-sessions': 'read-only'}}
        self.seen = []

    def run_probe(self, body=None, status=200, exc=None):
        def opener(req):
            self.seen.append((req.full_url, dict(req.header_items())))
            if exc:
                raise exc
            return FakeResp(status, body)
        return health_probe.probe(self.cfg, opener=opener)

    def test_healthy_and_request_shape(self):
        out = self.run_probe(self.good)
        self.assertTrue(out['healthy'])
        url, hdrs = self.seen[0]
        self.assertTrue(url.endswith('/api/v1/platform/health'))
        self.assertEqual(hdrs.get('X-lifeos-client'), 'home')
        self.assertEqual(hdrs.get('Sec-fetch-site'), 'same-origin')

    def test_each_invariant_breaks_health(self):
        for key, bad in [('device-api', 'unavailable'), ('egress', 'none'), ('wine-supplies', 'configured'),
                         ('cooking-sessions', 'read-write')]:
            body = json.loads(json.dumps(self.good)); body['domains'][key] = bad
            with self.subTest(key=key):
                out = self.run_probe(body)
                self.assertFalse(out['healthy']); self.assertIn(key, out['failed'])
        body = json.loads(json.dumps(self.good)); body['apps']['cooking'] = 'missing'
        self.assertIn('apps', self.run_probe(body)['failed'])

    def test_transport_failures_unhealthy_without_detail_leak(self):
        out = self.run_probe(exc=urllib.error.HTTPError('u', 403, 'forbidden', {}, None))
        self.assertEqual(out, {'healthy': False, 'reason': 'http 403'})
        out = self.run_probe(exc=ConnectionRefusedError('secret detail'))
        self.assertEqual(out, {'healthy': False, 'reason': 'ConnectionRefusedError'})


class ProductionVariantTests(tar.RehearsalAlwaysRollsBack):
    def rehearse_prod(self, pin=None, **kw):
        original = tar.load

        def load_with_pin():
            mod = original()
            mod.RELEASE_PIN = self.root / 'release.sha256'
            return mod
        tar.load = load_with_pin
        try:
            if pin is not None:
                rel = self.root / 'share/lifeos-platform/releases/R1'
                rel.mkdir(parents=True, exist_ok=True)
                (rel / 'manifest.json').write_text('{"files": {}}')
                value = hashlib.sha256(b'{"files": {}}').hexdigest() if pin == 'match' else '0' * 64
                (self.root / 'release.sha256').write_text(value + '\n'); (self.root / 'release.sha256').chmod(0o600)
            return self.rehearse(variant='production', summary=tar.API_ON, creds=tar.GOOD_CREDS, **kw)
        finally:
            tar.load = original

    def assert_refused(self, rc, text):
        self.assertIsInstance(rc, SystemExit)
        self.assertIn(text, str(rc))
        self.assertFalse(any(c[:3] == ('systemctl', '--user', 'start') for c in self.host.calls))

    def test_production_refused_without_or_with_wrong_pin(self):
        mod, host, rc = self.rehearse_prod()
        self.assert_refused(rc, 'release pin missing')
        self.tearDown(); self.setUp()
        mod, host, rc = self.rehearse_prod(pin='wrong')
        self.assert_refused(rc, 'does not match')

    def test_production_with_pin_runs_device_api_acceptance_and_rolls_back(self):
        mod, host, rc = self.rehearse_prod(pin='match')
        self.assertEqual(rc, 0)
        self.assert_baseline(mod, host)
        accept = [c for c in host.calls if str(c[1]).endswith('accept.py')]
        self.assertIn('--expect-device-api', accept[0])

    def test_production_unit_differs_from_device_api_unit_only_by_reviewed_lines(self):
        a = (DEPLOY / 'lifeos-platform-device-api.service').read_text().split('[Unit]', 1)[1].splitlines()
        b = (DEPLOY / 'lifeos-platform-production.service').read_text().split('[Unit]', 1)[1].splitlines()
        self.assertEqual(sorted(l for l in a if l not in b), sorted([
            'Description=LifeOS private platform with Device API (Unix socket; tailnet via Tailscale Serve, dedicated port)',
            'StartLimitIntervalSec=120', 'RestartSec=3']))
        self.assertEqual(sorted(l for l in b if l not in a), sorted([
            'Description=LifeOS private platform (production; Device API; Unix socket via Tailscale Serve :10002)',
            'StartLimitIntervalSec=600', 'RestartSec=5', 'TimeoutStartSec=60',
            'ExecStartPre=/usr/bin/python3 -I %h/.local/share/lifeos-platform/current/server/run.py verify-release '
            '--release %h/.local/share/lifeos-platform/current --pin %h/.config/lifeos-platform/release.sha256']))


if __name__ == '__main__':
    unittest.main()
