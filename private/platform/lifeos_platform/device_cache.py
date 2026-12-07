"""Positive-only, short-lived memory cache around the Wine Device API client (PLATFORM-03, owner A3).

Only an explicit positive `verify()` is cached, for at most TTL seconds, keyed by every node fact the
provider result was compared against (StableID, node key, key expiry, addresses, login). A different
key, a negative result or any provider failure is never cached and evicts that device's entry.
Allowlist/expiry revocations in the runtime config still apply on the very next request, because
`authorize_resource` checks them before consulting this object. Only Tailscale-side revocation
(device deauthorized/removed in the admin console) can lag by up to TTL seconds.
"""
import threading
import time

TTL_SECONDS = 60


class PositiveDeviceCache:
    def __init__(self, inner, ttl=TTL_SECONDS, clock=time.monotonic):
        if not 0 < ttl <= 300:
            raise ValueError('cache ttl out of bounds')
        self.inner, self.ttl, self.clock = inner, ttl, clock
        self.lock = threading.Lock()
        self.entries = {}  # StableID -> (key, valid_until)

    @property
    def device_ids(self):
        return self.inner.device_ids

    @staticmethod
    def _key(node, user):
        return (node['StableID'], node['Key'], node['KeyExpiry'],
                tuple(sorted(node['Addresses'])), user['LoginName'].lower())

    def verify(self, node, user):
        try:
            key = self._key(node, user)
        except Exception:
            return False
        stable, now = key[0], self.clock()
        with self.lock:
            entry = self.entries.get(stable)
            if entry and entry[0] == key and now < entry[1]:
                return True
            self.entries.pop(stable, None)
        try:
            result = self.inner.verify(node, user) is True
        except Exception:
            result = False
        with self.lock:
            if result:
                self.entries[stable] = (key, self.clock() + self.ttl)
            else:
                self.entries.pop(stable, None)
        return result

    def status(self):
        """'ok' when a token with exactly the read-only scope can be obtained now; never raises."""
        try:
            self.inner.access_token()
            return 'ok'
        except Exception:
            return 'unavailable'
