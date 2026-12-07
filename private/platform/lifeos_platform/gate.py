"""Authenticating gate for a loopback-only LifeOS app on its OWN origin (first functional pass: Game Shelf on :443).

Game Shelf binds 127.0.0.1:4317 and trusts any caller that reaches it (mutations additionally need its session token
and an exact local Origin). It must not join the shared Home/Cooking/Wine origin (separate trust group). This gate gives
it the same front-door guarantees as the platform, on a separate origin, without modifying Game Shelf:

  Tailscale Serve :443 -> unix socket (this gate) -> kernel-bound tailscaled proof -> owner + exact origin/host headers
  -> device allowlist + policy expiry + Device API evidence (identical code to the platform) -> forward to 127.0.0.1:PORT
  with Host/Origin rewritten to the loopback values Game Shelf expects, identity/forwarding headers removed.

Config (owner-only JSON): {"schema": 1, "origin": "https://<host>.ts.net", "owner_login": "...",
  "authorization_expires_at": "...Z", "devices": ["n..."], "device_api": true, "upstream_port": 4317}
Fail closed everywhere: any proof/policy failure -> 401/403, upstream failure -> 502, nothing forwarded.
"""
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from .config import ResourcePolicy, authorize_resource
from .identity import Failure, VerifiedProxy, authenticate, protected_file, future

RESOURCE = 'gated-app'
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade'}
STRIP = HOP | {'host', 'origin', 'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto', 'forwarded', 'content-length'}
MAX_BODY = 2 * 1024 * 1024
MAX_RESPONSE = 64 * 1024 * 1024
PATH_OK = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@/?%-]*")


@dataclass(frozen=True)
class GateConfig:
    origin: str
    owner_login: str
    expires_at: str
    devices: frozenset
    device_api: bool
    upstream_port: int

    @property
    def resources(self):
        return {RESOURCE: ResourcePolicy(RESOURCE, self.devices, self.device_api, True)}


def load(path):
    c = json.loads(protected_file(path))
    if set(c) != {'schema', 'origin', 'owner_login', 'authorization_expires_at', 'devices', 'device_api', 'upstream_port'} or c['schema'] != 1:
        raise ValueError('gate config keys')
    u = urlsplit(c['origin'])
    if u.scheme != 'https' or not (u.hostname or '').endswith('.ts.net') or u.path or u.query or u.username or u.port not in (None,):
        raise ValueError('gate origin must be https://<host>.ts.net (default port)')
    if not isinstance(c['owner_login'], str) or '@' not in c['owner_login']:
        raise ValueError('owner')
    if not isinstance(c['devices'], list) or not c['devices'] or not all(isinstance(d, str) and re.fullmatch(r'n[A-Za-z0-9]+', d) for d in c['devices']):
        raise ValueError('devices')
    if type(c['device_api']) is not bool or type(c['upstream_port']) is not int or not 1024 <= c['upstream_port'] <= 65535:
        raise ValueError('device_api/upstream_port')
    if not future(c['authorization_expires_at']):
        raise ValueError('policy expired')
    return GateConfig(c['origin'], c['owner_login'].lower(), c['authorization_expires_at'], frozenset(c['devices']),
                      c['device_api'], c['upstream_port'])


def log(event, **fields):
    sys.stderr.write(json.dumps({'ts': round(time.time(), 3), 'event': event, **fields}, sort_keys=True) + '\n')


class GateServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, socket_path, config_path, device_api=None, connect=None):
        self.config_path = config_path
        self.cfg = load(config_path)
        self.device_api = device_api
        self.connect = connect or (lambda port: http.client.HTTPConnection('127.0.0.1', port, timeout=30))
        self.slots = threading.BoundedSemaphore(16)
        old = os.umask(0o077)
        try:
            super().__init__(socket_path, Handler)
        finally:
            os.umask(old)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'lifeos-gate'
    sys_version = ''

    def log_message(self, *a):
        pass

    def error(self, status, code):
        body = json.dumps({'error': code}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store'); self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def handle_any(self):
        start, dev, status = time.monotonic(), None, 500
        if not self.server.slots.acquire(blocking=False):
            return self.error(503, 'busy')
        try:
            cfg = load(self.server.config_path)  # live reload; any invalid/expired policy denies (500->503 below)
            if not PATH_OK.fullmatch(self.path) or '..' in self.path or len(self.path) > 2048:
                status = 404; return self.error(404, 'not_found')
            if self.headers.get('Transfer-Encoding'):
                status = 411; return self.error(411, 'length_required')
            length = int(self.headers.get('Content-Length') or 0)
            if length < 0 or length > MAX_BODY:
                status = 413; return self.error(413, 'payload_too_large')
            write = self.command not in ('GET', 'HEAD', 'OPTIONS')
            with VerifiedProxy(self.connection) as proof:
                identity = authenticate(self.headers, cfg.origin, cfg.owner_login, cfg.devices, proof.whois, write=write)
                dev = identity.stable_id
                authorize_resource(identity, _PolicyView(cfg), RESOURCE, self.server.device_api)
                body = self.rfile.read(length) if length else None
                headers = {k: v for k, v in self.headers.items() if k.lower() not in STRIP and not k.lower().startswith('tailscale-')}
                headers['Host'] = f'127.0.0.1:{cfg.upstream_port}'
                if self.headers.get('Origin'):
                    headers['Origin'] = f'http://127.0.0.1:{cfg.upstream_port}'  # authenticate() proved it equals cfg.origin
                if body is not None:
                    headers['Content-Length'] = str(len(body))
                conn = self.server.connect(cfg.upstream_port)
                try:
                    conn.request(self.command, self.path, body=body, headers=headers)
                    r = conn.getresponse()
                    data = r.read(MAX_RESPONSE + 1)
                except Exception:
                    raise Failure(502, 'upstream_unavailable') from None
                finally:
                    conn.close()
                if len(data) > MAX_RESPONSE:
                    raise Failure(502, 'upstream_limit')
                proof.check_live()
                status = r.status
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in HOP and k.lower() != 'content-length':
                        self.send_header(k, v)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(data)
        except Failure as f:
            status = f.status
            self.error(f.status, f.code)
        except ValueError:
            status = 503
            self.error(503, 'configuration_unavailable')
        except Exception as e:
            status = 500
            log('gate_error', error=type(e).__name__)
            self.error(500, 'internal_error')
        finally:
            self.server.slots.release()
            import hashlib
            log('request', status=status, ms=int((time.monotonic() - start) * 1000),
                dev=hashlib.sha256(dev.encode()).hexdigest()[:8] if dev else None)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = handle_any


class _PolicyView:
    """Adapter so the platform's authorize_resource() applies unchanged (allowlist, expiry, Device API evidence)."""
    def __init__(self, cfg):
        self.resources, self.expires_at = cfg.resources, cfg.expires_at


def main(argv=None):
    import argparse
    from . import netlock
    from .device_cache import PositiveDeviceCache
    from .identity import DeviceAuthorization
    p = argparse.ArgumentParser(prog='lifeos-gate')
    p.add_argument('--config', required=True); p.add_argument('--socket', required=True)
    a = p.parse_args(argv)
    cfg = load(a.config)
    try:  # egress: loopback upstream port + (if approved) the Device API on 443; nothing else
        egress = netlock.apply(ports=(443, cfg.upstream_port) if cfg.device_api else (cfg.upstream_port,))
    except netlock.NetlockError as e:
        raise SystemExit(f'egress lock unavailable: {e}') from None
    device_api = None
    if cfg.device_api:
        creds = os.environ.get('CREDENTIALS_DIRECTORY')
        if not creds:
            raise SystemExit('Device API approved but no protected credential directory')
        device_api = PositiveDeviceCache(DeviceAuthorization(protected_file(Path(creds) / 'tailscale-oauth-id'),
                                                             protected_file(Path(creds) / 'tailscale-oauth-secret'),
                                                             cfg.devices, transport=netlock.https_transport('api.tailscale.com')))
    sock = Path(a.socket)
    if sock.exists():
        raise SystemExit('Socket already exists; refuse replacement')
    with GateServer(str(sock), a.config, device_api) as server:
        log('start', upstream_port=cfg.upstream_port, devices=len(cfg.devices), device_api=cfg.device_api,
            egress=f"tcp-{'/'.join(map(str, egress['tcp_connect_ports']))}-only landlock-abi-{egress['landlock_abi']}")
        try:
            server.serve_forever()
        finally:
            sock.unlink(missing_ok=True)
