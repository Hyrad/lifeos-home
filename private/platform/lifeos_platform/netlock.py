"""In-process egress lock for units that need outbound HTTPS (PLATFORM-03 Stage B, owner decision B1(b)).

Applied once, in the main thread, before any other thread, listener or outbound connection exists.
Every failure raises NetlockError; callers must refuse to start (fail closed).

Layers (both inherited by every thread created afterwards):
  1. Landlock (ABI >= 4): TCP connect only to port 443; TCP bind denied. ABI >= 6 also scopes
     abstract Unix sockets and signals to this process.
  2. seccomp (x86_64 only): socket() may create AF_UNIX, or AF_INET/AF_INET6 SOCK_STREAM with
     protocol 0/IPPROTO_TCP. MPTCP, SCTP, UDP, raw and every other transport are refused, because
     Landlock's TCP rules do not cover them (verified on the IdeaPad: MPTCP and SCTP bypassed a
     Landlock-only policy). io_uring_setup is refused (it can create sockets outside socket()).
  3. Self-test that observes each denial; any unexpected result is an error.

Name resolution therefore cannot use UDP. `resolve()` asks systemd-resolved over its AF_UNIX varlink
socket instead, and `https_transport()` connects to the resolved address on 443 with TLS verified
against the hostname. The only remaining outbound capability is TCP port 443 to any address
(see PLATFORM-03 report: tailnet/LAN/Internet hosts listening on 443 stay reachable at the TCP level).
"""
import ctypes
import errno
import http.client
import json
import os
import platform
import socket
import ssl
import struct
import threading
import time

ALLOWED_TCP_PORTS = (443,)
VARLINK_RESOLVE = '/run/systemd/resolve/io.systemd.Resolve'

# Linux x86_64 syscall numbers / constants
SYS_LANDLOCK_CREATE_RULESET, SYS_LANDLOCK_ADD_RULE, SYS_LANDLOCK_RESTRICT_SELF = 444, 445, 446
SYS_SECCOMP, SYS_SOCKET, SYS_IO_URING_SETUP = 317, 41, 425
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_NET_PORT = 2
LANDLOCK_ACCESS_NET_BIND_TCP, LANDLOCK_ACCESS_NET_CONNECT_TCP = 1, 2
LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET, LANDLOCK_SCOPE_SIGNAL = 1, 2
PR_SET_NO_NEW_PRIVS = 38
SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC = 1, 1
AUDIT_ARCH_X86_64 = 0xC000003E
X32_SYSCALL_BIT = 0x40000000
RET_ALLOW, RET_KILL = 0x7FFF0000, 0x80000000
IPPROTO_MPTCP, IPPROTO_SCTP = 262, 132


class NetlockError(RuntimeError):
    pass


class _RulesetAttr(ctypes.Structure):
    _fields_ = [('handled_access_fs', ctypes.c_uint64), ('handled_access_net', ctypes.c_uint64),
                ('scoped', ctypes.c_uint64)]


class _NetPortAttr(ctypes.Structure):  # struct landlock_net_port_attr is __attribute__((packed))
    _layout_ = 'ms'
    _pack_ = 1
    _fields_ = [('allowed_access', ctypes.c_uint64), ('port', ctypes.c_uint64)]


class _SockFilter(ctypes.Structure):
    _fields_ = [('code', ctypes.c_uint16), ('jt', ctypes.c_uint8), ('jf', ctypes.c_uint8), ('k', ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.POINTER(_SockFilter))]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _check(rc, what):
    if rc < 0:
        raise NetlockError(f'{what} failed: {errno.errorcode.get(ctypes.get_errno(), ctypes.get_errno())}')
    return rc


def landlock_abi(libc=None):
    libc = libc or _libc()
    abi = libc.syscall(SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION))
    return abi if abi > 0 else 0


# ---- seccomp program -------------------------------------------------------------------------
LD_W_ABS, JEQ_K, JGE_K, AND_K, RET_K = 0x20, 0x15, 0x35, 0x54, 0x06
OFF_NR, OFF_ARCH = 0, 4


def _arg_low(i):
    return 16 + 8 * i  # little-endian low 32 bits of seccomp_data.args[i]


def _errno_ret(e):
    return 0x00050000 | e


