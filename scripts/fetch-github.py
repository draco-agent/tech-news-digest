#!/usr/bin/env python3
"""
Fetch GitHub releases from unified sources configuration.

Reads sources.json, filters GitHub sources, fetches releases in parallel with retry
mechanism, and outputs structured JSON with releases tagged by topics.

Usage:
    python3 fetch-github.py [--config CONFIG_DIR] [--hours 48] [--output FILE] [--verbose]
"""

import json
import re
import sys
import os
import argparse
import logging
import time
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import urlopen, Request
from urllib.error import HTTPError
from urllib.parse import quote
from pathlib import Path
from typing import Dict, List, Any, Optional

TIMEOUT = 30
MAX_WORKERS = 10
MAX_RELEASES_PER_REPO = 20
RETRY_COUNT = 2
RETRY_DELAY = 2.0  # seconds
GITHUB_CACHE_TTL_HOURS = 24

ATOM_NS = "{http://www.w3.org/2005/Atom}"

# releases.atom lists every tag, not just published releases. Repos with tag-based
# CI (pytorch pushes `trunk/<sha>` and `viable/strict/<epoch>` on every merge) would
# otherwise flood the digest with hundreds of non-release entries.
VERSION_TAG_RE = re.compile(r"\d+\.\d+")
ATOM_ID_PREFIX_RE = re.compile(r"^tag:github\.com,\d+:Repository/\d+/")


def _github_cache_path() -> str:
    """Cache lives outside /tmp so conditional requests survive reboots."""
    try:
        from config_loader import get_state_path
    except ImportError:
        sys.path.append(str(Path(__file__).resolve().parent))
        from config_loader import get_state_path
    return str(get_state_path("github-cache.json"))


def _b64url(data: bytes) -> str:
    """Base64url encode without padding."""
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _generate_github_app_token(app_id: str, install_id: str, key_file: str) -> str:
    """Generate a GitHub App installation token using JWT (RS256 via openssl).
    
    No external scripts or pip dependencies required — uses openssl CLI for RSA signing.
    Returns the token string, or empty string on failure.
    """
    import subprocess as _sp

    # Build JWT
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({"iat": now - 60, "exp": now + 600, "iss": app_id}).encode())
    signing_input = f"{header}.{payload}"

    # Sign with openssl (avoids needing PyJWT/cryptography). openssl reads the
    # key file in place, so no extra copy of the private key is written to disk.
    result = _sp.run(
        ['openssl', 'dgst', '-sha256', '-sign', str(key_file)],
        input=signing_input.encode(), capture_output=True, timeout=10,
    )
    if result.returncode != 0:
        logging.debug(f"openssl sign failed: {result.stderr.decode()}")
        return ""
    signature = _b64url(result.stdout)

    jwt = f"{signing_input}.{signature}"

    # Exchange JWT for installation token
    req = Request(
        f"https://api.github.com/app/installations/{install_id}/access_tokens",
        method='POST',
        headers={
            'Authorization': f'Bearer {jwt}',
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'tech-news-digest',
        },
    )
    with urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    return data.get("token", "")


def setup_logging(verbose: bool) -> logging.Logger:
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    return logging.getLogger(__name__)


def strip_markdown(text: str) -> str:
    """Strip basic markdown formatting from text."""
    if not text:
        return ""
    
    # Remove links [text](url) -> text
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    # Remove bold/italic **text** or *text* -> text
    text = re.sub(r'\*+([^*]+)\*+', r'\1', text)
    # Remove headers ### -> 
    text = re.sub(r'^#+\s*', '', text, flags=re.MULTILINE)
    # Remove code blocks ```
    text = re.sub(r'```[^`]*```', '', text, flags=re.DOTALL)
    # Remove inline code `text` -> text
    text = re.sub(r'`([^`]+)`', r'\1', text)
    
    return text.strip()


