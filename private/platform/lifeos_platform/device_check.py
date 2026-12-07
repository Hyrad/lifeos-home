"""B3 credential proof (PLATFORM-03): read-only Device API check for every Device-API-approved device.

Run ONLY inside the Stage B unit sandbox with the OAuth files supplied by LoadCredential
(deploy/device_check.sh). Order: egress lock (fail closed) -> token with exactly devices:core:read ->
for each approved StableID: live LocalAPI whois through the pinned tailscaled socket, owner/untagged/
unexpired checks, then DeviceAuthorization.verify (authorized:true, nodeId, user, node key, addresses,
expiry must all match). Network: 1 token POST + 1 GET per approved device to api.tailscale.com.
Output: StableID, LocalAPI hostname, online flag and PASS/FAIL only; never tokens or credential values.
"""
import json
import os
from pathlib import Path

from . import config as config_mod
from . import netlock
from .identity import DeviceAuthorization, VerifiedProxy, future, pinned_localapi_socket, protected_file


def _localapi_status():
    import http.client
    conn = http.client.HTTPConnection('local-tailscaled.sock', timeout=2)
    conn.auto_open = 0
    conn.sock = pinned_localapi_socket()
    try:
        conn.request('GET', '/localapi/v0/status', headers={'Host': 'local-tailscaled.sock'})
        r = conn.getresponse()
        raw = r.read(4_000_001)
        if r.status != 200 or len(raw) > 4_000_000:
            raise RuntimeError('LocalAPI status unavailable')
        return json.loads(raw)
    finally:
        conn.close()


def run(config_path):
    egress = netlock.apply()
    cfg = config_mod.load(config_path)
    approved = sorted(cfg.device_api_devices)
    if not approved:
        return {'result': 'FAIL', 'reason': 'no resource approves the Device API in this config'}, 1
    creds = Path(os.environ['CREDENTIALS_DIRECTORY'])
    api = DeviceAuthorization(protected_file(creds / 'tailscale-oauth-id'), protected_file(creds / 'tailscale-oauth-secret'),
                              approved, transport=netlock.https_transport('api.tailscale.com'))
    try:
        api.access_token()
        scope = 'devices:core:read (exact)'
    except Exception:
        return {'result': 'FAIL', 'reason': 'token unavailable or scope is not exactly devices:core:read',
                'egress': egress['self_test']}, 1
    status = _localapi_status()
    records = {r['ID']: r for r in [status['Self'], *status.get('Peer', {}).values()]}
    devices = []
    for stable in approved:
        rec = records.get(stable)
        entry = {'stable_id': stable, 'host': rec.get('HostName') if rec else None,
                 'online': bool(rec and (rec.get('Online') or rec is status['Self']))}
        try:
            if rec is None:
                raise ValueError('not in tailnet netmap')
            with VerifiedProxy(pinned_localapi_socket()) as proof:
                who = proof.whois(rec['TailscaleIPs'][0])
            node, user = who['Node'], who['UserProfile']
            base = (node.get('StableID') == stable and user.get('LoginName', '').lower() == cfg.owner_login.lower()
                    and node.get('User') == user.get('ID') and not node.get('Tags') and future(node.get('KeyExpiry')))
            entry['localapi_machine_authorized'] = node.get('MachineAuthorized', 'omitted')
            entry['key_expiry'] = node.get('KeyExpiry')
            entry['device_api'] = 'PASS' if base and api.verify(node, user) is True else 'FAIL'
        except Exception as e:
            entry['device_api'] = 'FAIL'
            entry['reason'] = type(e).__name__
        devices.append(entry)
    ok = all(d['device_api'] == 'PASS' for d in devices)
    return {'result': 'PASS' if ok else 'FAIL', 'scope': scope,
            'egress': f"tcp-443-only landlock-abi-{egress['landlock_abi']}", 'devices': devices}, 0 if ok else 1