def socket_filter_program():
    """Assemble the BPF program with symbolic jump targets. Returns a list of (code, jt, jf, k)."""
    prog = [
        ('ld', OFF_ARCH),
        ('jeq', AUDIT_ARCH_X86_64, None, 'kill'),
        ('ld', OFF_NR),
        ('jge', X32_SYSCALL_BIT, 'kill', None),
        ('jeq', SYS_IO_URING_SETUP, 'eperm', None),
        ('jeq', SYS_SOCKET, None, 'allow'),
        ('ld', _arg_low(0)),
        ('jeq', socket.AF_UNIX, 'allow', None),
        ('jeq', socket.AF_INET, 'inet', None),
        ('jeq', socket.AF_INET6, 'inet', 'eafnosupport'),
        ('label', 'inet'),
        ('ld', _arg_low(1)),
        ('and', 0xF),  # strip SOCK_NONBLOCK / SOCK_CLOEXEC
        ('jeq', socket.SOCK_STREAM, None, 'eprotonosupport'),
        ('ld', _arg_low(2)),
        ('jeq', 0, 'allow', None),
        ('jeq', socket.IPPROTO_TCP, 'allow', 'eprotonosupport'),
        ('label', 'allow'), ('ret', RET_ALLOW),
        ('label', 'kill'), ('ret', RET_KILL),
        ('label', 'eperm'), ('ret', _errno_ret(errno.EPERM)),
        ('label', 'eafnosupport'), ('ret', _errno_ret(errno.EAFNOSUPPORT)),
        ('label', 'eprotonosupport'), ('ret', _errno_ret(errno.EPROTONOSUPPORT)),
    ]
    labels, n = {}, 0
    for ins in prog:
        if ins[0] == 'label':
            labels[ins[1]] = n
        else:
            n += 1
    out, pc = [], 0
    for ins in prog:
        op = ins[0]
        if op == 'label':
            continue
        if op == 'ld':
            out.append((LD_W_ABS, 0, 0, ins[1]))
        elif op == 'and':
            out.append((AND_K, 0, 0, ins[1]))
        elif op == 'ret':
            out.append((RET_K, 0, 0, ins[1]))
        else:
            code = JEQ_K if op == 'jeq' else JGE_K
            jt = 0 if ins[2] is None else labels[ins[2]] - pc - 1
            jf = 0 if ins[3] is None else labels[ins[3]] - pc - 1
            if not (0 <= jt <= 255 and 0 <= jf <= 255):
                raise NetlockError('seccomp jump out of range')
            out.append((code, jt, jf, ins[1]))
        pc += 1
    return out


def _install_seccomp(libc):
    prog = socket_filter_program()
    arr = (_SockFilter * len(prog))(*[_SockFilter(*i) for i in prog])
    fprog = _SockFprog(len(prog), ctypes.cast(arr, ctypes.POINTER(_SockFilter)))
    _check(libc.syscall(SYS_SECCOMP, SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC, ctypes.byref(fprog)), 'seccomp')


def _install_landlock(libc, abi, ports):
    scoped = (LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL) if abi >= 6 else 0
    attr = _RulesetAttr(0, LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP, scoped)
    size = 24 if abi >= 6 else 16
    fd = _check(libc.syscall(SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0)),
                'landlock_create_ruleset')
    try:
        for port in ports:
            rule = _NetPortAttr(LANDLOCK_ACCESS_NET_CONNECT_TCP, port)
            _check(libc.syscall(SYS_LANDLOCK_ADD_RULE, fd, LANDLOCK_RULE_NET_PORT, ctypes.byref(rule), ctypes.c_uint32(0)),
                   'landlock_add_rule')
        _check(libc.syscall(SYS_LANDLOCK_RESTRICT_SELF, fd, ctypes.c_uint32(0)), 'landlock_restrict_self')
    finally:
        os.close(fd)
    return scoped


def _expect_errno(what, fn, allowed):
    try:
        s = fn()
    except OSError as e:
        if e.errno in allowed:
            return errno.errorcode.get(e.errno, str(e.errno))
        raise NetlockError(f'self-test {what}: unexpected {errno.errorcode.get(e.errno, e.errno)}') from None
    try:
        s.close()
    except Exception:
        pass
    raise NetlockError(f'self-test {what}: not denied')


def self_test(libc=None):
    """Observe every denial. Touches nothing listening: connects only to 127.0.0.1:9 (discard), which
    Landlock must refuse with EACCES before any packet is sent."""
    libc = libc or _libc()
    results = {}

    def tcp_connect():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(2)
            s.connect(('127.0.0.1', 9))
        finally:
            s.close()
        return socket.socket(socket.AF_UNIX)  # unreachable unless connect succeeded

    def tcp_bind():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(('127.0.0.1', 0))
        finally:
            s.close()
        return socket.socket(socket.AF_UNIX)

    results['tcp_connect_non_443'] = _expect_errno('tcp connect :9', tcp_connect, {errno.EACCES})
    results['tcp_bind'] = _expect_errno('tcp bind', tcp_bind, {errno.EACCES})
    results['mptcp'] = _expect_errno('mptcp', lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, IPPROTO_MPTCP), {errno.EPROTONOSUPPORT})
    results['sctp'] = _expect_errno('sctp', lambda: socket.socket(socket.AF_INET, socket.SOCK_SEQPACKET, IPPROTO_SCTP), {errno.EPROTONOSUPPORT})
    results['udp'] = _expect_errno('udp', lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM), {errno.EPROTONOSUPPORT})
    results['udp6'] = _expect_errno('udp6', lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM), {errno.EPROTONOSUPPORT})
    results['raw'] = _expect_errno('raw', lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP), {errno.EPROTONOSUPPORT})
    results['packet_family'] = _expect_errno('AF_PACKET', lambda: socket.socket(17, socket.SOCK_RAW, 0), {errno.EAFNOSUPPORT})
    rc = libc.syscall(SYS_IO_URING_SETUP, ctypes.c_uint32(1), None)
    if rc >= 0 or ctypes.get_errno() not in (errno.EPERM, errno.EFAULT):
        raise NetlockError('self-test io_uring: not denied')
    if ctypes.get_errno() != errno.EPERM:
        raise NetlockError('self-test io_uring: reached kernel (seccomp not applied)')
    results['io_uring'] = 'EPERM'
    return results