def truncate_summary(text: str, max_chars: int = 200) -> str:
    """Truncate text to specified length with ellipsis."""
    if not text:
        return ""
    
    # Strip markdown first
    clean_text = strip_markdown(text)
    
    # Remove extra whitespace
    clean_text = re.sub(r'\s+', ' ', clean_text).strip()
    
    if len(clean_text) <= max_chars:
        return clean_text
    
    # Find last space before limit
    truncated = clean_text[:max_chars]
    last_space = truncated.rfind(' ')
    
    if last_space > max_chars * 0.8:  # Don't cut too much
        truncated = truncated[:last_space]
    
    return truncated + "..."


def resolve_github_token() -> Optional[str]:
    """Resolve GitHub token from multiple sources, in priority order:
    
    1. $GITHUB_TOKEN env var (PAT or pre-generated App token)
    2. GitHub App installation token (auto-generated from App credentials)
    3. `gh auth token` CLI fallback
    4. None (unauthenticated, 60 req/hr)
    """
    # 1. Environment variable (PAT or externally-set App token)
    token = os.environ.get("GITHUB_TOKEN")
    logging.info(f"🔍 GITHUB_TOKEN: {'set' if token else 'not set'}")
    if token:
        if token.startswith("ghp_"):
            logging.info("🔑 Using GitHub PAT (5000 req/hr)")
        elif token.startswith("ghs_"):
            logging.info("🔑 Using GitHub App installation token (5000 req/hr)")
        else:
            logging.info("🔑 Using GitHub token (5000 req/hr)")
        return token
    
    # 2. GitHub App auto-generation (requires GH_APP_ID, GH_APP_INSTALL_ID, GH_APP_KEY_FILE env vars)
    #    Generates a short-lived installation token using JWT + GitHub API. No external scripts needed.
    app_id = os.environ.get("GH_APP_ID")
    install_id = os.environ.get("GH_APP_INSTALL_ID")
    key_file = os.environ.get("GH_APP_KEY_FILE")
    logging.info(f"🔍 GH_APP_ID: {'set' if app_id else 'not set'}")
    logging.info(f"🔍 GH_APP_INSTALL_ID: {'set' if install_id else 'not set'}")
    logging.info(f"🔍 GH_APP_KEY_FILE: {'set' if key_file else 'not set'}{' (file exists)' if key_file and os.path.exists(key_file) else ' (file missing)' if key_file else ''}")
    
    if app_id and install_id and key_file and os.path.exists(key_file):
        try:
            token = _generate_github_app_token(app_id, install_id, key_file)
            if token:
                logging.info("🔑 GitHub App token auto-generated (5000 req/hr)")
                return token
        except Exception as e:
            logging.debug(f"GitHub App token generation failed: {e}")
    
    # 3. gh CLI fallback
    logging.info("🔍 Trying gh CLI fallback...")
    try:
        import subprocess
        result = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=5
        )
        token = result.stdout.strip()
        if token and result.returncode == 0:
            logging.info("🔑 Using gh CLI token (5000 req/hr)")
            return token
        else:
            logging.info(f"🔍 gh auth token: exit={result.returncode}, output={'set' if token else 'empty'}")
    except Exception as e:
        logging.info(f"🔍 gh CLI not available: {e}")
    
    # 4. Unauthenticated — releases are fetched via releases.atom instead, which
    #    has no quota but omits release bodies' finer detail.
    logging.info("ℹ️ No GitHub token found — using releases.atom (no quota, slightly coarser summaries)")
    logging.info("  Set $GITHUB_TOKEN or GitHub App credentials for richer release notes")
    return None


