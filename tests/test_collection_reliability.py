"""Offline collection reliability regressions; never touch provider/state APIs."""
import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
rss, gh, tw, web, pipeline = [load(n) for n in ('fetch-rss', 'fetch-github', 'fetch-twitter', 'fetch-web', 'run-pipeline')]
SOURCE = dict(id='example', name='Example', url='https://example.test/feed', repo='example/repo', handle='example', priority=False, topics=['llm'])

class ReliabilityTests(unittest.TestCase):
    def test_all_failed_mains_are_errors_not_empty_success(self):
        for module, loader in ((rss, 'load_sources'), (gh, 'load_sources'), (tw, 'load_twitter_sources')):
            for statuses, expected in ((['error'], 'error'), (['ok'], 'empty'), ([], 'skipped'), (['ok', 'error'], 'partial')):
                with self.subTest(module=module.__name__, statuses=statuses), tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                    out = Path(root) / 'out.json'
                    results = [dict(source_id='example', name='Example', handle='example', status=s, error='offline', count=0, articles=[]) for s in statuses]
                    stack.enter_context(patch.object(sys, 'argv', ['fetch', '--force', '--output', str(out)]))
                    stack.enter_context(patch.object(module, loader, return_value=[SOURCE] * len(statuses)))
                    if module is tw:
                        backend = unittest.mock.Mock()
                        backend.fetch_all.return_value = results
                        stack.enter_context(patch.object(tw, 'select_backend', return_value=backend))
                    else:
                        prefix = 'rss' if module is rss else 'github'
                        stack.enter_context(patch.object(module, '_get_' + prefix + '_cache', return_value={}))
                        stack.enter_context(patch.object(module, '_flush_' + prefix + '_cache'))
                        stack.enter_context(patch.object(module, 'fetch_feed_with_retry' if module is rss else 'fetch_releases_with_retry', side_effect=results))
                        if module is gh:
                            stack.enter_context(patch.object(gh, 'resolve_github_token', return_value='test'))
                    rc = module.main()
                    self.assertEqual(json.loads(out.read_text())['status'], expected)
                    self.assertEqual(rc, 1 if expected == 'error' else 0)

    def test_trending_all_queries_fail_is_error(self):
        with tempfile.TemporaryDirectory() as root, patch.object(sys, 'argv', ['fetch', '--output', str(Path(root) / 'trending.json')]), patch.object(gh, 'resolve_github_token', return_value='test'), patch.object(gh, 'urlopen', side_effect=TimeoutError('offline')):
            self.assertEqual(gh.cmd_trending(), 1)
            self.assertEqual(json.loads((Path(root) / 'trending.json').read_text())['status'], 'error')

    def test_web_main_all_queries_fail_is_error(self):
        for backend in ('brave', 'tavily'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                out = Path(root) / 'web.json'
                stack.enter_context(patch.object(sys, 'argv', ['fetch', '--output', str(out)]))
                stack.enter_context(patch.dict(web.os.environ, {'WEB_SEARCH_BACKEND': backend}))
                stack.enter_context(patch.object(web, 'get_brave_api_keys', return_value=['test']))
                stack.enter_context(patch.object(web, 'get_tavily_api_key', return_value='test'))
                stack.enter_context(patch.object(web, 'select_brave_key_and_limits', return_value=('test', 1, 1)))
                stack.enter_context(patch.object(web, 'load_topics', return_value=[dict(id='llm', search=dict(queries=['q']))]))
                stack.enter_context(patch.object(web, 'search_' + backend, return_value=dict(query='q', status='error', total=0, results=[], error='offline')))
                stack.enter_context(patch.object(web.time, 'sleep'))
                self.assertEqual(web.main(), 1)
                self.assertEqual(json.loads(out.read_text())['status'], 'error')

    def test_brave_query_failure_is_not_topic_success(self):
        topic = dict(id='llm', search=dict(queries=['a']))
        with patch.object(web, 'search_brave', return_value=dict(query='a', status='error', error='offline', total=0, results=[])), patch.object(web.time, 'sleep'):
            self.assertEqual(web.search_topic_brave(topic, 'test')['status'], 'error')

    def test_pipeline_infers_failure_for_legacy_collectors(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / 'reddit.json'
            fixture = json.loads((SCRIPTS.parent / 'tests' / 'fixtures' / 'reddit.json').read_text())
            fixture.update(subreddits_ok=0, total_posts=0)
            for subreddit in fixture['subreddits']:
                subreddit.update(status='error', error='offline', count=0, articles=[])
            out.write_text(json.dumps(fixture))
            with patch.object(pipeline.subprocess, 'run', return_value=unittest.mock.Mock(returncode=0, stderr='')):
                self.assertEqual(pipeline.run_step('Reddit', 'fetch-reddit.py', [], out)['status'], 'error')

    def test_run_step_consumes_semantic_failure(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / 'out.json'
            out.write_text(json.dumps(dict(status='error', total_articles=0)))
            with patch.object(pipeline.subprocess, 'run', return_value=unittest.mock.Mock(returncode=0, stderr='')):
                self.assertEqual(pipeline.run_step('RSS', 'fetch-rss.py', [], out)['status'], 'error')

class PipelineReuseTests(unittest.TestCase):
    def test_reuse_rejects_invalid_stale_or_tampered_payloads(self):
        import hashlib
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'rss.json'
            for payload in ([], dict(generated=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), status='empty')):
                path.write_text(json.dumps(payload))
                path.with_suffix('.provenance.json').write_text(json.dumps(dict(signature='test', sha256=hashlib.sha256(path.read_bytes()).hexdigest())))
                self.assertIsNone(pipeline.read_reusable(path, 'test'))
            path.write_text(json.dumps(dict(generated=datetime.now(timezone.utc).isoformat(), status='empty')))
            path.with_suffix('.provenance.json').write_text(json.dumps(dict(signature='test', sha256='wrong')))
            self.assertIsNone(pipeline.read_reusable(path, 'test'))

    def test_reuse_checks_provenance_and_merge_allowlist(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            reuse = root / 'reuse'
            reuse.mkdir()
            defaults = root / 'defaults'
            defaults.mkdir()
            (defaults / 'sources.json').write_text('{}')
            out = root / 'out.json'
            calls = []
            def run(name, script, args, output, *pos, **kw):
                calls.append((name, args))
                payload = dict(status='empty', generated=datetime.now(timezone.utc).isoformat(), total_articles=0, sources=[])
                output.write_text(json.dumps(payload))
                return dict(name=name, status='empty' if name == 'RSS' else 'ok', count=0, elapsed_s=0, stderr_tail=[])
            argv = ['pipeline', '--only', 'rss', '--defaults', str(defaults), '--reuse-dir', str(reuse), '--output', str(out)]
            (reuse / 'twitter.json').write_text('{"status":"ok","total_articles":1}')
            (reuse / 'rss.json').write_text('{"status":"empty","total_articles":0}')
            with patch.object(sys, 'argv', argv), patch.object(pipeline, 'run_step', side_effect=run):
                self.assertEqual(pipeline.main(), 0)
                self.assertIn('RSS', [name for name, args in calls])
                merge_args = next(a for n, a in calls if n == 'Merge')
                self.assertNotIn('--twitter', merge_args)
                self.assertIn('--rss', merge_args)
                calls.clear()
                self.assertEqual(pipeline.main(), 0)
                self.assertNotIn('RSS', [name for name, args in calls])
                meta = json.loads(out.with_suffix('.meta.json').read_text())
                self.assertTrue(next(s for s in meta['steps'] if s['name'] == 'RSS')['reused'])
                calls.clear()
                (defaults / 'sources.json').write_text('{"changed":true}')
                self.assertEqual(pipeline.main(), 0)
                self.assertIn('RSS', [name for name, args in calls])
                calls.clear()
                with patch.object(sys, 'argv', argv + ['--hours', '168']):
                    self.assertEqual(pipeline.main(), 0)
                self.assertIn('RSS', [name for name, args in calls])

    def test_offline_pipeline_real_collect_merge_and_reuse(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            defaults = root / 'defaults'
            defaults.mkdir()
            feed = root / 'feed.xml'
            now = datetime.now(timezone.utc)
            feed.write_text('<rss><channel>' + ''.join(f'<item><title>Local {h}</title><link>https://example.test/{h}</link><pubDate>{(now - timedelta(hours=h)).isoformat()}</pubDate></item>' for h in (12, 72)) + '</channel></rss>')
            source = dict(SOURCE, type='rss', enabled=True, url=feed.as_uri())
            (defaults / 'sources.json').write_text(json.dumps(dict(sources=[source])))
            (defaults / 'topics.json').write_text(json.dumps(dict(topics=[dict(id='llm', name='LLM', enabled=True)])))
            reuse = root / 'reuse'
            reuse.mkdir()
            (reuse / 'twitter.json').write_text('{"total_articles":1,"sources":[]}')
            output = root / 'out.json'
            env = dict(os.environ, TECH_NEWS_DIGEST_STATE_DIR=str(root / 'state'))
            command = [sys.executable, str(SCRIPTS / 'run-pipeline.py'), '--only', 'rss', '--defaults', str(defaults), '--hours', '48', '--reuse-dir', str(reuse), '--output', str(output)]
            for reused in (False, True):
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(output.read_text())
                self.assertEqual(data['input_sources']['rss_articles'], 1)
                self.assertEqual(data['input_sources']['twitter_articles'], 0)
                meta = json.loads(output.with_suffix('.meta.json').read_text())
                self.assertEqual(next(s for s in meta['steps'] if s['name'] == 'RSS')['reused'], reused)

    def test_failed_current_collection_still_reaches_health_not_merge(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            calls = []
            def run(name, script, args, output, *pos, **kw):
                calls.append((name, args))
                output.write_text(json.dumps(dict(status='error' if name == 'RSS' else 'ok', sources=[])))
                return dict(name=name, status='error' if name == 'RSS' else 'ok', count=0, elapsed_s=0, stderr_tail=[])
            with patch.object(sys, 'argv', ['pipeline', '--only', 'rss', '--reuse-dir', str(root), '--output', str(root / 'out.json')]), patch.object(pipeline, 'run_step', side_effect=run):
                self.assertEqual(pipeline.main(), 1)
            self.assertNotIn('--rss', next(a for n, a in calls if n == 'Merge'))
            self.assertIn('--rss', next(a for n, a in calls if n == 'Health'))

    def test_failed_rerun_does_not_merge_old_output(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / 'rss.json').write_text('{"status":"ok","total_articles":1}')
            calls = []
            def run(name, script, args, output, *pos, **kw):
                calls.append((name, args))
                if name != 'RSS':
                    output.write_text('{}')
                return dict(name=name, status='error' if name == 'RSS' else 'ok', count=0, elapsed_s=0, stderr_tail=[])
            with patch.object(sys, 'argv', ['pipeline', '--only', 'rss', '--reuse-dir', str(root), '--output', str(root / 'out.json')]), patch.object(pipeline, 'run_step', side_effect=run):
                self.assertEqual(pipeline.main(), 1)
            self.assertNotIn('--rss', next(a for n, a in calls if n == 'Merge'))

class CacheAndPagingTests(unittest.TestCase):
    def test_cache_narrow_and_expand_windows(self):
        now = datetime.now(timezone.utc)
        dates = [(now - timedelta(hours=h)).isoformat() for h in (12, 72)]
        xml = '<rss><channel>' + ''.join(f'<item><title>News</title><link>https://example.test/{i}</link><pubDate>{d}</pubDate></item>' for i, d in enumerate(dates)) + '</channel></rss>'
        releases = [dict(tag_name=f'v1.{i}', html_url=f'https://example.test/{i}', published_at=d) for i, d in enumerate(dates)]
        for module, key, raw in ((rss, SOURCE['url'], xml.encode()), (gh, 'https://api.github.com/repos/example/repo/releases', json.dumps(releases).encode())):
            prefix = 'rss' if module is rss else 'github'
            fetch = module.fetch_feed_with_retry if module is rss else module.fetch_releases_with_retry
            extra = [] if module is rss else ['test']
            def network(req, **kwargs):
                if req.has_header('If-none-match'):
                    raise HTTPError(key, 304, 'Not Modified', {}, None)
                response = io.BytesIO(raw)
                response.headers = {'ETag': 'v1'}
                return response
            with self.subTest(module=prefix), patch.object(module, '_' + prefix + '_cache', {}), patch.object(module, 'urlopen', side_effect=network):
                self.assertEqual(fetch(SOURCE, now - timedelta(hours=48), *extra)['count'], 1)
                expanded = fetch(SOURCE, now - timedelta(hours=168), *extra)
                self.assertEqual(expanded['count'], 2)
                self.assertTrue(expanded['not_modified'])
                self.assertEqual(fetch(SOURCE, now - timedelta(hours=48), *extra)['count'], 1)

    def test_legacy_cache_forces_full_fetch_and_filters_304(self):
        now = datetime.now(timezone.utc)
        old = dict(title='Old', link='https://example.test/old', date=(now - timedelta(hours=72)).isoformat())
        for module, prefix, key in ((rss, 'rss', SOURCE['url']), (gh, 'github', 'https://api.github.com/repos/example/repo/releases')):
            fetch = module.fetch_feed_with_retry if module is rss else module.fetch_releases_with_retry
            extra = [] if module is rss else ['test']
            request_headers = []
            def network(req, **kwargs):
                request_headers.append(req.has_header('If-none-match'))
                raise HTTPError(key, 304, 'Not Modified', {}, None)
            with patch.object(module, '_' + prefix + '_cache', {key: dict(etag='legacy', ts=time.time(), articles=[old])}), patch.object(module, 'urlopen', side_effect=network):
                self.assertEqual(fetch(SOURCE, now - timedelta(hours=48), *extra)['count'], 0)
            self.assertEqual(request_headers, [False])

    def test_github_rate_limit_headers_and_body_not_generic_forbidden(self):
        for headers, body, limited in (({'X-RateLimit-Remaining': '0'}, b'', True), ({}, b'{"message":"You have exceeded a secondary rate limit"}', True), ({}, b'{"message":"Resource not accessible by integration"}', False)):
            error = HTTPError('https://api.github.com/', 403, 'Forbidden', headers, io.BytesIO(body))
            with self.subTest(headers=headers, body=body):
                self.assertEqual(gh._is_rate_limited(error), limited)

    def test_xfeedapi_requires_explicit_selection_and_its_own_key(self):
        with patch.dict(tw.os.environ, {"XFEEDAPI_API_KEY": "sample"}, clear=True):
            self.assertIsNone(tw.select_backend("auto"))
            self.assertIsInstance(tw.select_backend("xfeedapi"), tw.XFeedApiBackend)
        with patch.dict(tw.os.environ, {"TWITTERAPI_IO_KEY": "other"}, clear=True):
            self.assertIsNone(tw.select_backend("xfeedapi"))
            self.assertIs(type(tw.select_backend("auto")), tw.TwitterApiIoBackend)

    def test_xfeedapi_top_level_cursor_and_window(self):
        cutoff = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
        first = dict(id="1", text="News", createdAt="2026-12-06T09:00:00.001Z")
        boundary = dict(id="2", text="Update", createdAt="2026-12-06T10:00:00+02:00")
        old = dict(id="3", text="Older", createdAt="2026-12-06T07:59:59Z")
        pages = [
            dict(status="success", data=dict(tweets=[first], pin_tweet=old),
                 pagination_status="more", has_more=True, next_cursor="a+/ b="),
            dict(status="success", data=dict(tweets=[boundary, old]),
                 pagination_status="more", has_more=True, next_cursor="older"),
        ]
        requests = []

        def network(req, **kwargs):
            requests.append(req)
            return io.BytesIO(json.dumps(pages.pop(0)).encode())

        backend = tw.XFeedApiBackend("sample")
        with patch.object(tw, "urlopen", side_effect=network), patch.object(backend._limiter, "wait"):
            result = backend._fetch_user_tweets(SOURCE, cutoff)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([a["tweet_id"] for a in result["articles"]], ["1", "2"])
        self.assertEqual(len(requests), 2)
        for req in requests:
            url = urlsplit(req.full_url)
            self.assertEqual((url.scheme, url.netloc, url.path),
                             ("https", "api.xfeedapi.com", "/twitter/user/last_tweets"))
            self.assertEqual(req.get_header("X-api-key"), "sample")
            self.assertEqual(parse_qs(url.query)["userName"], ["example"])
            self.assertEqual(parse_qs(url.query)["includeReplies"], ["false"])
        self.assertEqual(parse_qs(urlsplit(requests[1].full_url).query)["cursor"], ["a+/ b="])

    def test_xfeedapi_continues_after_filtered_page(self):
        cutoff = datetime(2026, 12, 6, tzinfo=timezone.utc)
        repost = dict(id="1", text="Repost", isRetweet=True, createdAt="2026-12-06T09:00:00Z")
        post = dict(id="2", text="News", createdAt="2026-12-06T08:30:00Z")
        pages = [
            dict(status="success", data=dict(tweets=[repost]), pagination_status="more",
                 has_more=True, next_cursor="next"),
            dict(status="success", data=dict(tweets=[post]), pagination_status="exhausted",
                 has_more=False, next_cursor=""),
        ]
        backend = tw.XFeedApiBackend("sample")
        replies = [io.BytesIO(json.dumps(page).encode()) for page in pages]
        with patch.object(tw, "urlopen", side_effect=replies), patch.object(backend._limiter, "wait"):
            result = backend._fetch_user_tweets(SOURCE, cutoff)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([a["tweet_id"] for a in result["articles"]], ["2"])

    def test_xfeedapi_stall_keeps_articles_and_marks_partial(self):
        tweet = dict(id="1", text="News", createdAt="Sun Dec 06 08:00:00 +0000 2026")
        page = dict(status="success", data=dict(tweets=[tweet]), pagination_status="stalled",
                    has_next_page=False, next_cursor="")
        backend = tw.XFeedApiBackend("sample")
        with patch.object(tw, "urlopen", return_value=io.BytesIO(json.dumps(page).encode())) as fetch:
            result = backend._fetch_user_tweets(SOURCE, datetime(2026, 12, 6, tzinfo=timezone.utc))
        fetch.assert_called_once()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["truncated"])

    def test_twitter_raw_page_crossing_cutoff_finishes_window(self):
        now = datetime.now(timezone.utc)
        for crossing_page in (1, 2):
            calls = []
            def network(req, **kwargs):
                calls.append(req.full_url)
                page = 2 if 'cursor=' in req.full_url else 1
                ages = (1, 72) if page == crossing_page else (1, 2)
                tweets = [dict(id=f'{page}-{age}', text='News', createdAt=(now - timedelta(hours=age)).strftime('%a %b %d %H:%M:%S %z %Y')) for age in ages]
                return io.BytesIO(json.dumps(dict(data=dict(tweets=tweets, has_next_page=True, next_cursor='next'))).encode())
            backend = tw.TwitterApiIoBackend('test')
            with self.subTest(crossing_page=crossing_page), patch.object(tw, 'urlopen', side_effect=network), patch.object(backend._limiter, 'wait'):
                result = backend._fetch_user_tweets(SOURCE, now - timedelta(hours=48))
                self.assertEqual(result['status'], 'ok')
                self.assertFalse(result['truncated'])
                self.assertEqual(len(calls), crossing_page)
                self.assertTrue(all(datetime.fromisoformat(a['date']) >= now - timedelta(hours=48) for a in result['articles']))

    def test_capped_twitter_pagination_is_explicit_partial(self):
        now = datetime.now(timezone.utc)
        page = dict(data=dict(tweets=[dict(id='1', text='News', createdAt=now.strftime('%a %b %d %H:%M:%S %z %Y'))], has_next_page=True, next_cursor='next'))
        backend = tw.TwitterApiIoBackend('test')
        with patch.object(tw, 'urlopen', side_effect=lambda *a, **k: io.BytesIO(json.dumps(page).encode())), patch.object(backend._limiter, 'wait'):
            result = backend.fetch_all([SOURCE], now - timedelta(hours=48))[0]
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['truncated'])
        self.assertEqual(result['errors'], [])

    def test_github_only_actual_rate_limits_invoke_atom(self):
        for headers, limited in (({'X-RateLimit-Remaining': '0'}, True), ({}, False)):
            gh._github_cache = {}
            def fail(*a, **kw):
                raise HTTPError('https://api.github.com/', 403, 'Forbidden', headers, io.BytesIO(b'Forbidden'))
            with patch.object(gh, 'urlopen', side_effect=fail), patch.object(gh, 'fetch_releases_atom', return_value=dict(status='ok', count=1)) as atom, patch.object(gh.time, 'sleep'):
                result = gh.fetch_releases_with_retry(SOURCE, datetime.now(timezone.utc) - timedelta(hours=48), 'test')
                self.assertEqual(atom.call_count, int(limited))
                self.assertEqual(result['status'], 'ok' if limited else 'error')

    def test_twitter_page_two_failure_retains_first_page(self):
        now = datetime.now(timezone.utc)
        first = dict(data=dict(tweets=[dict(id='1', text='News', createdAt=now.strftime('%a %b %d %H:%M:%S %z %Y'))], has_next_page=True, next_cursor='page2'))
        calls = []
        def network(req, **kwargs):
            calls.append(req.full_url)
            if 'cursor=' in req.full_url:
                raise TimeoutError('page two offline')
            return io.BytesIO(json.dumps(first).encode())
        backend = tw.TwitterApiIoBackend('test')
        with patch.object(tw, 'urlopen', side_effect=network), patch.object(backend._limiter, 'wait'), patch.object(tw.time, 'sleep'):
            result = backend._fetch_user_tweets(SOURCE, now - timedelta(hours=48))
        self.assertEqual(result['count'], 1)
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['truncated'])
        self.assertTrue(result['errors'])
        self.assertEqual(len(calls), 1 + tw.RETRY_COUNT + 1)

if __name__ == '__main__':
    unittest.main()
