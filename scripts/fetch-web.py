#!/usr/bin/env python3
"""
Fetch web search results for tech digest topics.

Reads topics.json, performs web searches for each topic's search queries,
and outputs structured JSON with search results tagged by topics.

Usage:
    python3 fetch-web.py [--config CONFIG_DIR] [--freshness 48h] [--output FILE] [--verbose]

Note: This script can use Brave Search API if BRAVE_API_KEY is set, otherwise
it provides a JSON interface for agents to use web_search tool.
"""

import json
import re
import sys
import os
import argparse
import logging
import time
import tempfile
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple
from urllib.request import urlopen, Request
from urllib.error import HTTPError
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from safe_http import gunzip_limited, read_limited  # noqa: E402

TIMEOUT = 30
MAX_RESULTS_PER_QUERY = 5
RETRY_COUNT = 1
RETRY_DELAY = 2.0

# Brave Search API
BRAVE_API_BASE = "https://api.search.brave.com/res/v1/web/search"
TAVILY_API_BASE = "https://api.tavily.com/search"


def _brave_cache_path() -> Path:
    from config_loader import get_state_path
    return get_state_path("brave-rate-limit.json")


def _key_fingerprint(key: str) -> str:
    """Stable, non-secret cache id so reordering BRAVE_API_KEYS keeps state per key."""
    import hashlib
    return "key_" + hashlib.sha256(key.encode()).hexdigest()[:12]


def _save_brave_cache(cache: Dict[str, Any]) -> None:
    from config_loader import write_json_atomic
    try:
        write_json_atomic(_brave_cache_path(), cache)
    except OSError:
        pass


def setup_logging(verbose: bool) -> logging.Logger:
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    return logging.getLogger(__name__)


def get_brave_api_keys() -> List[str]:
    """Get Brave Search API keys from environment.
    
    Supports multiple keys via comma-separated BRAVE_API_KEYS (preferred)
    or BRAVE_API_KEY (single key fallback):
        export BRAVE_API_KEYS="key1,key2,key3"
        export BRAVE_API_KEY="key1"  # fallback for single key
    """
    raw = os.getenv('BRAVE_API_KEYS', '') or os.getenv('BRAVE_API_KEY', '')
    if not raw:
        return []
    return [k.strip() for k in raw.split(',') if k.strip()]



