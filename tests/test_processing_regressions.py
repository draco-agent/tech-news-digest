"""Offline reproductions of processing review findings."""
import importlib.util
import sys
from pathlib import Path
from datetime import datetime
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_identifiers_remain_distinct():
    merge = load('merge-sources')
    assert merge.normalize_title('OpenAI releases GPT-4') != merge.normalize_title('OpenAI releases GPT-5')
    articles = [{'title': f'OpenAI releases GPT-{v}', 'link': f'https://example.com/{v}'} for v in (4, 5)]
    assert len(merge.deduplicate_articles(articles)) == 2


def test_history_current_markdown():
    import tempfile
    merge = load('merge-sources')
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / (datetime.now().strftime('%Y-%m-%d') + '.md')
        path.write_text('• **First launch** — Summary. [来源](<https://example.com/1>)\n- **Second launch** — More. [Source](https://example.com/2)\n')
        assert merge.load_previous_digests(Path(directory)) == {'first launch', 'second launch'}


def test_provenance_survives_both_dedup_phases():
    merge = load('merge-sources')
    articles = [{'title': 'Acme releases new reasoning model', 'link': 'https://a.example/story' if i == 0 else 'https://b.example/story', 'source_type': typ, 'source_name': typ, 'quality_score': 10-i} for i, typ in enumerate(['rss', 'web', 'twitter'])]
    result = merge.apply_multi_source_bonus(merge.deduplicate_articles(articles))
    assert len(result) == 1
    assert result[0]['source_count'] == 3
    assert set(result[0]['all_sources']) == {'rss', 'web', 'twitter'}
    assert result[0]['quality_score'] == 20


def test_renderers_optional_title_and_balanced_destinations():
    class Links(HTMLParser):
        def __init__(self, value):
            super().__init__(); self.urls = []; self.feed(value)
        def handle_starttag(self, tag, attrs):
            if tag == 'a': self.urls.append(dict(attrs)['href'])
    validator = load('validate-digest')
    for syntax in ['[Source](https://example.com/a(b(c)) "Article title")', "[Source](<https://example.com/a(b(c))> 'Article title')"]:
        expected = [value[0] for value in validator.links(syntax)]
        for name in ('sanitize-html', 'generate-pdf'):
            result = load(name)._process_inline(syntax)
            assert Links(result).urls == expected, result


def test_plain_mime_preserves_source_url():
    import tempfile
    from email import message_from_string
    mail = load('send-email')
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'email.html'
        path.write_text('<p>Story <a href="https://example.com/a?x=1&amp;y=2"><strong>来源</strong></a></p>')
        msg = message_from_string(mail.build_message('Digest', 'bot@example.com', ['reader@example.com'], path))
        plain = next(part.get_payload(decode=True).decode('utf8') for part in msg.walk() if part.get_content_type() == 'text/plain')
        assert '来源 <https://example.com/a?x=1&y=2>' in plain


def test_enrichment_blocks_redirect_before_internal_transport():
    from unittest.mock import patch
    import io
    import safe_http
    enrich = load('enrich-articles')
    connected, sent = [], []
    class FakeSocket:
        def settimeout(self, timeout): pass
        def setsockopt(self, *args): pass
        def connect(self, address): connected.append(address)
        def sendall(self, data): sent.append(data)
        def makefile(self, *args):
            return io.BytesIO(b'HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/secret\r\nContent-Length: 0\r\n\r\n')
        def close(self): pass
    dns = [(2, 1, 6, '', ('93.184.216.34', 80))]
    with patch.object(safe_http.socket, 'getaddrinfo', return_value=dns), patch.object(safe_http.socket, 'socket', side_effect=lambda *args: FakeSocket()):
        result = enrich.fetch_full_text('http://public.example/story')
    assert result['method'] == 'blocked', result
    assert connected == [('93.184.216.34', 80)], connected
    assert len(sent) == 1
    assert b'GET /story HTTP/1.1' in sent[0]
    assert b'Host: public.example' in sent[0]


def test_pinned_connection_never_reresolves_and_https_keeps_hostname():
    import io
    import ssl
    import safe_http
    from unittest.mock import patch
    connected, sent, tls = [], [], []
    class FakeSocket:
        def settimeout(self, timeout): pass
        def setsockopt(self, *args): pass
        def connect(self, address): connected.append(address)
        def sendall(self, data): sent.append(data)
        def makefile(self, *args):
            return io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Type: text/markdown\r\nContent-Length: 4\r\n\r\nsafe')
        def close(self): pass
    def wrap(context, sock, **kwargs):
        tls.append((kwargs['server_hostname'], context.check_hostname, context.verify_mode))
        return sock
    public = [(2, 1, 6, '', ('93.184.216.34', 8443))]
    private = [(2, 1, 6, '', ('127.0.0.1', 8443))]
    with patch.object(safe_http.socket, 'getaddrinfo', side_effect=[public, private]) as dns, patch.object(safe_http.socket, 'socket', side_effect=lambda *args: FakeSocket()), patch.object(ssl.SSLContext, 'wrap_socket', wrap):
        result = load('enrich-articles').fetch_full_text('https://public.example:8443/story')
    assert result['text'] == 'safe', result
    assert dns.call_count == 1
    assert connected == [('93.184.216.34', 8443)]
    assert tls == [('public.example', True, ssl.CERT_REQUIRED)]
    assert b'Host: public.example:8443' in sent[0]


def test_redirect_targets_and_hop_limit_are_enforced_offline():
    import io
    import safe_http
    from unittest.mock import patch
    for destination in ('file:///etc/passwd', 'http://private.example/secret', '/again'):
        connected = []
        class FakeSocket:
            def settimeout(self, timeout): pass
            def setsockopt(self, *args): pass
            def connect(self, address): connected.append(address)
            def sendall(self, data): pass
            def makefile(self, *args):
                return io.BytesIO(('HTTP/1.1 302 Found\r\nLocation: ' + destination + '\r\nContent-Length: 0\r\n\r\n').encode())
            def close(self): pass
        def dns(host, port, **kwargs):
            return [(2, 1, 6, '', ('10.0.0.1' if host == 'private.example' else '93.184.216.34', port))]
        with patch.object(safe_http.socket, 'getaddrinfo', dns), patch.object(safe_http.socket, 'socket', side_effect=lambda *args: FakeSocket()):
            result = load('enrich-articles').fetch_full_text('http://public.example/story')
        assert result['method'] == 'blocked', result
        assert len(connected) == (safe_http.MAX_REDIRECTS + 1 if destination == '/again' else 1)


def test_fetch_rejects_private_and_malformed_destinations_without_dial():
    import safe_http
    from unittest.mock import patch
    for url in ('http://[::1]/', 'http://169.254.169.254/', 'http://100.64.0.1/', 'http://localhost/', 'http://a.local/', 'http://user:pass@public.example/', 'http://public.example:bad/', 'ftp://public.example/', 'http://public.example/\r\nInjected: bad'):
        with patch.object(safe_http.socket, 'socket', side_effect=AssertionError('must not dial')) as dial:
            result = load('enrich-articles').fetch_full_text(url)
        assert result['method'] == 'blocked', (url, result)
        assert not dial.called


def load_tests(loader, tests, pattern):
    import unittest
    return unittest.TestSuite(unittest.FunctionTestCase(value) for name, value in globals().items() if name.startswith('test_'))

