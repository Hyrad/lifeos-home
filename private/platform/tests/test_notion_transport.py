"""Wine on the gateway: the egress-lock-compatible Notion transport keeps the reader's exact contract."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifeos_platform.adapters import notion_transport as nt  # noqa: E402
from lifeos_platform.adapters.wine_supplies import NOTION_VERSION  # noqa: E402
from lifeos_platform.identity import Failure  # noqa: E402


class Clock:
    def __init__(self): self.t = 100.0; self.slept = []
    def __call__(self): return self.t
    def sleep(self, s): self.slept.append(round(s, 2)); self.t += s


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.reply = [], (200, {}, json.dumps({'object': 'page'}).encode())
        self.clock = Clock()

    def https(self, method, path, headers, body=None):
        self.calls.append((method, path, headers))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def get(self):
        return nt.make('ntn_fixture_not_a_token_000000', https=self.https, clock=self.clock, sleep=self.clock.sleep)

    def test_request_shape_and_success(self):
        self.assertEqual(self.get()('pages/abc'), {'object': 'page'})
        method, path, h = self.calls[0]
        self.assertEqual((method, path), ('GET', '/v1/pages/abc'))
        self.assertEqual(h['Notion-Version'], NOTION_VERSION)
        self.assertTrue(h['Authorization'].startswith('Bearer '))

    def test_status_mapping_matches_reader(self):
        for status, code, err in [(401, 503, 'source_access_unavailable'), (403, 503, 'source_access_unavailable'),
                                  (404, 503, 'source_access_unavailable'), (429, 503, 'upstream_busy'),
                                  (500, 502, 'upstream_unavailable'), (302, 502, 'upstream_unavailable')]:
            self.reply = (status, {}, b'{}')
            with self.subTest(status=status), self.assertRaises(Failure) as e:
                self.get()('pages/abc')
            self.assertEqual((e.exception.status, e.exception.code), (code, err))

    def test_limits_timeouts_and_bad_bodies(self):
        for reply, code, err in [(ValueError('Response limit'), 502, 'source_limit'), (TimeoutError(), 504, 'upstream_timeout'),
                                 (OSError('net'), 502, 'upstream_unavailable'), ((200, {}, b'x' * (nt.MAX_BYTES + 1)), 502, 'source_limit'),
                                 ((200, {}, b'not json'), 502, 'upstream_unavailable'), ((200, {}, b'[1]'), 502, 'source_invalid')]:
            self.reply = reply
            with self.subTest(reply=str(reply)[:30]), self.assertRaises(Failure) as e:
                self.get()('pages/abc')
            self.assertEqual((e.exception.status, e.exception.code), (code, err))

    def test_rate_interval_between_requests(self):
        g = self.get(); g('pages/a'); g('blocks/b/children?page_size=100')
        self.assertEqual(self.clock.slept, [0.36])

    def test_paths_cannot_escape_v1(self):
        for bad in ['/pages/a', '../x', 'https://evil.example/x', 'a/../../b']:
            with self.subTest(bad=bad), self.assertRaises(Failure):
                self.get()(bad)
        self.assertEqual(self.calls, [])

    def test_token_never_in_errors(self):
        self.reply = (500, {}, b'{}')
        with self.assertRaises(Failure) as e:
            self.get()('pages/a')
        self.assertNotIn('ntn_', repr(e.exception))


if __name__ == '__main__':
    unittest.main()