def _probe_brave_key(api_key: str) -> Dict[str, Any]:
    """Probe a single Brave API key. Returns {qps, workers, exhausted, error}."""
    try:
        params = urlencode({'q': 'test', 'count': 1})
        url = f"{BRAVE_API_BASE}?{params}"
        req = Request(url, headers={
            'Accept': 'application/json',
            'X-Subscription-Token': api_key,
            'User-Agent': 'TechDigest/2.0'
        })
        with urlopen(req, timeout=TIMEOUT) as resp:
            limit_header = resp.headers.get('x-ratelimit-limit', '1')
            remaining = resp.headers.get('x-ratelimit-remaining', '')
            per_second = int(limit_header.split(',')[0].strip())
            resp.read()

        exhausted = False
        if remaining.isdigit() and int(remaining) == 0:
            exhausted = True

        workers = min(per_second // 2, 5) if per_second >= 10 else 1
        return {'qps': per_second, 'workers': workers, 'exhausted': exhausted, 'error': None}
    except HTTPError as e:
        if e.code == 429:
            return {'qps': 1, 'workers': 1, 'exhausted': True, 'error': '429 rate limited'}
        return {'qps': 1, 'workers': 1, 'exhausted': False, 'error': f'HTTP {e.code}'}
    except Exception as e:
        return {'qps': 1, 'workers': 1, 'exhausted': False, 'error': str(e)}


def select_brave_key_and_limits(keys: List[str]) -> Tuple[Optional[str], int, int]:
    """Select the best available Brave API key and detect rate limits.
    
    Tries each key in order. Skips exhausted keys (cached for 24h).
    Returns (api_key, max_qps, max_workers) or (None, 0, 0) if all exhausted.
    """
    if not keys:
        return None, 0, 0

    # Override via env var
    brave_plan = os.getenv('BRAVE_PLAN', '').lower()
    plan_qps = None
    if brave_plan == 'free':
        plan_qps, plan_workers = 1, 1
    elif brave_plan == 'pro':
        plan_qps, plan_workers = 15, 5

    # Load cache
    cache = {}
    try:
        with open(_brave_cache_path(), 'r') as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass

    now = time.time()
    key_cache = cache.get('keys', {})

    for key in keys:
        key_id = _key_fingerprint(key)  # Don't log actual keys
        cached = key_cache.get(key_id, {})
        cache_age = now - cached.get('ts', 0)

        # Use cache if fresh (24h)
        if cache_age < 86400 and cached.get('exhausted'):
            logging.debug(f"Brave {key_id}: exhausted (cached), skipping")
            continue

        if plan_qps is not None:
            logging.info(f"Using Brave {key_id} with BRAVE_PLAN={brave_plan} override: {plan_qps} QPS")
            return key, plan_qps, plan_workers

        if cache_age < 86400 and 'qps' in cached and not cached.get('exhausted'):
            qps = cached['qps']
            workers = cached['workers']
            logging.info(f"Using Brave {key_id} (cached): {qps} QPS, {workers} workers")
            return key, qps, workers

        # Probe
        result = _probe_brave_key(key)
        key_cache[key_id] = {'ts': now, **result}

        if result['exhausted']:
            logging.warning(f"Brave {key_id}: exhausted ({result.get('error', 'quota reached')}), trying next")
            continue

        if result['error']:
            logging.warning(f"Brave {key_id}: probe error ({result['error']}), trying next")
            continue

        logging.info(f"Using Brave {key_id}: {result['qps']} QPS, {result['workers']} workers")
        # Save cache
        cache['keys'] = key_cache
        _save_brave_cache(cache)
        return key, result['qps'], result['workers']

    # All keys exhausted
    logging.warning("All Brave API keys exhausted or errored")
    # Save cache
    cache['keys'] = key_cache
    _save_brave_cache(cache)
    return None, 0, 0



def _parse_page_age(value: Any) -> str:
    """Return an ISO-8601 UTC timestamp from Brave's ``page_age``, or ''."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _brave_search_single(query: str, api_key: str, freshness: Optional[str] = None) -> Dict[str, Any]:
    """Perform a single Brave Search API call with one key."""
    params = {
        'q': query,
        'count': MAX_RESULTS_PER_QUERY,
        'search_lang': 'en',
        'country': 'ALL',
        'safesearch': 'moderate',
        'text_decorations': 'false'
    }
    
    if freshness:
        params['freshness'] = freshness
    
    url = f"{BRAVE_API_BASE}?{urlencode(params)}"
    headers = {
        'Accept': 'application/json',
        'X-Subscription-Token': api_key,
        'User-Agent': 'TechDigest/2.0'
    }
    
    req = Request(url, headers=headers)
    with urlopen(req, timeout=TIMEOUT) as resp:
        raw = read_limited(resp)
        # Handle gzip if server sends it anyway
        if raw[:2] == b'\x1f\x8b':
            raw = gunzip_limited(raw)
        data = json.loads(raw.decode())
        
    results = []
    fetched_at = datetime.now(timezone.utc).isoformat()
    if 'web' in data and 'results' in data['web']:
        for result in data['web']['results']:
            results.append({
                'title': result.get('title', ''),
                'link': result.get('url', ''),
                'snippet': result.get('description', ''),
                # Only a provider-supplied publication time counts as `date`;
                # stamping fetch time here gave every result a recency bonus.
                'date': _parse_page_age(result.get('page_age')),
                'fetched_at': fetched_at,
            })
            
    return {
        'status': 'ok',
        'query': query,
        'results': results,
        'total': len(results)
    }


# Module-level fallback keys list, set during main()
_brave_fallback_keys: List[str] = []


def search_brave(query: str, api_key: str, freshness: Optional[str] = None) -> Dict[str, Any]:
    """Perform search using Brave Search API with key rotation on error.
    
    Tries the primary key first. On error (429, network, etc.), rotates
    through _brave_fallback_keys until one succeeds or all fail.
    """
    keys_to_try = [api_key] + [k for k in _brave_fallback_keys if k != api_key]
    
    last_error = None
    for i, key in enumerate(keys_to_try):
        try:
            return _brave_search_single(query, key, freshness)
        except HTTPError as e:
            last_error = f"HTTP {e.code}: {e.reason}"
            if e.code == 429:
                logging.warning(f"Brave key #{i} rate limited for query '{query[:50]}', trying next key")
            else:
                logging.warning(f"Brave key #{i} error ({last_error}) for query '{query[:50]}', trying next key")
        except Exception as e:
            last_error = str(e)[:100]
            logging.warning(f"Brave key #{i} failed ({last_error}) for query '{query[:50]}', trying next key")
    
    return {
        'status': 'error',
        'query': query,
        'error': last_error or 'all keys failed',
        'results': [],
        'total': 0
    }


def filter_content(text: str, must_include: List[str], exclude: List[str]) -> bool:
    """Check if content matches inclusion/exclusion criteria."""
    text_lower = text.lower()

    # Check must_include (any match)
    if must_include:
        has_required = any(keyword.lower() in text_lower for keyword in must_include)
        if not has_required:
            return False

    # Check exclude (any match disqualifies)
    if exclude:
        has_excluded = any(keyword.lower() in text_lower for keyword in exclude)
        if has_excluded:
            return False
            
    return True


def _before_cutoff(result: Dict[str, Any], cutoff: Optional[datetime]) -> bool:
    """True when a provider-dated result is older than the exact requested window.

    Brave's ranges have day granularity; undated results are kept."""
    if cutoff is None or not result.get('date'):
        return False
    try:
        return datetime.fromisoformat(result['date']) < cutoff
    except ValueError:
        return False


def search_topic_brave(topic: Dict[str, Any], api_key: str, freshness: Optional[str] = None,
                       max_workers: int = 1, delay: float = 0.5,
                       cutoff: Optional[datetime] = None) -> Dict[str, Any]:
    """Search all queries for a topic using Brave API.
    
    Args:
        max_workers: Number of parallel search threads (1 = sequential)
        delay: Delay between requests in sequential mode (ignored when parallel)
    """
    topic_id = topic["id"]
    queries = topic["search"]["queries"]
    must_include = topic["search"].get("must_include", [])
    exclude = topic["search"].get("exclude", [])
    
    all_results = []
    query_stats = []
    
    if max_workers > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(search_brave, q, api_key, freshness): q for q in queries}
            for future in as_completed(futures):
                search_result = future.result()
                query_stats.append({
                    'query': search_result['query'],
                    'status': search_result['status'],
                    'count': search_result['total']
                })
                if search_result['status'] == 'ok':
                    for result in search_result['results']:
                        combined_text = f"{result['title']} {result['snippet']}"
                        if filter_content(combined_text, must_include, exclude) and not _before_cutoff(result, cutoff):
                            result['topics'] = [topic_id]
                            all_results.append(result)
    else:
        for query in queries:
            search_result = search_brave(query, api_key, freshness)
            query_stats.append({
                'query': query,
                'status': search_result['status'],
                'count': search_result['total']
            })
            if search_result['status'] == 'ok':
                for result in search_result['results']:
                    combined_text = f"{result['title']} {result['snippet']}"
                    if filter_content(combined_text, must_include, exclude) and not _before_cutoff(result, cutoff):
                        result['topics'] = [topic_id]
                        all_results.append(result)
            time.sleep(delay)
    
    return {
        'topic_id': topic_id,
        'status': ('error' if not any(q['status'] == 'ok' for q in query_stats) else
                   'partial' if any(q['status'] != 'ok' for q in query_stats) else 'ok'),
        'queries_executed': len(queries),
        'queries_ok': sum(1 for q in query_stats if q['status'] == 'ok'),
        'query_stats': query_stats,
        'count': len(all_results),
        'articles': all_results
    }



