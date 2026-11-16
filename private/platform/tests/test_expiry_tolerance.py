"""PLATFORM-03 B3: Device API `expires` vs LocalAPI `KeyExpiry` may differ by at most 1 s.

Real tailnet observation (2026-11-16): the Device API reports every device's expiry exactly +1 s
relative to LocalAPI. Everything else in DeviceAuthorization.verify must stay exact.
"""
import copy
import datetime as dt
from email.utils import format_datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform import identity  # noqa: E402
from lifeos_platform.identity import DeviceAuthorization, expiry_instants_agree  # noqa: E402
from support import OWNER, Harness, whois_for  # noqa: E402

BASE = dt.datetime(2099, 5, 8, 1, 9, 28, tzinfo=dt.timezone.utc)
Z = lambda d: d.strftime('%Y-%m-%dT%H:%M:%SZ')  # noqa: E731
PAST = '2000-01-01T00:00:00Z'


class HelperTests(unittest.TestCase):
    def test_zero_and_one_second_agree_either_direction(self):
        for delta in (0, 1, -1):
            with self.subTest(delta=delta):
                self.assertTrue(expiry_instants_agree(Z(BASE + dt.timedelta(seconds=delta)), Z(BASE)))

    def test_more_than_one_second_disagrees(self):
        for delta in (2, -2, 1.5, -1.001, 3600):
            with self.subTest(delta=delta):
                api = (BASE + dt.timedelta(seconds=delta)).isoformat().replace('+00:00', 'Z')
                self.assertFalse(expiry_instants_agree(api, Z(BASE)))

    def test_offsets_compared_as_utc_instants(self):
        self.assertTrue(expiry_instants_agree('2099-05-08T02:09:29+01:00', Z(BASE)))   # +1 s as an instant
        self.assertTrue(expiry_instants_agree('2099-05-08T01:09:28+00:00', Z(BASE)))
        self.assertFalse(expiry_instants_agree('2099-05-08T01:09:29+01:00', Z(BASE)))  # same wall clock, 1 h apart

    def test_invalid_values_never_agree(self):
        for api, local in [('not-a-date', Z(BASE)), ('', Z(BASE)), (None, Z(BASE)), (Z(BASE), None), (123, Z(BASE)),
                           ('2099-05-08T01:09:28', Z(BASE)), (Z(BASE), '2099-05-08T01:09:28'),  # naive
                           ('2099-13-40T99:99:99Z', Z(BASE)), ([Z(BASE)], Z(BASE))]:
            with self.subTest(api=api, local=local):
                self.assertFalse(expiry_instants_agree(api, local))


