"""Offline regressions for enrichment observability and real Tavily health input."""
import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), SCRIPTS / (name + '.py'))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class ReviewFollowupTests(unittest.TestCase):
    def test_requested_enrichment_degrades_honestly_and_preserves_merge(self):
        pipeline = load('run-pipeline')
        for status in ('error', 'timeout', 'partial', 'ok', 'skipped'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as root:
                root = Path(root)
                output = root / 'merged.json'
                def run(name, script, args, destination, *pos, **kw):
                    payload = dict(status='ok', generated=datetime.now(timezone.utc).isoformat(), total_articles=1)
                    if name == 'Merge': payload['marker'] = 'usable merge'
                    if name == 'Enrich': payload['marker'] = 'enriched' if status in ('ok', 'partial') else 'broken'
                    destination.write_text(json.dumps(payload))
                    return dict(name=name, status=status if name == 'Enrich' else 'ok', count=1, elapsed_s=0, stderr_tail=['offline'] if status == 'error' else [])
                argv = ['pipeline', '--only', 'rss', '--enrich', '--reuse-dir', str(root / 'run'), '--output', str(output)]
                with patch.object(sys, 'argv', argv), patch.object(pipeline, 'run_step', side_effect=run):
                    # Optional enrichment degradation is nonfatal: merged data is usable.
                    self.assertEqual(pipeline.main(), 0)
                meta = json.loads(output.with_suffix('.meta.json').read_text())
                self.assertEqual(meta['status'], 'partial' if status != 'ok' else 'ok')
                self.assertEqual(meta['enrich']['status'], status)
                self.assertEqual(json.loads(output.read_text())['marker'], 'enriched' if status in ('ok', 'partial') else 'usable merge')

    def test_actual_tavily_topic_results_survive_health_file_loader(self):
        web, health = load('fetch-web'), load('source-health')
        results = []
        for topic_id in ('production', 'streaming'):
            topic = dict(id=topic_id, search=dict(queries=['film query']))
            query = dict(query='film query', status='ok', total=1, results=[dict(title='Film production', snippet='Streaming film', link='https://example.com/film')])
            with patch.object(web, 'search_tavily', return_value=query):
                results.append(web.search_topic_tavily(topic, 'offline-key'))
        self.assertEqual([r['topic_id'] for r in results], ['production', 'streaming'])
        # Include Brave's real topic_id shape to preserve both backend contracts.
        results.append(dict(topic_id='awards', status='partial', articles=[]))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'web.json'
            path.write_text(json.dumps(dict(api_used='tavily', topics=results)))
            sources = health.load_source_file_flexible(path)
        self.assertEqual([s['source_id'] for s in sources], ['web-production', 'web-streaming', 'web-awards'])
        self.assertEqual([s['name'] for s in sources], ['Web: production', 'Web: streaming', 'Web: awards'])
        state = {}
        health.update_health(state, sources, datetime.now(timezone.utc).timestamp())
        self.assertEqual(len(state), 3)