def apply(ports=ALLOWED_TCP_PORTS):
    """Install the lock or raise NetlockError. Returns a sanitized status dict for health/logs."""
    if platform.system() != 'Linux' or platform.machine() != 'x86_64' or struct.calcsize('P') != 8:
        raise NetlockError('unsupported platform (Linux x86_64 required)')
    if threading.active_count() != 1:
        raise NetlockError('must be applied before any thread starts')
    libc = _libc()
    abi = landlock_abi(libc)
    if abi < 4:
        raise NetlockError(f'Landlock network rules unavailable (ABI {abi})')
    _check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), 'no_new_privs')
    scoped = _install_landlock(libc, abi, ports)
    _install_seccomp(libc)
    tests = self_test(libc)
    return {'landlock_abi': abi, 'tcp_connect_ports': list(ports), 'scoped': bool(scoped), 'seccomp': 'socket-tcp-only',
            'self_test': tests}


# ---- UDP-free resolution and HTTPS transport ----------------------------------------------------
def resolve(host, timeout=2.0, path=VARLINK_RESOLVE):
    """A/AAAA via systemd-resolved varlink (AF_UNIX). Returns a de-duplicated address list."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(json.dumps({'method': 'io.systemd.Resolve.ResolveHostname', 'parameters': {'name': host}}).encode() + b'\0')
        buf = b''
        while not buf.endswith(b'\0'):
            chunk = s.recv(65536)
            if not chunk or len(buf) > 262144:
                raise OSError('resolver reply invalid')
            buf += chunk
    finally:
        s.close()
    reply = json.loads(buf[:-1])
    if 'error' in reply:
        raise OSError('resolution failed')
    out = []
    for a in reply['parameters']['addresses']:
        fam = {2: socket.AF_INET, 10: socket.AF_INET6}[a['family']]
        addr = socket.inet_ntop(fam, bytes(a['address']))
        if (fam, addr) not in out:
            out.append((fam, addr))
    if not out:
        raise OSError('no addresses')
    return out


def connect_order(addresses, per_family=3):
    """IPv4 first, then IPv6 (hosts without an IPv6 route fail fast with ENETUNREACH), bounded."""
    v4 = [a for a in addresses if a[0] == socket.AF_INET][:per_family]
    v6 = [a for a in addresses if a[0] == socket.AF_INET6][:per_family]
    return v4 + v6


def https_transport(host, max_bytes=131072, total_timeout=8.0, connect_timeout=4.0, resolver=resolve, context=None):
    """Return a `transport(method, path, headers, body)` for the verbatim DeviceAuthorization.
    TLS is verified against `host` (system trust store, hostname check), port is always 443."""
    ctx = context or ssl.create_default_context()
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise NetlockError('TLS context must verify certificates and hostname')

    def transport(method, path, headers, body=None):
        deadline = time.monotonic() + total_timeout
        last = None
        for fam, addr in connect_order(resolver(host)):
            if time.monotonic() >= deadline:
                break
            raw = socket.socket(fam, socket.SOCK_STREAM)
            raw.settimeout(min(connect_timeout, max(0.1, deadline - time.monotonic())))
            try:
                raw.connect((addr, 443))
            except OSError as e:
                raw.close(); last = e
                continue
            conn = http.client.HTTPSConnection(host, 443, timeout=connect_timeout, context=ctx)
            try:
                conn.sock = ctx.wrap_socket(raw, server_hostname=host)
            except BaseException:
                raw.close()
                raise
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                chunks, size = [], 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    conn.sock.settimeout(min(connect_timeout, remaining))
                    chunk = resp.read1(min(65536, max_bytes + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk); size += len(chunk)
                    if size > max_bytes:
                        raise ValueError('Response limit')
                return resp.status, dict(resp.getheaders()), b''.join(chunks)
            finally:
                conn.close()
        raise last or OSError('unreachable')
    return transport
