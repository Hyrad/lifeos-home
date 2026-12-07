"""Egress-lock-compatible transport for the verbatim Wine Notion reader (first functional pass, Wine on the gateway).

The reader's built-in connection resolves api.notion.com through the system resolver (UDP), which the production egress
lock forbids. NotionReader already accepts `transport(path) -> dict`; this module provides one with the SAME contract as
the reader's own `_get`: fixed host, GET only, `/v1/<path>`, Notion-Version pinned, >=0.36 s between requests,
512 KiB response cap, and identical failure mapping (401/403/404 -> 503 source_access_unavailable, 429 -> 503
upstream_busy, other non-200 -> 502 upstream_unavailable, oversize -> 502 source_limit, timeout -> 504). DNS goes
through systemd-resolved varlink and TLS is verified, via netlock.https_transport. Never logs or returns the token.
"""
import json
import threading
import time

from ..identity import Failure
from .. import netlock
from .wine_supplies import NOTION_VERSION

MAX_BYTES = 524288
MIN_INTERVAL = 0.36


def make(token, https=None, clock=time.monotonic, sleep=time.sleep):
    if not isinstance(token, str) or not token:
        raise ValueError('token required')
    https = https or netlock.https_transport('api.notion.com', max_bytes=MAX_BYTES)
    state = {'last': 0.0}
    gate = threading.Lock()

    def get(path):
        if not isinstance(path, str) or path.startswith('/') or '..' in path or '://' in path:
            raise Failure(502, 'upstream_unavailable')
        with gate:
            wait = MIN_INTERVAL - (clock() - state['last'])
            if wait > 0:
                sleep(wait)
            state['last'] = clock()
        try:
            status, _headers, raw = https('GET', '/v1/' + path, {
                'Authorization': 'Bearer ' + token, 'Notion-Version': NOTION_VERSION, 'Accept': 'application/json'})
        except TimeoutError:
            raise Failure(504, 'upstream_timeout') from None
        except ValueError as e:
            if 'limit' in str(e).lower():
                raise Failure(502, 'source_limit') from None
            raise Failure(502, 'upstream_unavailable') from None
        except Exception:
            raise Failure(502, 'upstream_unavailable') from None
        if status in (401, 403, 404):
            raise Failure(503, 'source_access_unavailable')
        if status == 429:
            raise Failure(503, 'upstream_busy')
        if status != 200:
            raise Failure(502, 'upstream_unavailable')
        if len(raw) > MAX_BYTES:
            raise Failure(502, 'source_limit')
        try:
            result = json.loads(raw)
        except ValueError:
            raise Failure(502, 'upstream_unavailable') from None
        if not isinstance(result, dict):
            raise Failure(502, 'source_invalid')
        return result
    return get
