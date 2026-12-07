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
from lifeos_platform import health_probe  # noqa: E402
import importlib.util  # noqa: E402
from support import base_config, write_config  # noqa: E402
import test_activate_rollback as tar  # noqa: E402

DEPLOY = Path(__file__).resolve().parents[1] / 'deploy'
_spec = importlib.util.spec_from_file_location('verify_release', DEPLOY / 'verify_release.py')
vr = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(vr)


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


class VerifierTrustAnchorTests(unittest.TestCase):
    """deploy/verify_release.py — standalone, outside the release, anchor-owner enforced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rel, self.sha = make_release(self.tmp.name)
        self.addCleanup(lambda: (unfreeze(self.rel), self.tmp.cleanup()))
        self.anchor = Path(self.tmp.name) / 'anchor'; self.anchor.mkdir(mode=0o755)
        self.pin = self.anchor / 'release.sha256'
        self.pin.write_text(self.sha + '\n'); self.pin.chmod(0o444)
        self.me = os.getuid()

    def refused(self, text, owner=None):
        with self.assertRaisesRegex(vr.Refused, text):
            vr.verify(self.rel, self.pin, self.me if owner is None else owner)

    def test_valid_release_passes(self):
        out = vr.verify(self.rel, self.pin, self.me)
        self.assertEqual(out, {'release_ok': True, 'release': 'R-test', 'verified_files': 2, 'manifest_sha256': self.sha})

    def test_root_anchor_rejects_user_owned_pin_and_verifier(self):
        self.refused('not owned by the anchor owner', owner=0)
        me = Path(vr.__file__)
        with self.assertRaisesRegex(vr.Refused, 'verifier not owned'):
            vr.verify(self.rel, self.pin, 0, self_path=me)

    def test_writable_or_symlinked_anchor_refused(self):
        self.pin.chmod(0o666); self.refused('pin writable')
        self.pin.chmod(0o444); self.anchor.chmod(0o777); self.refused('directory writable')
        self.anchor.chmod(0o755); self.pin.unlink(); (self.anchor / 'real').write_text(self.sha); self.pin.symlink_to('real')
        self.refused('symlink')

    def test_pin_missing_malformed_or_mismatched(self):
        self.pin.chmod(0o644); self.pin.write_text('abc'); self.refused('malformed')
        self.pin.write_text('0' * 64); self.refused('does not match')
        self.pin.unlink(); self.refused('missing')

    def test_tampered_extra_writable_or_symlinked_release_refused(self):
        def refreeze():
            for q in sorted(self.rel.rglob('*'), reverse=True):
                os.chmod(q, 0o500 if q.is_dir() else 0o400)
            os.chmod(self.rel, 0o500)
        unfreeze(self.rel); (self.rel / 'apps' / 'index.html').write_text('<h1>changed</h1>'); refreeze()
        self.refused('differs')
        unfreeze(self.rel); (self.rel / 'apps' / 'index.html').write_text('<h1>x</h1>')
        self.refused('writable')
        refreeze(); os.chmod(self.rel, 0o700); (self.rel / 'extra.js').write_text('x'); os.chmod(self.rel / 'extra.js', 0o400); os.chmod(self.rel, 0o500)
        self.refused('differs')
        os.chmod(self.rel, 0o700); (self.rel / 'extra.js').unlink(); (self.rel / 'link').symlink_to('apps'); os.chmod(self.rel, 0o500)
        self.refused('symlink')

    def test_root_mapping_detection(self):
        self.assertTrue(vr.root_is_mapped())  # test runner is outside any user namespace
        from unittest.mock import patch
        with patch.object(vr.Path, 'read_text', return_value='      1000       1000          1\n'):
            self.assertFalse(vr.root_is_mapped())

    def test_cli_refuses_running_as_root_mode_with_user_files_and_never_imports_release(self):
        import subprocess
        r = subprocess.run([sys.executable, '-I', str(DEPLOY / 'verify_release.py'), '--anchor-owner', 'root',
                            '--release', str(self.rel), '--pin', str(self.pin)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(json.loads(r.stdout)['release_ok'])
        src = (DEPLOY / 'verify_release.py').read_text()
        self.assertNotIn('lifeos_platform', src.split('"""', 2)[2])  # no import of release code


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
                     'domains': {'device-api': 'ok', 'egress': 'tcp-443-only', 'wine-supplies': 'configured',
                                 'cooking-sessions': 'read-only'}}  # base_config enables Wine with a source pin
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
        for key, bad in [('device-api', 'unavailable'), ('egress', 'none'), ('wine-supplies', 'not-configured'),
                         ('cooking-sessions', 'read-write')]:
            body = json.loads(json.dumps(self.good)); body['domains'][key] = bad
            with self.subTest(key=key):
                out = self.run_probe(body)
                self.assertFalse(out['healthy']); self.assertIn(key, out['failed'])
        body = json.loads(json.dumps(self.good)); body['apps']['cooking'] = 'missing'
        self.assertIn('apps', self.run_probe(body)['failed'])

    def test_wine_expectation_follows_policy(self):
        cfg = json.loads(self.cfg.read_text()); cfg['resources']['wine']['enabled'] = False; cfg.pop('wine_source')
        write_config(self.cfg, cfg)
        body = json.loads(json.dumps(self.good)); body['domains']['wine-supplies'] = 'not-configured'
        self.assertTrue(self.run_probe(body)['healthy'])
        body['domains']['wine-supplies'] = 'configured'  # reader present although policy disables Wine
        self.assertIn('wine-supplies', self.run_probe(body)['failed'])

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
            mod.ANCHOR_DIR = self.root / 'anchor'
            mod.RELEASE_PIN = mod.ANCHOR_DIR / 'release.sha256'
            mod.VERIFIER = mod.ANCHOR_DIR / 'verify-release.py'
            mod.ANCHOR_UID = os.getuid()
            return mod
        tar.load = load_with_pin
        try:
            if pin is not None:
                rel = self.root / 'share/lifeos-platform/releases/R1'
                rel.mkdir(parents=True, exist_ok=True)
                (rel / 'manifest.json').write_text('{"files": {}}')
                value = hashlib.sha256(b'{"files": {}}').hexdigest() if pin == 'match' else '0' * 64
                anchor = self.root / 'anchor'; anchor.mkdir(mode=0o755, exist_ok=True)
                (anchor / 'release.sha256').write_text(value + '\n'); (anchor / 'release.sha256').chmod(0o444)
                (anchor / 'verify-release.py').write_text('#'); (anchor / 'verify-release.py').chmod(0o444)
                if pin == 'writable':
                    (anchor / 'release.sha256').chmod(0o666)
            kw.setdefault('summary', tar.API_ON)
            return self.rehearse(variant='production', creds=tar.GOOD_CREDS, **kw)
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
        self.tearDown(); self.setUp()
        mod, host, rc = self.rehearse_prod(pin='writable')
        self.assert_refused(rc, 'not root-owned read-only')

    def test_production_with_pin_runs_device_api_acceptance_and_rolls_back(self):
        mod, host, rc = self.rehearse_prod(pin='match')
        self.assertEqual(rc, 0)
        self.assert_baseline(mod, host)
        accept = [c for c in host.calls if str(c[1]).endswith('accept.py')]
        self.assertIn('--expect-device-api', accept[0])

    def test_acceptance_expects_wine_only_when_policy_enables_it(self):
        wine_on = {'resources': {'home': {'enabled': True, 'device_api': True, 'devices': 3},
                                 'wine': {'enabled': True, 'device_api': True, 'devices': 3}}, 'wine_source': True}
        mod, host, rc = self.rehearse_prod(pin='match', summary=wine_on)
        self.assertEqual(rc, 0)
        self.assertIn('--expect-wine', [c for c in host.calls if str(c[1]).endswith('accept.py')][0])
        self.tearDown(); self.setUp()
        mod, host, rc = self.rehearse_prod(pin='match')
        self.assertNotIn('--expect-wine', [c for c in host.calls if str(c[1]).endswith('accept.py')][0])

    def test_production_unit_differs_from_device_api_unit_only_by_reviewed_lines(self):
        a = (DEPLOY / 'lifeos-platform-device-api.service').read_text().split('[Unit]', 1)[1].splitlines()
        b = (DEPLOY / 'lifeos-platform-production.service').read_text().split('[Unit]', 1)[1].splitlines()
        self.assertEqual(sorted(l for l in a if l not in b), sorted([
            'Description=LifeOS private platform with Device API (Unix socket; tailnet via Tailscale Serve, dedicated port)',
            'StartLimitIntervalSec=120', 'RestartSec=3']))
        self.assertEqual(sorted(l for l in b if l not in a), sorted([
            'Description=LifeOS private platform (production; Device API; Unix socket via Tailscale Serve :10002)',
            'StartLimitIntervalSec=600', 'RestartSec=5', 'TimeoutStartSec=60',
            'LoadCredential=notion-token:%h/.config/lifeos-wine-private/notion-token',
            'ExecStartPre=+/usr/bin/python3 -I /etc/lifeos-platform/verify-release.py --anchor-owner root '
            '--release %h/.local/share/lifeos-platform/current --pin /etc/lifeos-platform/release.sha256']))

    def test_restart_policy_is_bounded(self):
        u = (DEPLOY / 'lifeos-platform-production.service').read_text().splitlines()
        for line in ('Restart=on-failure', 'RestartSec=5', 'StartLimitIntervalSec=600', 'StartLimitBurst=5', 'TimeoutStartSec=60'):
            self.assertIn(line, u)
        self.assertFalse([l for l in u if l.startswith(('StartLimitAction=', 'Restart=always', 'FailureAction=', 'OnFailure='))])


