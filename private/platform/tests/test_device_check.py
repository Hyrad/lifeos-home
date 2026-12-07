"""device-check (B3 proof): lock first, exact-scope token, per-device verdicts, no secret output."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform import device_check as dc  # noqa: E402
from support import OWNER, base_config, whois_for, write_config  # noqa: E402

LOCK = {'landlock_abi': 8, 'tcp_connect_ports': [443], 'self_test': {}}


class DeviceCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        cfg = base_config(folder)
        cfg['resources']['home'].update(device_api=True)  # nMac, nPad
        self.config = folder / 'platform.json'; write_config(self.config, cfg)
        creds = folder / 'creds'; creds.mkdir(mode=0o700)
        for n in ('tailscale-oauth-id', 'tailscale-oauth-secret'):
            (creds / n).write_text('fixture-secret-value\n'); (creds / n).chmod(0o600)
        p = patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(creds)}); p.start(); self.addCleanup(p.stop)
        self.status = {'Self': {'ID': 'nSelf', 'HostName': 'server', 'TailscaleIPs': ['100.64.0.9']},
                       'Peer': {'a': {'ID': 'nMac', 'HostName': 'mac', 'Online': True, 'TailscaleIPs': ['100.64.0.1']},
                                'b': {'ID': 'nPad', 'HostName': 'pad', 'Online': False, 'TailscaleIPs': ['100.64.0.2']}}}
        self.order = []

    def run_check(self, verify=lambda node, user: True, token_ok=True, lock=None):
        api = MagicMock()
        api.access_token.side_effect = None if token_ok else RuntimeError('scope')
        api.verify.side_effect = verify
        ids = {'100.64.0.1': 'nMac', '100.64.0.2': 'nPad'}
        proof = MagicMock()
        proof.__enter__.return_value.whois.side_effect = lambda ip: whois_for(ids[ip], ip, None)
        with patch.object(dc.netlock, 'apply', side_effect=lock or (lambda: self.order.append('lock') or LOCK)), \
                patch.object(dc.netlock, 'https_transport', return_value=lambda *a: None), \
                patch.object(dc, 'DeviceAuthorization', side_effect=lambda *a, **k: self.order.append(('api', sorted(a[2]))) or api), \
                patch.object(dc, '_localapi_status', return_value=self.status), \
                patch.object(dc, 'pinned_localapi_socket'), patch.object(dc, 'VerifiedProxy', return_value=proof):
            return dc.run(str(self.config))

    def test_all_pass_and_lock_precedes_credentials(self):
        out, rc = self.run_check()
        self.assertEqual(rc, 0)
        self.assertEqual(out['result'], 'PASS')
        self.assertEqual(self.order, ['lock', ('api', ['nMac', 'nPad'])])
        self.assertEqual([(d['stable_id'], d['device_api']) for d in out['devices']], [('nMac', 'PASS'), ('nPad', 'PASS')])
        self.assertEqual(out['devices'][0]['localapi_machine_authorized'], 'omitted')
        self.assertNotIn('fixture-secret-value', json.dumps(out))

    def test_any_negative_fails_overall(self):
        out, rc = self.run_check(verify=lambda node, user: node['StableID'] == 'nMac')
        self.assertEqual((out['result'], rc), ('FAIL', 1))
        self.assertEqual({d['stable_id']: d['device_api'] for d in out['devices']}, {'nMac': 'PASS', 'nPad': 'FAIL'})

    def test_truthy_non_true_is_fail(self):
        out, rc = self.run_check(verify=lambda node, user: 'yes')
        self.assertEqual(rc, 1)

    def test_token_or_scope_failure_stops_before_device_reads(self):
        out, rc = self.run_check(token_ok=False)
        self.assertEqual((out['result'], rc), ('FAIL', 1))
        self.assertIn('scope', out['reason'])
        self.assertNotIn('devices', out)

    def test_device_missing_from_netmap_fails(self):
        del self.status['Peer']['b']
        out, rc = self.run_check()
        self.assertEqual(rc, 1)
        self.assertEqual(out['devices'][1]['reason'], 'ValueError')

    def test_lock_failure_propagates_before_anything_else(self):
        def boom():
            raise dc.netlock.NetlockError('no landlock')
        with self.assertRaises(dc.netlock.NetlockError):
            self.run_check(lock=boom)
        self.assertEqual(self.order, [])

    def test_wrong_owner_fails(self):
        cfg = json.loads(self.config.read_text()); cfg['owner_login'] = 'someone@example.test'; write_config(self.config, cfg)
        out, rc = self.run_check()
        self.assertEqual(rc, 1)
        self.assertNotEqual(OWNER, 'someone@example.test')


if __name__ == '__main__':
    unittest.main()
