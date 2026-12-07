"""Periodic production health probe (PLATFORM-04). Runs on the IdeaPad from a user timer.

Requests the gateway's health endpoint through the real Tailscale Serve ingress (as the IdeaPad,
the server's own allowlisted device), and checks the security-relevant invariants, not just HTTP 200:
  device-api == ok, egress == tcp-443-only, wine-supplies == what the live policy says (configured only when the
  policy enables Wine with a source pin, otherwise not-configured),
  cooking-sessions not read-write (writes stay disabled until the recovery gate).
Prints one JSON line; exit 0 healthy, 1 unhealthy. Never prints bodies, headers or identities.
"""
import json
import ssl
from urllib.parse import urlsplit
import urllib.request

from . import config as config_mod

EXPECT = {'device-api': 'ok', 'egress': 'tcp-443-only'}


def expected_wine(cfg):
    wine = cfg.resources.get('wine')
    return 'configured' if (cfg.wine_source and wine is not None and wine.enabled) else 'not-configured'


def probe(config_path, opener=None, timeout=10):
    cfg = config_mod.load(config_path)
    origin = cfg.origin
    u = urlsplit(origin)
    if u.scheme != 'https' or not u.hostname or not u.hostname.endswith('.ts.net'):
        return {'healthy': False, 'reason': 'origin not a tailnet https origin'}
    req = urllib.request.Request(origin + '/api/v1/platform/health', method='GET', headers={
        'X-LifeOS-Client': 'home', 'Sec-Fetch-Site': 'same-origin', 'Accept': 'application/json'})
    open_ = opener or (lambda r: urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context())).open(r, timeout=timeout))
    try:
        with open_(req) as resp:
            status = resp.status
            body = json.loads(resp.read(65537)[:65536])
    except urllib.error.HTTPError as e:
        return {'healthy': False, 'reason': f'http {e.code}'}
    except Exception as e:
        return {'healthy': False, 'reason': type(e).__name__}
    if status != 200 or not isinstance(body, dict):
        return {'healthy': False, 'reason': f'http {status}'}
    domains = body.get('domains', {})
    failures = [k for k, v in EXPECT.items() if domains.get(k) != v]
    if domains.get('wine-supplies') != expected_wine(cfg):
        failures.append('wine-supplies')
    if domains.get('cooking-sessions') not in ('read-only', 'disabled'):
        failures.append('cooking-sessions')
    if any(v != 'ready' for v in body.get('apps', {}).values()) or not body.get('apps'):
        failures.append('apps')
    out = {'healthy': not failures, 'release': body.get('release'), 'domains': {k: domains.get(k) for k in
           ('device-api', 'egress', 'wine-supplies', 'cooking-sessions')}}
    if failures:
        out['failed'] = sorted(failures)
    return out
