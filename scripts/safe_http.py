"""Direct HTTP(S) GETs pinned to validated DNS results, including redirects.

No ambient proxies, automatic redirects, second hostname resolution, or TLS
verification bypass. HTTPS keeps the original host for SNI/certificate/Host.
"""
from contextlib import contextmanager
import http.client
import ipaddress
import re
import socket
import gzip
import io
import ssl
from urllib.error import HTTPError
from urllib.parse import urlsplit, urljoin

MAX_REDIRECTS = 5
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
_SSL_CONTEXT = ssl.create_default_context()


class BlockedURL(ValueError):
    pass


def resolve_target(url):
    try:
        if re.search(r'[\s\x00-\x1f\x7f\\]', url):
            raise BlockedURL('invalid URL characters')
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https'):
            raise BlockedURL('blocked scheme: ' + (parsed.scheme or 'missing'))
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        if not host or parsed.username is not None or parsed.password is not None:
            raise BlockedURL('missing host or forbidden credentials')
        host = host.encode('idna').decode('ascii')
        local = host.lower().rstrip('.')
        if local == 'localhost' or local.endswith(('.localhost', '.local')):
            raise BlockedURL('blocked local host')
        try:
            literal = ipaddress.ip_address(local)
        except ValueError:
            literal = None
        if literal is not None:
            mapped = getattr(literal, 'ipv4_mapped', None)
            if not literal.is_global or literal.is_multicast or (mapped is not None and not mapped.is_global):
                raise BlockedURL('blocked IP: ' + host)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise BlockedURL('DNS returned no addresses')
        for family, socktype, proto, _, address in infos:
            ip = ipaddress.ip_address(address[0])
            # is_global also excludes shared-address space (100.64/10).
            mapped = getattr(ip, 'ipv4_mapped', None)
            if not ip.is_global or ip.is_multicast or (mapped is not None and not mapped.is_global):
                raise BlockedURL('blocked resolved IP: ' + address[0])
        return parsed, host, port, infos
    except (ValueError, UnicodeError, OSError) as exc:
        if isinstance(exc, BlockedURL):
            raise
        raise BlockedURL(str(exc)) from exc


def connect_pinned(infos, timeout):
    """Connect numeric sockaddr values directly; never resolve the host again."""
    last_error = None
    for family, socktype, proto, _, address in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error or OSError('no usable addresses')


@contextmanager
def open_url(url, headers, timeout, max_redirects=MAX_REDIRECTS):
    for hop in range(max_redirects + 1):
        parsed, host, port, infos = resolve_target(url)
        if parsed.scheme == 'https':
            connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CONTEXT)
        else:
            connection = http.client.HTTPConnection(host, port, timeout=timeout)
        # HTTP(S)Connection still sees the hostname; only the socket dial is pinned.
        connection._create_connection = lambda *args, **kwargs: connect_pinned(infos, timeout)
        try:
            path = parsed.path or '/'
            if parsed.query:
                path += '?' + parsed.query
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                response.close()
                if not location:
                    raise BlockedURL('redirect missing Location')
                if hop == max_redirects:
                    raise BlockedURL('redirect limit exceeded')
                url = urljoin(url, location)
                continue
            if response.status >= 400:
                response.close()
                raise HTTPError(url, response.status, response.reason, response.headers, None)
            try:
                yield response
            finally:
                response.close()
            return
        finally:
            connection.close()


class ResponseTooLarge(ValueError):
    pass


def read_limited(response, max_bytes=DEFAULT_MAX_BYTES):
    """Read at most ``max_bytes`` from a response; raise if the body is larger."""
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ResponseTooLarge(f'response exceeds {max_bytes} bytes')
    headers = getattr(response, 'headers', None)
    declared = headers.get('Content-Length') if headers is not None else None
    if declared and declared.strip().isdigit() and len(data) < int(declared):
        # A bounded read returns a short body on early close instead of raising.
        raise http.client.IncompleteRead(data, int(declared) - len(data))
    return data


def gunzip_limited(data, max_bytes=DEFAULT_MAX_BYTES * 2):
    """Decompress gzip data without letting a small bomb expand past ``max_bytes``."""
    # GzipFile reads every member and verifies each trailer (truncation raises
    # EOFError/BadGzipFile); the cumulative read bound stops decompression bombs.
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        out = stream.read(max_bytes + 1)
    if len(out) > max_bytes:
        raise ResponseTooLarge(f'decompressed body exceeds {max_bytes} bytes')
    return out