def get_tavily_api_key() -> Optional[str]:
    """Get Tavily API key from environment."""
    return os.getenv('TAVILY_API_KEY', '').strip() or None


def search_tavily(query: str, api_key: str, topic: str = "general",
                  max_results: int = 10, search_depth: str = "basic",
                  days: Optional[int] = None) -> Dict[str, Any]:
    """Perform search using Tavily Search API.
    
    Args:
        topic: 'general' or 'news' (news for real-time updates)
        days: Limit results to the last N days (None = no limit)
    """
    payload = {
        "api_key": api_key,
        "query": query,
        "search_depth": search_depth,
        "topic": topic,
        "max_results": max_results,
        "include_answer": False,
    }
    if days is not None:
        payload["days"] = days

    try:
        data = json.dumps(payload).encode()
        req = Request(TAVILY_API_BASE, data=data, headers={
            "Content-Type": "application/json",
            "User-Agent": "TechDigest/3.0"
        }, method="POST")
        with urlopen(req, timeout=TIMEOUT) as resp:
            result = json.loads(resp.read().decode())

        articles = []
        for r in result.get("results", []):
            articles.append({
                "title": r.get("title", ""),
                "link": r.get("url", ""),
                "snippet": r.get("content", "")[:300],
                "date": r.get("published_date", ""),
                "source": "tavily",
            })

        return {
            "query": query,
            "status": "ok",
            "total": len(articles),
            "results": articles,
        }
    except HTTPError as e:
        logging.warning(f"Tavily search error for '{query}': HTTP {e.code}")
        return {"query": query, "status": "error", "total": 0, "results": [], "error": f"HTTP {e.code}"}
    except Exception as e:
        logging.warning(f"Tavily search error for '{query}': {e}")
        return {"query": query, "status": "error", "total": 0, "results": [], "error": str(e)}