class VerifyTests(unittest.TestCase):
    """DeviceAuthorization.verify with a synthetic provider; only the expiry rule was changed."""

    def setUp(self):
        self.who = whois_for('nPad', '100.64.0.2', None)
        self.node, self.user = self.who['Node'], self.who['UserProfile']
        self.node['KeyExpiry'] = Z(BASE)
        self.device = {'nodeId': 'nPad', 'authorized': True, 'user': OWNER, 'addresses': ['100.64.0.2'],
                       'nodeKey': self.node['Key'], 'expires': Z(BASE + dt.timedelta(seconds=1)), 'tags': []}
        self.token = {'access_token': 'tskey-fixture-access-only', 'token_type': 'Bearer', 'expires_in': 3600,
                      'scope': 'devices:core:read'}
        self.calls = []
        self.api = DeviceAuthorization('client-id-fixture', 'client-secret-fixture', {'nPad'}, self.transport)

    def transport(self, method, path, headers, body=None):
        self.calls.append((method, path))
        date = format_datetime(dt.datetime.now(dt.timezone.utc), usegmt=True)
        payload = self.token if method == 'POST' else self.device
        return 200, {'Date': date, 'Age': '0'}, json.dumps(payload).encode()

    def verify(self):
        return self.api.verify(copy.deepcopy(self.node), copy.deepcopy(self.user))

    def test_observed_plus_one_second_passes(self):
        self.assertIs(self.verify(), True)

    def test_zero_and_minus_one_pass(self):
        for delta in (0, -1):
            self.device['expires'] = Z(BASE + dt.timedelta(seconds=delta))
            with self.subTest(delta=delta):
                self.assertIs(self.verify(), True)

    def test_two_seconds_rejected(self):
        for delta in (2, -2):
            self.device['expires'] = Z(BASE + dt.timedelta(seconds=delta))
            with self.subTest(delta=delta):
                self.assertIs(self.verify(), False)

    def test_expired_values_rejected_even_when_equal(self):
        self.node['KeyExpiry'] = PAST; self.device['expires'] = PAST
        self.assertIs(self.verify(), False)
        self.node['KeyExpiry'] = '2000-01-01T00:00:01Z'
        self.assertIs(self.verify(), False)

    def test_each_side_must_independently_be_future(self):
        # Within tolerance but straddling "now": one side already expired -> reject.
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        with patch.object(identity, 'future', side_effect=lambda v: v == Z(now + dt.timedelta(seconds=1))):
            self.node['KeyExpiry'] = Z(now); self.device['expires'] = Z(now + dt.timedelta(seconds=1))
            self.assertIs(self.verify(), False)

    def test_invalid_or_missing_expiry_rejected(self):
        for value in ['not-a-date', '', None, '2099-05-08T01:09:29', 12345]:
            self.device['expires'] = value
            with self.subTest(value=value):
                self.assertIs(self.verify(), False)
        del self.device['expires']
        self.assertIs(self.verify(), False)
        self.device['expires'] = Z(BASE)
        self.node['KeyExpiry'] = 'garbage'
        self.assertIs(self.verify(), False)

    def test_authorization_and_identity_failures_still_rejected_within_tolerance(self):
        for change in [{'authorized': False}, {'authorized': 'true'}, {'authorized': 1}, {'authorized': None},
                       {'nodeId': 'nOther'}, {'user': 'other@example.test'}, {'nodeKey': 'nodekey:rotated'},
                       {'addresses': ['100.64.0.9']}, {'addresses': ['100.64.0.2', '100.64.0.2']},
                       {'tags': ['tag:server']}, {'tags': None}]:
            original = copy.deepcopy(self.device)
            self.device.update(change)
            with self.subTest(change=change):
                self.assertIs(self.verify(), False)
            self.device = original
        del self.device['authorized']
        self.assertIs(self.verify(), False)

    def test_device_outside_allowlist_never_queried(self):
        self.node['StableID'] = 'nStranger'
        self.assertIs(self.verify(), False)
        self.assertEqual(self.calls, [])

    def test_wrong_token_scope_rejected(self):
        self.token['scope'] = 'devices:core:read devices:core'
        self.assertIs(self.verify(), False)
        self.assertEqual([c[0] for c in self.calls], ['POST'])

    def test_provider_errors_rejected(self):
        def failing(*a, **k):
            raise OSError('down')
        self.api.transport = failing
        self.assertIs(self.verify(), False)


class EndToEndTests(unittest.TestCase):
    """Real PlatformServer: remote device without MachineAuthorized, real verify(), synthetic provider."""

    def run_with_delta(self, delta):
        api_tests = VerifyTests('test_observed_plus_one_second_passes'); api_tests.setUp()
        api_tests.node['KeyExpiry'] = Z(BASE)
        api_tests.device['expires'] = Z(BASE + dt.timedelta(seconds=delta))
        h = Harness(self, lambda c: c['resources']['cooking'].update(device_api=True), device_api=api_tests.api)
        h.machine = None  # LocalAPI omitted MachineAuthorized, as for every real remote peer

        orig = h.proof.whois.side_effect

        def whois(address):
            w = orig(address); w['Node']['KeyExpiry'] = Z(BASE); w['Node']['Addresses'] = ['100.64.0.2/32']; return w
        h.proof.whois.side_effect = whois
        api_tests.device['addresses'] = ['100.64.0.2']
        return h.request('GET', '/lifeos-cooking/', {**__import__('support').headers(), 'X-Forwarded-For': '100.64.0.2'})[0]

    def test_one_second_skew_admits_remote_device(self):
        self.assertEqual(self.run_with_delta(1), 200)

    def test_two_second_skew_denies_remote_device(self):
        self.assertEqual(self.run_with_delta(2), 403)


if __name__ == '__main__':
    unittest.main()