def parse_github_date(date_str: str) -> Optional[datetime]:
    """Parse GitHub ISO date string."""
    try:
        return datetime.fromisoformat(date_str.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return None


def get_repo_name(repo: str) -> str:
    """Extract repository name from owner/repo format."""
    return repo.split('/')[-1] if '/' in repo else repo


def _load_github_cache() -> Dict[str, Any]:
    """Load GitHub ETag/Last-Modified cache."""
    try:
        with open(_github_cache_path(), 'r') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_github_cache(cache: Dict[str, Any]) -> None:
    """Save GitHub ETag/Last-Modified cache."""
    try:
        try:
            from config_loader import write_json_atomic
        except ImportError:
            sys.path.append(str(Path(__file__).resolve().parent))
            from config_loader import write_json_atomic
        write_json_atomic(_github_cache_path(), cache)
    except Exception as e:
        logging.warning(f"Failed to save GitHub cache: {e}")


_github_cache: Optional[Dict[str, Any]] = None
_github_cache_dirty = False
# Releases are fetched from a thread pool; guard the shared cache like fetch-rss.
_github_cache_lock = threading.RLock()


def _get_github_cache(no_cache: bool = False) -> Dict[str, Any]:
    global _github_cache
    with _github_cache_lock:
        if _github_cache is None:
            _github_cache = {} if no_cache else _load_github_cache()
        return _github_cache


def _flush_github_cache() -> None:
    global _github_cache_dirty
    with _github_cache_lock:
        if _github_cache_dirty and _github_cache is not None:
            _save_github_cache(_github_cache)
            _github_cache_dirty = False


def _html_to_text(html: str) -> str:
    """Crude HTML → text for Atom release bodies."""
    import html as _html
    text = re.sub(r'(?is)<(script|style).*?</\1>', ' ', html)
    text = re.sub(r'(?i)<li[^>]*>', ' • ', text)
    text = re.sub(r'(?i)<(br|/p|/h\d|/li)[^>]*>', ' ', text)
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'\s+', ' ', _html.unescape(text)).strip()


def atom_entry_tag(entry_id: str, link: str) -> str:
    """Recover the raw tag name from an Atom entry.

    The `<id>` carries it verbatim (`tag:github.com,2008:Repository/<id>/<tag>`),
    which is safer than the `<title>` — GitHub prefixes the title with the release
    name when one exists, and drops the tag entirely for named releases.
    """
    if entry_id:
        stripped = ATOM_ID_PREFIX_RE.sub("", entry_id.strip())
        if stripped and stripped != entry_id.strip():
            return stripped
    marker = "/releases/tag/"
    if marker in link:
        from urllib.parse import unquote
        return unquote(link.split(marker, 1)[1])
    return ""


def is_release_tag(tag: str) -> bool:
    """Keep version tags (`v2.13.0`, `v6.19-rc4`, `core==0.3.1`), drop CI tags.

    A published version always carries a `<major>.<minor>` pair; CI tags name a
    commit SHA (`trunk/41645f27…`) or an epoch (`viable/strict/1786490942`) and
    never do, so that single test separates them without a per-repo blocklist.
    """
    return bool(tag) and bool(VERSION_TAG_RE.search(tag))


def fetch_releases_atom(source: Dict[str, Any], cutoff: datetime) -> Dict[str, Any]:
    """Fetch releases from `github.com/<repo>/releases.atom`.

    The Atom endpoint needs no authentication and does not consume the REST API
    quota, so it is used whenever no token is available — otherwise 29 repos
    exhaust the 60 req/hr unauthenticated limit and the whole layer returns zero.
    It also surfaces tags for repos that publish tags but no GitHub Releases
    (e.g. torvalds/linux), which the REST /releases endpoint reports as empty.
    """
    import xml.etree.ElementTree as ET

    source_id = source["id"]
    name = source["name"]
    repo = source["repo"]
    repo_name = get_repo_name(repo)
    url = f"https://github.com/{repo}/releases.atom"

    base = {
        "source_id": source_id,
        "source_type": "github",
        "name": name,
        "repo": repo,
        "priority": source["priority"],
        "topics": source["topics"],
        "via": "atom",
    }

    for attempt in range(RETRY_COUNT + 1):
        try:
            req = Request(url, headers={"User-Agent": "TechDigest/2.0",
                                        "Accept": "application/atom+xml"})
            with urlopen(req, timeout=TIMEOUT) as resp:
                root = ET.fromstring(resp.read())

            articles = []
            skipped_tags = 0
            # Filter before capping: a repo with tag-based CI can easily push 20+
            # non-release tags ahead of its newest real release in the feed.
            for entry in root.findall(f"{ATOM_NS}entry"):
                if len(articles) >= MAX_RELEASES_PER_REPO:
                    break
                updated = entry.findtext(f"{ATOM_NS}updated", "")
                pub_date = parse_github_date(updated)
                if not pub_date or pub_date < cutoff:
                    continue

                tag_name = (entry.findtext(f"{ATOM_NS}title", "") or "").strip()
                link_el = entry.find(f"{ATOM_NS}link")
                link = link_el.get("href", "") if link_el is not None else ""
                content = entry.findtext(f"{ATOM_NS}content", "") or ""

                if not link:
                    continue
                entry_id = entry.findtext(f"{ATOM_NS}id", "") or ""
                if not is_release_tag(atom_entry_tag(entry_id, link)):
                    skipped_tags += 1
                    continue
                articles.append({
                    "title": f"{repo_name} {tag_name}".strip(),
                    "link": link,
                    "date": pub_date.isoformat(),
                    "summary": truncate_summary(_html_to_text(content), 200),
                    "topics": source["topics"][:],
                })

            if skipped_tags:
                logging.debug(f"{name}: skipped {skipped_tags} non-release tag(s)")

            return {**base, "status": "ok", "attempts": attempt + 1,
                    "count": len(articles), "skipped_tags": skipped_tags,
                    "articles": articles}

        except Exception as e:
            if attempt < RETRY_COUNT:
                time.sleep(RETRY_DELAY * (2 ** attempt))
                continue
            return {**base, "status": "error", "attempts": attempt + 1,
                    "error": str(e)[:100], "count": 0, "articles": []}