def search_topic_tavily(topic: Dict[str, Any], api_key: str, days: Optional[int] = None) -> Dict[str, Any]:
    """Search all queries for a topic using Tavily API."""
    topic_id = topic["id"]
    queries = topic["search"]["queries"]
    must_include = topic["search"].get("must_include", [])
    exclude = topic["search"].get("exclude", [])

    all_results = []
    query_stats = []

    for query in queries:
        search_result = search_tavily(query, api_key, topic="news", days=days)
        query_stats.append({
            "query": search_result["query"],
            "status": search_result["status"],
            "count": search_result["total"],
        })
        if search_result["status"] == "ok":
            for result in search_result["results"]:
                combined_text = f"{result['title']} {result['snippet']}"
                if filter_content(combined_text, must_include, exclude):
                    result["topics"] = [topic_id]
                    all_results.append(result)

    ok_count = sum(1 for s in query_stats if s["status"] == "ok")
    return {
        "topic_id": topic_id,
        "status": "error" if not ok_count else "partial" if ok_count < len(queries) else "ok",
        "queries": len(queries),
        "queries_ok": ok_count,
        "count": len(all_results),
        "articles": all_results,
        "query_details": query_stats,
    }


def generate_search_interface(topic: Dict[str, Any]) -> Dict[str, Any]:
    """Generate JSON interface for agent web search."""
    topic_id = topic["id"]
    queries = topic["search"]["queries"]
    must_include = topic["search"].get("must_include", [])
    exclude = topic["search"].get("exclude", [])
    
    return {
        'topic_id': topic_id,
        'status': 'interface',
        'search_required': True,
        'queries': queries,
        'filters': {
            'must_include': must_include,
            'exclude': exclude
        },
        'instructions': [
            "Use web_search tool for each query in 'queries' list",
            "Filter results using 'filters.must_include' and 'filters.exclude'",
            f"Tag matching articles with topic: '{topic_id}'",
            f"Expected max results per query: {MAX_RESULTS_PER_QUERY}"
        ],
        'count': 0,
        'articles': []
    }


