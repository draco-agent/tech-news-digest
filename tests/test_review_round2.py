"""Offline regressions for the cross-model review fixes (Claude/Codex/Gemini)."""
import gzip
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_') + '_r2', SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NOW = datetime.now(timezone.utc)


class Response(io.BytesIO):
    def __init__(self, body, headers=None, url='https://example.test/feed'):
        super().__init__(body)
        self.headers = headers or {}
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class MergeTests(unittest.TestCase):
    merge = load('merge-sources')

    def test_versioned_suffix_is_not_stripped_or_deduplicated(self):
        a, b = 'Project - Version 2.1', 'Project - Version 2.2'
        self.assertNotEqual(self.merge.normalize_title(a), self.merge.normalize_title(b))
        articles = [dict(title=a, link='https://e.com/21', quality_score=2), dict(title=b, link='https://e.com/22', quality_score=1)]
        self.assertEqual(len(self.merge.deduplicate_articles(articles)), 2)
        # Plain publisher suffixes are still removed.
        self.assertEqual(self.merge.normalize_title('OpenAI ships a thing - The Verge'), 'openai ships a thing')
        # Long unmatched suffixes must not trigger catastrophic regex backtracking.
        import time
        start = time.perf_counter()
        self.merge.normalize_title('Title - ' + 'a' * 300 + ' b c d e f')
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_domain_strips_only_leading_www(self):
        self.assertEqual(self.merge.get_domain('https://www.wsj.com/x'), 'wsj.com')
        self.assertEqual(self.merge.get_domain('https://awww.example.com/'), 'awww.example.com')
        self.assertEqual(self.merge.normalize_url('https://shop.www.example.com/a/'), 'shop.www.example.com/a')

    def test_duplicates_keep_topics_and_empty_titles_do_not_collapse(self):
        primary = dict(title='Same story here today', link='https://a.com/1', topics=['llm'], quality_score=5)
        dup = dict(title='Same story here today', link='https://b.com/1', topics=['ai-agent'], quality_score=1)
        merged = self.merge.deduplicate_articles([primary, dup])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['topics'], ['llm', 'ai-agent'])
        groups = self.merge.group_by_topics([dict(title='🚀🚀', link='https://a.com/x', topics=['llm']),
                                             dict(title='!!!', link='https://b.com/y', topics=['llm'])])
        self.assertEqual(len(groups['llm']), 2)


class ConfigTests(unittest.TestCase):
    def test_enable_only_overlay_patches_default(self):
        import config_loader
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / 'defaults').mkdir()
            (root / 'cfg').mkdir()
            default = dict(id='reddit-x', type='reddit', subreddit='x', name='r/x', priority=False, topics=['llm'], enabled=False)
            (root / 'defaults' / 'sources.json').write_text(json.dumps(dict(sources=[default])))
            (root / 'cfg' / 'tech-news-digest-sources.json').write_text(json.dumps(dict(sources=[
                dict(id='reddit-x', enabled=True),
                dict(id='custom', type='rss', url='https://e.com/f', name='c', priority=False, topics=['llm']),
                dict(id='custom', type='rss', url='https://e.com/f', name='c', priority=False, topics=['llm']),
            ])))
            merged = config_loader.load_merged_sources(root / 'defaults', root / 'cfg')
        self.assertEqual(merged[0], dict(default, enabled=True))
        self.assertEqual([s['id'] for s in merged], ['reddit-x', 'custom'])

    def test_state_dir_expands_tilde_and_atomic_write(self):
        import config_loader
        with tempfile.TemporaryDirectory() as home, patch.dict('os.environ', {'HOME': home, 'TECH_NEWS_DIGEST_STATE_DIR': '~/state'}):
            path = config_loader.get_state_path('x.json')
            self.assertEqual(path, Path(home) / 'state' / 'x.json')
            config_loader.write_json_atomic(path, {'a': 1})
            self.assertEqual(json.loads(path.read_text()), {'a': 1})
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['x.json'])


class EnrichAndHttpTests(unittest.TestCase):
    def test_enrich_domain_and_skip_list(self):
        enrich = load('enrich-articles')
        self.assertEqual(enrich.get_domain('https://www.wsj.com/a'), 'wsj.com')
        self.assertEqual(enrich.fetch_full_text('https://www.wsj.com/a')['method'], 'skipped')

    def test_bounded_reads(self):
        import safe_http
        self.assertEqual(safe_http.read_limited(io.BytesIO(b'abc'), 3), b'abc')
        with self.assertRaises(safe_http.ResponseTooLarge):
            safe_http.read_limited(io.BytesIO(b'abcd'), 3)
        bomb = gzip.compress(b'\0' * 100000)
        with self.assertRaises(safe_http.ResponseTooLarge):
            safe_http.gunzip_limited(bomb, 1000)
        self.assertEqual(safe_http.gunzip_limited(gzip.compress(b'hi'), 1000), b'hi')