class HealthUnitIsReadOnlyObserverTests(unittest.TestCase):
    def test_health_units_cannot_modify_or_restart(self):
        svc = (DEPLOY / 'lifeos-platform-health.service').read_text().splitlines()
        tmr = (DEPLOY / 'lifeos-platform-health.timer').read_text().splitlines()
        keys = {l.split('=', 1)[0] for l in svc + tmr if '=' in l and not l.startswith('#')}
        for forbidden in ('OnFailure', 'OnSuccess', 'ExecStartPost', 'ExecStopPost', 'ExecStartPre', 'Restart',
                          'ReadWritePaths', 'Unit', 'AmbientCapabilities', 'User', 'Group'):
            self.assertNotIn(forbidden, keys)
        for required in ('Type=oneshot', 'NoNewPrivileges=yes', 'CapabilityBoundingSet=', 'ProtectSystem=strict',
                         'ProtectHome=read-only', 'RestrictAddressFamilies=AF_INET AF_INET6'):
            self.assertIn(required, svc)
        self.assertTrue(any(l.startswith('InaccessiblePaths=') and '%t/bus' in l for l in svc))
        self.assertEqual([l for l in svc if l.startswith('ExecStart=')],
                         ['ExecStart=/usr/bin/python3 -I %h/.local/share/lifeos-platform/current/server/run.py health-probe '
                          '--config %h/.config/lifeos-platform/platform.json'])

    def test_probe_module_has_no_write_or_process_capability(self):
        import ast
        tree = ast.parse((Path(__file__).resolve().parents[1] / 'lifeos_platform' / 'health_probe.py').read_text())
        imported = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
                   {(n.module or a.name).split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertLessEqual(imported, {'json', 'ssl', 'urllib', 'config'})  # no os/subprocess/shutil/socket-level code
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for forbidden in ('open', 'exec', 'eval', '__import__', 'os', 'subprocess', 'shutil'):
            self.assertNotIn(forbidden, names)  # builtin file open / dynamic code / process modules
        for forbidden in ('write', 'write_text', 'unlink', 'replace', 'chmod', 'system', 'Popen', 'run', 'kill', 'remove', 'rename'):
            self.assertNotIn(forbidden, attrs)
        self.assertLessEqual({a for a in attrs if a == 'open'}, {'open'})  # only urllib OpenerDirector.open (HTTPS GET)
        reqs = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'Request']
        self.assertEqual(len(reqs), 1)
        self.assertEqual([k.value.value for k in reqs[0].keywords if k.arg == 'method'], ['GET'])


if __name__ == '__main__':
    unittest.main()