def _is_rate_limited(error: Exception) -> bool:
    """Detect GitHub's 403/429 rate-limit responses."""
    code = getattr(error, "code", None)
    if code == 429:
        return True
    if code != 403:
        return False
    headers = {k.lower(): str(v) for k, v in (getattr(error, "headers", None) or {}).items()}
    if headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers:
        return True
    body = getattr(error, "_rate_limit_body", None)
    if body is None:
        try:
            body = error.read(65536).decode("utf-8", errors="replace")
        except (AttributeError, OSError):
            body = ""
        error._rate_limit_body = body
    return "rate limit" in (str(error) + " " + body).lower()


def fetch_releases_with_retry(source: Dict[str, Any], cutoff: datetime, github_token: Optional[str] = None, no_cache: bool = False) -> Dict[str, Any]:
    """Fetch GitHub releases with retry mechanism and conditional requests."""
    source_id = source["id"]
    name = source["name"]
    repo = source["repo"]
    priority = source["priority"]
    topics = source["topics"]
    
    repo_name = get_repo_name(repo)
    api_url = f"https://api.github.com/repos/{repo}/releases"

    # Without a token the REST quota (60 req/hr) cannot cover the repo list, so
    # go straight to the unauthenticated Atom endpoint.
    if not github_token:
        return fetch_releases_atom(source, cutoff)

    # Setup headers
    headers = {
        "User-Agent": "TechDigest/2.0",
        "Accept": "application/vnd.github.v3+json",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    
    # Add conditional headers from cache
    global _github_cache_dirty
    cache = _get_github_cache(no_cache)
    with _github_cache_lock:
        cache_entry = cache.get(api_url)
    now = time.time()
    ttl_seconds = GITHUB_CACHE_TTL_HOURS * 3600
    
    if cache_entry and "raw_releases" in cache_entry and not no_cache and (now - cache_entry.get("ts", 0)) < ttl_seconds:
        if cache_entry.get("etag"):
            headers["If-None-Match"] = cache_entry["etag"]
        if cache_entry.get("last_modified"):
            headers["If-Modified-Since"] = cache_entry["last_modified"]
    
    for attempt in range(RETRY_COUNT + 1):
        try:
            req = Request(api_url, headers=headers)
            not_modified = False
            etag = last_mod = None
            try:
                with urlopen(req, timeout=TIMEOUT) as resp:
                    # Validators are cached only together with a parsed body below.
                    etag = resp.headers.get("ETag")
                    last_mod = resp.headers.get("Last-Modified")
                    content = resp.read().decode("utf-8", errors="replace")
                    releases_data = json.loads(content)
            except HTTPError as e:
                if e.code == 304:
                    logging.info(f"⏭ {name}: not modified (304)")
                    not_modified = True
                    if cache_entry and "raw_releases" in cache_entry:
                        releases_data = cache_entry["raw_releases"]
                    else:
                        cached_articles = [dict(a, topics=topics[:]) for a in (cache_entry or {}).get("articles", [])
                                           if (parse_github_date(a.get("date", "")) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff]
                        return {"source_id": source_id, "source_type": "github", "name": name,
                                "repo": repo, "priority": priority, "topics": topics,
                                "status": "ok", "attempts": attempt + 1, "not_modified": True,
                                "count": len(cached_articles), "articles": cached_articles}
                else:
                    raise

            articles = []
            for release in releases_data[:MAX_RELEASES_PER_REPO]:
                # Skip drafts and prereleases optionally
                if release.get("draft", False):
                    continue
                
                published_at = release.get("published_at")
                if not published_at:
                    continue
                
                pub_date = parse_github_date(published_at)
                if not pub_date or pub_date < cutoff:
                    continue
                
                tag_name = release.get("tag_name", "")
                title = f"{repo_name} {tag_name}"
                link = release.get("html_url", "")
                body = release.get("body", "")
                summary = truncate_summary(body, 200)
                
                if title and link:
                    articles.append({
                        "title": title,
                        "link": link,
                        "date": pub_date.isoformat(),
                        "summary": summary,
                        "topics": topics[:],
                    })
            if cache_entry is not None or not no_cache:
                with _github_cache_lock:
                    current = cache.get(api_url)
                    if not not_modified:
                        # Replace the record as a unit: validators always match the body.
                        cache[api_url] = {"etag": etag, "last_modified": last_mod, "raw_releases": releases_data,
                                          "articles": articles, "count": len(articles), "ts": now}
                        _github_cache_dirty = True
                    elif current is cache_entry and current is not None:
                        # 304: refresh only if no concurrent 200 replaced the record meanwhile.
                        cache[api_url] = dict(current, articles=articles, count=len(articles), ts=now)
                        _github_cache_dirty = True
            
            return {
                "source_id": source_id,
                "source_type": "github",
                "name": name,
                "repo": repo,
                "priority": priority,
                "topics": topics,
                "status": "ok",
                "attempts": attempt + 1,
                "not_modified": not_modified,
                "count": len(articles),
                "articles": articles,
            }
            
        except Exception as e:
            error_msg = str(e)[:100]
            logging.debug(f"Attempt {attempt + 1} failed for {name}: {error_msg}")

            # Retrying a rate-limited request just burns the remaining quota;
            # the Atom endpoint is not quota-bound, so switch to it immediately.
            if _is_rate_limited(e):
                logging.warning(f"⚠️ {name}: API rate limited, falling back to releases.atom")
                return fetch_releases_atom(source, cutoff)

            if attempt < RETRY_COUNT:
                # Exponential backoff with jitter for API rate limits
                delay = RETRY_DELAY * (2 ** attempt)
                time.sleep(delay)
                continue
            else:
                return {
                    "source_id": source_id,
                    "source_type": "github",
                    "name": name,
                    "repo": repo,
                    "priority": priority,
                    "topics": topics,
                    "status": "error",
                    "attempts": attempt + 1,
                    "error": error_msg,
                    "count": 0,
                    "articles": [],
                }


def load_sources(defaults_dir: Path, config_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Load GitHub sources from unified configuration with overlay support."""
    try:
        from config_loader import load_merged_sources
    except ImportError:
        # Fallback for relative import
        import sys
        sys.path.append(str(Path(__file__).parent))
        from config_loader import load_merged_sources
    
    # Load merged sources from defaults + optional user overlay
    all_sources = load_merged_sources(defaults_dir, config_dir)
    
    # Filter GitHub sources that are enabled
    github_sources = []
    for source in all_sources:
        if source.get("type") == "github" and source.get("enabled", True):
            # Validate required fields
            if not source.get("repo"):
                logging.warning(f"GitHub source {source.get('id', 'unknown')} missing repo field, skipping")
                continue
            github_sources.append(source)
    
    logging.info(f"Loaded {len(github_sources)} enabled GitHub sources")
    return github_sources


def main():
    """Main GitHub releases fetching function."""
    parser = argparse.ArgumentParser(
        description="Parallel GitHub releases fetcher for tech-news-digest. "
                   "Fetches enabled GitHub sources from unified configuration, "
                   "filters by time window, and outputs structured release data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python3 fetch-github.py
    python3 fetch-github.py --defaults config/defaults --config workspace/config --hours 168 -o results.json
    python3 fetch-github.py --config workspace/config --verbose  # backward compatibility
    
Environment Variables:
    GITHUB_TOKEN    GitHub personal access token (optional, improves rate limits)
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
        "--hours",
        type=int,
        default=168,  # 1 week default for releases
        help="Time window in hours for releases (default: 168 = 1 week)"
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
        "--no-cache",
        action="store_true",
        help="Bypass ETag/Last-Modified conditional request cache"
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
        fd, temp_path = tempfile.mkstemp(prefix="tech-news-digest-github-", suffix=".json")
        os.close(fd)
        args.output = Path(temp_path)
    
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=args.hours)
        
        # Backward compatibility: if only --config provided, use old behavior
        if args.config and args.defaults == Path("config/defaults") and not args.defaults.exists():
            logger.debug("Backward compatibility mode: using --config as sole source")
            sources = load_sources(args.config, None)
        else:
            sources = load_sources(args.defaults, args.config)
        
        if not sources:
            logger.warning("No GitHub sources found or all disabled")
        
        logger.info(f"Fetching {len(sources)} GitHub repositories (window: {args.hours}h)")
        
        # Resolve GitHub token (PAT → App → gh CLI → unauthenticated)
        github_token = resolve_github_token()
        
        # Initialize cache
        _get_github_cache(no_cache=args.no_cache)
        
        results = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(fetch_releases_with_retry, source, cutoff, github_token, args.no_cache): source 
                      for source in sources}
            
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                
                if result["status"] == "ok":
                    logger.debug(f"✅ {result['name']}: {result['count']} releases")
                else:
                    logger.debug(f"❌ {result['name']}: {result['error']}")

        # Flush conditional request cache
        _flush_github_cache()
        
        # Sort: priority first, then by release count
        results.sort(key=lambda x: (not x.get("priority", False), -x.get("count", 0)))

        ok_count = sum(1 for r in results if r["status"] == "ok")
        total_articles = sum(r.get("count", 0) for r in results)

        status = ("skipped" if not results else
                  "error" if not any(r["status"] in ("ok", "partial") for r in results) else
                  "partial" if any(r["status"] != "ok" for r in results) else
                  "ok" if total_articles else "empty")
        output = {
            "status": status,
            "generated": datetime.now(timezone.utc).isoformat(),
            "source_type": "github",
            "defaults_dir": str(args.defaults),
            "config_dir": str(args.config) if args.config else None,
            "hours": args.hours,
            "github_token_used": github_token is not None,
            "sources_total": len(results),
            "sources_ok": ok_count,
            "total_articles": total_articles,
            "sources": results,
        }

        # Write output
        json_str = json.dumps(output, ensure_ascii=False, indent=2)
        with open(args.output, "w", encoding='utf-8') as f:
            f.write(json_str)

        logger.info(f"✅ Done: {ok_count}/{len(results)} repos ok, "
                   f"{total_articles} releases → {args.output}")
        
        return 1 if status == "error" else 0

    except Exception as e:
        logger.error(f"💥 GitHub fetch failed: {e}")
        return 1


# --- Repository discovery via Search API (legacy trending interface) ---

TRENDING_QUERIES = [
    {"topic": "llm", "q": "llm large-language-model in:topics,name,description"},
    {"topic": "ai-agent", "q": "ai-agent autonomous-agent in:topics,name,description"},
    {"topic": "crypto", "q": "blockchain ethereum solidity defi in:topics,name,description"},
    {"topic": "frontier-tech", "q": "machine-learning deep-learning in:topics,name,description"},
]



def fetch_trending_repos(hours: int = 48, github_token: Optional[str] = None,
                         min_stars: int = 50, per_topic: int = 15, query_stats: Optional[list] = None) -> List[Dict[str, Any]]:
    """Discover recently pushed repositories, sorted by lifetime star totals.

    Search results are not measured trending or daily star growth. The function
    name and source_type retain the legacy trending interface for compatibility.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    cutoff_str = cutoff.strftime("%Y-%m-%d")

    headers = {
        "User-Agent": "TechDigest/3.0",
        "Accept": "application/vnd.github.v3+json",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    all_repos = []
    query_stats = query_stats if query_stats is not None else []
    seen_repos = set()

    for tq in TRENDING_QUERIES:
        q = f"{tq['q']} pushed:>{cutoff_str} stars:>{min_stars}"
        url = f"https://api.github.com/search/repositories?q={quote(q)}&sort=stars&order=desc&per_page={per_topic}"

        try:
            req = Request(url, headers=headers)
            with urlopen(req, timeout=TIMEOUT) as resp:
                data = json.loads(resp.read().decode())

            query_stats.append({"topic": tq["topic"], "status": "ok"})
            for item in data.get("items", []):
                full_name = item["full_name"]
                if full_name in seen_repos:
                    continue
                seen_repos.add(full_name)

                stars = item.get("stargazers_count", 0)

                all_repos.append({
                    "repo": full_name,
                    "name": item.get("name", ""),
                    "description": (item.get("description") or "")[:200],
                    "url": item.get("html_url", ""),
                    "stars": stars,
                    "discovery_method": "github_search",
                    "forks": item.get("forks_count", 0),
                    "language": item.get("language", ""),
                    "topics": [tq["topic"]],
                    "created_at": item.get("created_at", ""),
                    "pushed_at": item.get("pushed_at", ""),
                    "source_type": "github_trending",
                })

            logging.debug(f"Trending [{tq['topic']}]: {len(data.get('items', []))} repos")
            time.sleep(0.5)  # Rate limit courtesy

        except HTTPError as e:
            query_stats.append({"topic": tq["topic"], "status": "error", "error": f"HTTP {e.code}"})
            logging.warning(f"GitHub trending search error [{tq['topic']}]: HTTP {e.code}")
        except Exception as e:
            query_stats.append({"topic": tq["topic"], "status": "error", "error": str(e)[:200]})
            logging.warning(f"GitHub trending search error [{tq['topic']}]: {e}")

    # Sort by lifetime stars, not measured growth.
    all_repos.sort(key=lambda x: -x["stars"])
    logging.info(f"🔥 Trending: {len(all_repos)} repos found across {len(TRENDING_QUERIES)} topics")
    return all_repos


def cmd_trending():
    """CLI entrypoint for trending repos."""
    parser = argparse.ArgumentParser(description="Fetch GitHub trending repos")
    parser.add_argument("--hours", type=int, default=48, help="Lookback window (default: 48)")
    parser.add_argument("--min-stars", type=int, default=50, help="Minimum stars (default: 50)")
    parser.add_argument("--per-topic", type=int, default=15, help="Max repos per topic (default: 15)")
    parser.add_argument("--output", "-o", type=Path, help="Output JSON path")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--force", action="store_true", help="Ignored (compat)")
    args = parser.parse_args()

    setup_logging(args.verbose)
    github_token = resolve_github_token()
    query_stats = []
    repos = fetch_trending_repos(args.hours, github_token, args.min_stars, args.per_topic, query_stats)
    ok = sum(q["status"] == "ok" for q in query_stats)
    status = "error" if not ok else "partial" if ok < len(query_stats) else "ok" if repos else "empty"

    output = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "source_type": "github_trending",
        "status": status,
        "query_stats": query_stats,
        "hours": args.hours,
        "min_stars": args.min_stars,
        "total": len(repos),
        "repos": repos,
    }

    out_path = args.output or Path(tempfile.mkstemp(prefix="td-trending-", suffix=".json")[1])
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, indent=2, ensure_ascii=False)

    print(f"{status}: {len(repos)} trending repos → {out_path}")
    return 1 if status == "error" else 0


if __name__ == "__main__":
    if "--trending" in sys.argv:
        sys.argv.remove("--trending")
        sys.exit(cmd_trending())
    sys.exit(main())