class WebTests(unittest.TestCase):
    web = load('fetch-web')

    def test_tavily_emits_topic_id(self):
        query = dict(query='q', status='ok', total=1, results=[dict(title='t', snippet='s', link='https://e.com')])
        with patch.object(self.web, 'search_tavily', return_value=query):
            result = self.web.search_topic_tavily(dict(id='llm', search=dict(queries=['q'])), 'k')
        self.assertEqual(result['topic_id'], 'llm')

    def test_brave_results_use_page_age_not_fetch_time(self):
        payload = dict(web=dict(results=[dict(title='a', url='https://e.com/a', description='d'),
                                         dict(title='b', url='https://e.com/b', description='d', page_age='2026-01-02T03:04:05')]))
        with patch.object(self.web, 'urlopen', return_value=Response(json.dumps(payload).encode())):
            results = self.web._brave_search_single('q', 'key')['results']
        self.assertEqual(results[0]['date'], '')
        self.assertEqual(results[1]['date'], '2026-01-02T03:04:05+00:00')
        self.assertTrue(results[0]['fetched_at'])

    def test_freshness_is_parsed_consistently(self):
        now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.assertEqual(self.web.brave_freshness_param('pd'), 'pd')
        self.assertEqual(self.web.brave_freshness_param('1w'), 'pw')
        self.assertEqual(self.web.brave_freshness_param('48h', now), '2026-12-08to2026-12-10')
        self.assertEqual([self.web.tavily_days_param(v) for v in ('pd', '1w', '48h', '36h', '1m', 'PW')], [1, 7, 2, 2, 30, 7])
        self.assertIsNone(self.web.parse_freshness_hours('soon'))


class ValidatorTests(unittest.TestCase):
    def test_python39_safe_repository_parse(self):
        validator = load('validate-digest')
        self.assertEqual(validator.repository('x', ['https://github.com/Owner/Repo.git']), 'owner/repo')