def load_topics(defaults_dir: Path, config_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Load topics from configuration with overlay support."""
    try:
        from config_loader import load_merged_topics
    except ImportError:
        # Fallback for relative import
        import sys
        sys.path.append(str(Path(__file__).parent))
        from config_loader import load_merged_topics
    
    # Load merged topics from defaults + optional user overlay
    topics = load_merged_topics(defaults_dir, config_dir)
    logging.info(f"Loaded {len(topics)} topics for web search")
    return topics


_NATIVE_FRESHNESS_HOURS = {"pd": 24, "pw": 168, "pm": 720, "py": 8760}
_UNIT_HOURS = {"h": 1, "d": 24, "w": 168, "m": 720, "y": 8760}


def parse_freshness_hours(value: str) -> Optional[int]:
    """Parse pd/pw/pm/py, 24h, 2d, 1w, 1m or 1y into hours; None if invalid."""
    text = (value or "").strip().lower()
    if text in _NATIVE_FRESHNESS_HOURS:
        return _NATIVE_FRESHNESS_HOURS[text]
    match = re.fullmatch(r"(\d+)\s*([hdwmy])?", text)
    if not match or int(match.group(1)) <= 0:
        return None
    return int(match.group(1)) * _UNIT_HOURS[match.group(2) or "h"]


def brave_freshness_param(value: str, now: Optional[datetime] = None) -> str:
    """Map a freshness value to Brave's parameter without widening the window.

    Native pd/pw/pm/py pass through; other windows use Brave's explicit
    ``YYYY-MM-DDtoYYYY-MM-DD`` range (day granularity) instead of rounding
    48h up to a whole week.
    """
    text = (value or "").strip().lower()
    if text in _NATIVE_FRESHNESS_HOURS:
        return text
    hours = parse_freshness_hours(text)
    if hours is None:
        logging.warning(f"Unrecognized freshness format '{value}', defaulting to 48h")
        hours = 48
    # Brave's pm is 31 days, so only pd/pw/py are exact equivalents.
    for native in ("pd", "pw", "py"):
        if hours == _NATIVE_FRESHNESS_HOURS[native]:
            return native
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(hours=hours)).date().isoformat()
    return f"{start}to{now.date().isoformat()}"


def tavily_days_param(value: str) -> int:
    """Map a freshness value to Tavily's whole-day ``days`` parameter."""
    hours = parse_freshness_hours(value)
    if hours is None:
        logging.warning(f"Unrecognized freshness format '{value}', defaulting to 48h")
        hours = 48
    return max(1, -(-hours // 24))


def collection_status(results):
    if not results:
        return "skipped"
    if not any(r["status"] in ("ok", "partial") for r in results):
        return "error"
    if any(r["status"] != "ok" for r in results):
        return "partial"
    return "ok" if any(r.get("count", 0) for r in results) else "empty"


def main():
    """Main web search function."""
    parser = argparse.ArgumentParser(
        description="Perform web searches for tech digest topics. "
                   "Can use Brave Search API (BRAVE_API_KEY) or generate interface for agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # With Brave API
    export BRAVE_API_KEY="your_key_here"
    python3 fetch-web.py --defaults config/defaults --config workspace/config --freshness 24h
    
    # Without API (generates interface)
    python3 fetch-web.py --config workspace/config --output web-search-interface.json  # backward compatibility
        """
    )
    
    parser.add_argument(
        "--defaults",
        type=Path,
        default=Path("config/defaults"),
        help="Default configuration directory with skill defaults (default: config/defaults)"
    )
    
    parser.add_argument(
        "--config",
        type=Path,
        help="User configuration directory for overlays (optional)"
    )
    
    parser.add_argument(
        "--freshness",
        default="48h",
        help="Search freshness: 24h, 48h, 1w, 1m (default: 48h)"
    )
    
    parser.add_argument(
        "--output", "-o",
        type=Path,
        help="Output JSON path (default: auto-generated temp file)"
    )
    
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging"
    )
    
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force re-fetch even if cached output exists"
    )
    
    args = parser.parse_args()
    logger = setup_logging(args.verbose)
    

    # Auto-generate unique output path if not specified
    if not args.output:
        fd, temp_path = tempfile.mkstemp(prefix="tech-news-digest-web-", suffix=".json")
        os.close(fd)
        args.output = Path(temp_path)
    
    try:
        # Backward compatibility: if only --config provided, use old behavior
        if args.config and args.defaults == Path("config/defaults") and not args.defaults.exists():
            logger.debug("Backward compatibility mode: using --config as sole source")
            topics = load_topics(args.config, None)
        else:
            topics = load_topics(args.defaults, args.config)
        
        if not topics:
            logger.warning("No topics found")
            return 1
            
        # Backend selection: WEB_SEARCH_BACKEND env or auto-detect
        web_backend = os.getenv('WEB_SEARCH_BACKEND', 'auto').lower()
        tavily_key = get_tavily_api_key()
        brave_keys = get_brave_api_keys()
        
        use_tavily = False
        use_brave = False
        api_key = None
        max_qps = 1
        max_workers = 1
        
        if web_backend == 'tavily' and tavily_key:
            use_tavily = True
        elif web_backend == 'brave' and brave_keys:
            api_key, max_qps, max_workers = select_brave_key_and_limits(brave_keys)
            use_brave = bool(api_key)
        elif web_backend == 'auto':
            if tavily_key:
                use_tavily = True
            elif brave_keys:
                api_key, max_qps, max_workers = select_brave_key_and_limits(brave_keys)
                use_brave = bool(api_key)
        
        if use_tavily:
            logger.info(f"Using Tavily Search API for {len(topics)} topics")
            
            tavily_days = tavily_days_param(args.freshness)

            results = []
            for topic in topics:
                if not topic.get("search", {}).get("queries"):
                    logger.debug(f"Topic {topic['id']} has no search queries, skipping")
                    continue
                logger.debug(f"Searching topic: {topic['id']}")
                result = search_topic_tavily(topic, tavily_key, days=tavily_days)
                results.append(result)
            
            total_articles = sum(r.get("count", 0) for r in results)
            ok_topics = sum(1 for r in results if r["status"] == "ok")
            
            output = {
                "generated": datetime.now(timezone.utc).isoformat(),
                "source_type": "web",
                "defaults_dir": str(args.defaults),
                "config_dir": str(args.config) if args.config else None,
                "freshness": args.freshness,
                "api_used": "tavily",
                "status": collection_status(results),
                "topics_total": len(topics),
                "topics_ok": ok_topics,
                "total_articles": total_articles,
                "topics": results,
            }
            
            with open(args.output, 'w', encoding='utf-8') as f:
                json.dump(output, f, indent=2, ensure_ascii=False)
            
            logger.info(f"\u2705 Done: {ok_topics}/{len(topics)} topics ok, {total_articles} articles → {args.output}")
            return 1 if output["status"] == "error" else 0
        
        elif use_brave:
            # Set fallback keys for rotation on search errors
            global _brave_fallback_keys
            _brave_fallback_keys = brave_keys
            logger.info(f"Using Brave Search API for {len(topics)} topics ({len(brave_keys)} key(s) configured)")
            
            delay = 1.0 / max_qps if max_workers == 1 else 0
            
            brave_freshness = brave_freshness_param(args.freshness)
            window_hours = parse_freshness_hours(args.freshness) or 48
            brave_cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
            
            results = []
            for topic in topics:
                if not topic.get("search", {}).get("queries"):
                    logger.debug(f"Topic {topic['id']} has no search queries, skipping")
                    continue
                    
                logger.debug(f"Searching topic: {topic['id']}")
                result = search_topic_brave(topic, api_key, brave_freshness,
                                           max_workers=max_workers, delay=delay, cutoff=brave_cutoff)
                results.append(result)
            
            total_articles = sum(r.get("count", 0) for r in results)
            ok_topics = sum(1 for r in results if r["status"] == "ok")
            
            output = {
                "generated": datetime.now(timezone.utc).isoformat(),
                "source_type": "web",
                "defaults_dir": str(args.defaults),
                "config_dir": str(args.config) if args.config else None,
                "freshness": args.freshness,
                "api_used": "brave",
                "status": collection_status(results),
                "topics_total": len(results),
                "topics_ok": ok_topics,
                "total_articles": total_articles,
                "topics": results
            }
            
            logger.info(f"✅ Searched {ok_topics}/{len(results)} topics, "
                       f"{total_articles} articles found")
            
        else:
            logger.info("No BRAVE_API_KEY found, generating search interface for agents")
            
            results = []
            for topic in topics:
                if not topic.get("search", {}).get("queries"):
                    continue
                result = generate_search_interface(topic)
                results.append(result)
            
            output = {
                "generated": datetime.now(timezone.utc).isoformat(),
                "source_type": "web",
                "defaults_dir": str(args.defaults),
                "config_dir": str(args.config) if args.config else None,
                "freshness": args.freshness,
                "api_used": "interface",
                "status": "error" if brave_keys or tavily_key else "skipped",
                "skipped_reason": "Search backend unavailable; interface only, no collection performed",
                "topics_total": len(results),
                "topics_ok": 0,  # Requires manual execution
                "total_articles": 0,
                "topics": results,
                "agent_instructions": [
                    "This file contains search interface for web_search tool",
                    "For each topic, execute the queries using web_search",
                    "Apply the filters (must_include/exclude) to results",
                    "Tag matching articles with the topic_id",
                    "Update this file with results for merge-sources.py"
                ]
            }
            
            logger.info(f"✅ Generated search interface for {len(results)} topics")

        # Write output
        json_str = json.dumps(output, ensure_ascii=False, indent=2)
        with open(args.output, "w", encoding='utf-8') as f:
            f.write(json_str)

        logger.info(f"Output written to: {args.output}")
        return 1 if output["status"] == "error" else 0
        
    except Exception as e:
        logger.error(f"💥 Web search failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())