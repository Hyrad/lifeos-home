"""PositiveDeviceCache: only explicit positives are cached, briefly, for the exact node facts."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform.device_cache import PositiveDeviceCache  # noqa: E402
from support import Harness, headers  # noqa: E402

FUTURE = '2099-01-01T00:00:00Z'


def node(stable='nPad', key='nodekey:a', addr='100.64.0.1/32', expiry=FUTURE):
    return {'StableID': stable, 'Key': key, 'KeyExpiry': expiry, 'Addresses': [addr]}


USER = {'LoginName': 'Owner@Example.test'}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class PositiveCacheTests(unittest.TestCase):
    def setUp(self):
        self.inner = Mock(); self.inner.verify.return_value = True; self.inner.device_ids = frozenset({'nPad'})
        self.clock = Clock()
        self.cache = PositiveDeviceCache(self.inner, ttl=60, clock=self.clock)

    def test_positive_cached_until_ttl(self):
        self.assertTrue(self.cache.verify(node(), USER))
        self.clock.t += 59
        self.assertTrue(self.cache.verify(node(), USER))
        self.assertEqual(self.inner.verify.call_count, 1)
        self.clock.t += 2
        self.assertTrue(self.cache.verify(node(), USER))
        self.assertEqual(self.inner.verify.call_count, 2)

    def test_negative_and_errors_never_cached_and_evict(self):
        self.assertTrue(self.cache.verify(node(), USER))
        self.clock.t += 61
        self.inner.verify.return_value = False
        self.assertFalse(self.cache.verify(node(), USER))
        self.inner.verify.return_value = True
        self.inner.verify.side_effect = RuntimeError('provider down')
        self.assertFalse(self.cache.verify(node(), USER))
        self.assertFalse(self.cache.verify(node(), USER))
        self.assertEqual(self.inner.verify.call_count, 4)  # 1 positive + 1 negative + 2 failures, none served from cache

    def test_non_true_truthy_result_is_negative(self):
        self.inner.verify.return_value = 'yes'
        self.assertFalse(self.cache.verify(node(), USER))
        self.assertEqual(self.cache.entries, {})

    def test_changed_node_facts_bypass_cache(self):
        self.assertTrue(self.cache.verify(node(), USER))
        for changed in (node(key='nodekey:b'), node(addr='100.64.0.9/32'), node(expiry='2098-01-01T00:00:00Z')):
            self.inner.verify.reset_mock(); self.inner.verify.return_value = False
            self.assertFalse(self.cache.verify(changed, USER))
            self.assertEqual(self.inner.verify.call_count, 1)
        # the failed re-check evicted the earlier positive for that device
        self.inner.verify.reset_mock(); self.inner.verify.return_value = False
        self.assertFalse(self.cache.verify(node(), USER))
        self.assertEqual(self.inner.verify.call_count, 1)

    def test_other_user_bypasses_cache(self):
        self.assertTrue(self.cache.verify(node(), USER))
        self.inner.verify.return_value = False
        self.assertFalse(self.cache.verify(node(), {'LoginName': 'other@example.test'}))

    def test_malformed_node_denied_without_provider_call(self):
        self.assertFalse(self.cache.verify({'StableID': 'nPad'}, USER))
        self.inner.verify.assert_not_called()

    def test_ttl_bounds(self):
        for bad in (0, -1, 301):
            with self.assertRaises(ValueError):
                PositiveDeviceCache(self.inner, ttl=bad)

    def test_status_never_raises(self):
        self.assertEqual(self.cache.status(), 'ok')
        self.inner.access_token.side_effect = RuntimeError('x')
        self.assertEqual(self.cache.status(), 'unavailable')


class ServerIntegrationTests(unittest.TestCase):
    def test_cached_positive_used_by_resource_policy_but_allowlist_revocation_is_immediate(self):
        inner = Mock(); inner.verify.return_value = True; inner.device_ids = frozenset({'nPad'})
        cache = PositiveDeviceCache(inner, ttl=60)
        h = Harness(self, lambda c: c['resources']['cooking'].update(device_api=True), device_api=cache)
        h.machine = None
        self.assertEqual(h.request('GET', '/lifeos-cooking/')[0], 200)
        self.assertEqual(h.request('GET', '/lifeos-cooking/')[0], 200)
        self.assertEqual(inner.verify.call_count, 1)
        h.cfg['resources']['cooking']['devices'] = ['nMac']
        from support import write_config
        write_config(h.config_path, h.cfg)
        self.assertEqual(h.request('GET', '/lifeos-cooking/')[0], 403)

    def test_health_reports_device_api_state_without_secrets(self):
        inner = Mock(); inner.device_ids = frozenset({'nPad'})
        h = Harness(self, device_api=PositiveDeviceCache(inner))
        status, _, body = h.request('GET', '/api/v1/platform/health', headers('home'))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['domains']['device-api'], 'ok')
        inner.access_token.side_effect = RuntimeError('down')
        self.assertEqual(json.loads(h.request('GET', '/api/v1/platform/health', headers('home'))[2])['domains']['device-api'], 'unavailable')
        h2 = Harness(self)
        self.assertEqual(json.loads(h2.request('GET', '/api/v1/platform/health', headers('home'))[2])['domains']['device-api'], 'not-configured')


if __name__ == '__main__':
    unittest.main()