class EmailTests(unittest.TestCase):
    mail = load('send-email')

    def test_unknown_outcome_does_not_fall_back(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd[0])
            raise subprocess.TimeoutExpired(cmd, 30)
        with tempfile.TemporaryDirectory() as root:
            html = Path(root) / 'b.html'
            html.write_text('<p>x</p>')
            argv = ['send-email', '--to', 'a@example.com', '--subject', 'S', '--html', str(html)]
            with patch.object(sys, 'argv', argv), patch.object(self.mail.subprocess, 'run', side_effect=run):
                self.assertEqual(self.mail.main(), 3)
        self.assertEqual(calls, ['msmtp'])

    def test_missing_attachment_and_header_injection_block_send(self):
        with tempfile.TemporaryDirectory() as root, patch.object(self.mail.subprocess, 'run') as run:
            html = Path(root) / 'b.html'
            html.write_text('<p>x</p>')
            for extra in (['--attach', str(Path(root) / 'missing.pdf')], ['--to=-oQ/tmp/x'], ['--subject', 'a\nBcc: x@y.z']):
                argv = ['send-email', '--to', 'a@example.com', '--subject', 'S', '--html', str(html)] + extra
                with self.subTest(extra=extra), patch.object(sys, 'argv', argv):
                    self.assertNotEqual(self.mail.main(), 0)
            run.assert_not_called()

    def test_synchronous_rejection_falls_back_to_sendmail(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd[0])
            return subprocess.CompletedProcess(cmd, 78 if cmd[0] == 'msmtp' else 0, b'', b'no config')
        with tempfile.TemporaryDirectory() as root:
            html = Path(root) / 'b.html'
            html.write_text('<p>x</p>')
            argv = ['send-email', '--to', 'a@example.com', '--subject', 'S', '--html', str(html)]
            with patch.object(sys, 'argv', argv), patch.object(self.mail.subprocess, 'run', side_effect=run):
                self.assertEqual(self.mail.main(), 0)
        self.assertEqual(calls, ['msmtp', 'sendmail'])

    def test_recipients_follow_end_of_options_marker(self):
        with patch.object(self.mail.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as run:
            self.assertEqual(self.mail.send_via_msmtp('m', ['a@example.com']), self.mail.SENT)
        self.assertEqual(run.call_args[0][0], ['msmtp', '--read-envelope-from', '--', 'a@example.com'])


class RssTests(unittest.TestCase):
    rss = load('fetch-rss')
    SOURCE = dict(id='s', name='S', url='https://example.test/feed', priority=False, topics=['llm'])

    def fetch(self, body, headers=None):
        self.rss._rss_cache = {}
        with patch.object(self.rss, 'urlopen', return_value=Response(body, headers)), patch.object(self.rss.time, 'sleep'):
            return self.rss.fetch_feed_with_retry(self.SOURCE, NOW - timedelta(hours=48))

    def test_html_error_page_is_not_a_healthy_empty_feed(self):
        self.assertEqual(self.fetch(b'<html><body>Login</body></html>')['status'], 'error')
        self.assertEqual(self.fetch(b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>')['status'], 'ok')
        self.assertEqual(self.fetch(b'<atom:feed xmlns:atom="http://www.w3.org/2005/Atom"></atom:feed>')['status'], 'ok')

    def test_validators_are_cached_only_with_parsed_body(self):
        result = self.fetch(b'<html>oops</html>', {'ETag': '"v1"'})
        self.assertEqual(result['status'], 'error')
        self.assertNotIn(self.SOURCE['url'], self.rss._rss_cache)

    @unittest.skipUnless(load('fetch-rss').HAS_FEEDPARSER, 'feedparser not installed')
    def test_feedparser_caps_after_filtering_and_drops_unsafe_links(self):
        old = (NOW - timedelta(days=30)).strftime('%a, %d %b %Y %H:%M:%S +0000')
        new = NOW.strftime('%a, %d %b %Y %H:%M:%S +0000')
        items = [f'<item><title>old{i}</title><link>https://example.test/o{i}</link><pubDate>{old}</pubDate></item>' for i in range(25)]
        items.append(f'<item><title>bad</title><link>javascript:alert(1)</link><pubDate>{new}</pubDate></item>')
        items.append(f'<item><title>fresh</title><link>https://example.test/new</link><pubDate>{new}</pubDate></item>')
        feed = '<rss version="2.0"><channel>' + ''.join(items) + '</channel></rss>'
        articles = self.rss.parse_feed_feedparser(feed, NOW - timedelta(hours=48), self.SOURCE['url'])
        self.assertEqual([a['link'] for a in articles], ['https://example.test/new'])


class TwitterAndRedditTests(unittest.TestCase):
    def test_getxapi_page_two_failure_is_partial(self):
        tw = load('fetch-twitter')
        tweet = dict(id='1', text='News', createdAt=NOW.strftime('%a %b %d %H:%M:%S %z %Y'))

        def network(req, **kwargs):
            if 'cursor=' in req.full_url:
                raise TimeoutError('offline')
            return Response(json.dumps(dict(tweets=[tweet], has_more=True, next_cursor='n')).encode())
        backend = tw.GetXApiBackend('k' * 16)
        source = dict(id='x', name='X', handle='x', priority=False, topics=['llm'])
        with patch.object(tw, 'urlopen', side_effect=network), patch.object(tw.time, 'sleep'):
            result = backend._fetch_user_tweets(source, NOW - timedelta(hours=48))
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['truncated'])

    def test_reddit_output_has_pipeline_status_fields(self):
        reddit = load('fetch-reddit')
        sources = [dict(id='r', subreddit='x', name='r/x', type='reddit', topics=['llm'])]
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / 'r.json'
            argv = ['fetch-reddit', '--output', str(out)]
            failed = dict(source_id='r', status='error', count=0, articles=[])
            with patch.object(sys, 'argv', argv), patch.object(reddit, 'load_reddit_sources', return_value=sources), \
                    patch.object(reddit, 'get_oauth_token', return_value=(None, 'none')), \
                    patch.object(reddit, 'fetch_subreddit', return_value=failed):
                self.assertEqual(reddit.main(), 1)
            data = json.loads(out.read_text())
        self.assertEqual(data['status'], 'error')
        self.assertIn('generated', data)


class SecondReviewTests(unittest.TestCase):
    """Follow-ups from the Codex/Gemini review of the first fix commit."""

    def test_title_suffix_and_version_identity(self):
        merge = load('merge-sources')
        n = merge.normalize_title
        self.assertNotEqual(n('Company statement - Open sourcing weights | The Verge'),
                            n('Company statement - Closing the API | The Verge'))
        self.assertNotEqual(n('Project Version 1.11'), n('Project Version 11.1'))
        self.assertNotEqual(n('Release notes | v2.1'), n('Release notes | v2.2'))
        self.assertEqual(n('Big news | TechCrunch'), 'big news')
        merged = merge.deduplicate_articles([dict(title='Same story here today', link='https://a.com', topics=None, quality_score=5),
                                             dict(title='Same story here today', link='https://b.com', topics=['llm'], quality_score=1)])
        self.assertEqual(merged[0]['topics'], ['llm'])

    def test_signal_kill_is_unknown(self):
        mail = load('send-email')
        with patch.object(mail.subprocess, 'run', return_value=subprocess.CompletedProcess([], -9, b'', b'')):
            self.assertEqual(mail.send_via_msmtp('m', ['a@example.com']), mail.UNKNOWN)

    def test_short_body_and_bad_gzip_are_rejected(self):
        import http.client
        import safe_http
        with self.assertRaises(http.client.IncompleteRead):
            safe_http.read_limited(Response(b'abc', {'Content-Length': '10'}), 100)
        self.assertEqual(safe_http.read_limited(Response(b'abc', {'Content-Length': '3'}), 100), b'abc')
        two = gzip.compress(b'a' * 600) + gzip.compress(b'b' * 600)
        with self.assertRaises(safe_http.ResponseTooLarge):
            safe_http.gunzip_limited(two, 1000)
        with self.assertRaises((EOFError, OSError)):
            safe_http.gunzip_limited(gzip.compress(b'hello world')[:-4], 1000)

    def test_rss_root_check_and_cap_after_domain_filter(self):
        rss = load('fetch-rss')
        source = dict(id='s', name='S', url='https://example.test/feed', priority=False, topics=['llm'],
                      expected_domains=['example.test'])

        def fetch(body):
            rss._rss_cache = {}
            with patch.object(rss, 'urlopen', return_value=Response(body)), patch.object(rss.time, 'sleep'):
                return rss.fetch_feed_with_retry(source, NOW - timedelta(hours=48))
        self.assertEqual(fetch(b'<html><!-- <rss> --><body>login</body></html>')['status'], 'error')
        date = NOW.strftime('%a, %d %b %Y %H:%M:%S +0000')
        items = ''.join(f'<item><title>off{i}</title><link>https://other.test/{i}</link><pubDate>{date}</pubDate></item>' for i in range(20))
        items += f'<item><title>ok</title><link>https://example.test/ok</link><pubDate>{date}</pubDate></item>'
        result = fetch(('<rss version="2.0"><channel>' + items + '</channel></rss>').encode())
        self.assertEqual([a['link'] for a in result['articles']], ['https://example.test/ok'])

    def test_brave_month_window_is_exact(self):
        web = load('fetch-web')
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.assertEqual(web.brave_freshness_param('720h', now), '2026-11-10to2026-12-10')
        self.assertEqual(web.brave_freshness_param('pm'), 'pm')
        self.assertTrue(web._before_cutoff(dict(date=(now - timedelta(hours=50)).isoformat()), now - timedelta(hours=48)))
        self.assertFalse(web._before_cutoff(dict(date=''), now))

    def test_getxapi_page_crossing_cutoff_is_complete(self):
        tw = load('fetch-twitter')
        fmt = '%a %b %d %H:%M:%S %z %Y'
        tweets = [dict(id='1', text='News', createdAt=NOW.strftime(fmt)),
                  dict(id='2', text='Old', createdAt=(NOW - timedelta(hours=72)).strftime(fmt))]
        backend = tw.GetXApiBackend('k' * 16)
        source = dict(id='x', name='X', handle='x', priority=False, topics=['llm'])
        with patch.object(tw, 'urlopen', return_value=Response(json.dumps(dict(tweets=tweets, has_more=True, next_cursor='n')).encode())):
            result = backend._fetch_user_tweets(source, NOW - timedelta(hours=48))
        self.assertEqual(result['status'], 'ok')
        self.assertFalse(result['truncated'])

    def test_failed_reddit_output_is_not_resumed(self):
        reddit = load('fetch-reddit')
        sources = [dict(id='r', subreddit='x', name='r/x', type='reddit', topics=['llm'])]
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / 'r.json'
            out.write_text(json.dumps(dict(status='error', subreddits=[dict(status='error')])))
            ok = dict(source_id='r', status='ok', count=1, articles=[])
            with patch.object(sys, 'argv', ['fetch-reddit', '--output', str(out)]), \
                    patch.object(reddit, 'load_reddit_sources', return_value=sources), \
                    patch.object(reddit, 'get_oauth_token', return_value=(None, 'none')), \
                    patch.object(reddit, 'fetch_subreddit', return_value=ok) as fetch:
                self.assertEqual(reddit.main(), 0)
            fetch.assert_called_once()


if __name__ == '__main__':
    unittest.main()
