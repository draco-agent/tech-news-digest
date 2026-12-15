#!/usr/bin/env python3
"""
Unified data collection pipeline for tech-news-digest.

Runs all 6 fetch steps (RSS, Twitter, GitHub, GitHub Trending, Reddit, Web) in parallel,
then merges + deduplicates + scores into a single output JSON.

Replaces the agent's sequential 6-step tool-call loop with one command,
eliminating ~60-120s of LLM round-trip overhead.

Usage:
    python3 run-pipeline.py \
      --defaults <SKILL_DIR>/config/defaults \
      --config <WORKSPACE>/config \
      --hours 48 --freshness pd \
      --archive-dir <WORKSPACE>/archive/tech-news-digest/ \
      --output /tmp/td-merged.json \
      --verbose
"""

import json
import hashlib
from datetime import datetime, timezone
import sys
import os
import subprocess
import time
import argparse
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Any

SCRIPTS_DIR = Path(__file__).parent
DEFAULT_TIMEOUT = 180  # per-step timeout in seconds


def setup_logging(verbose: bool) -> logging.Logger:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger(__name__)


def output_count(data: Dict[str, Any]) -> int:
    """Item count across collector output shapes."""
    for key in ("total_articles", "total_posts", "total_releases", "total_results", "total"):
        if data.get(key):
            return data[key]
    return 0


def run_step(
    name: str,
    script: str,
    args_list: list,
    output_path: Path,
    timeout: int = DEFAULT_TIMEOUT,
    force: bool = False,
) -> Dict[str, Any]:
    """Run a fetch script as a subprocess, return result metadata."""
    t0 = time.time()
    cmd = [sys.executable, str(SCRIPTS_DIR / script)] + args_list + [
        "--output", str(output_path),
    ]
    if force:
        cmd.append("--force")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ,
        )
        elapsed = time.time() - t0
        ok = result.returncode == 0

        # Try to read output stats
        count = 0
        semantic_status = "ok"
        if ok and output_path.exists():
            try:
                with open(output_path) as f:
                    data = json.load(f)
                semantic_status = data.get("status", "ok")
                # Older collectors (notably Reddit) expose only per-source status.
                sources = data.get("sources", data.get("subreddits", []))
                if "status" not in data and sources:
                    usable = sum(s.get("status") in ("ok", "partial") for s in sources)
                    semantic_status = ("error" if not usable else
                                       "partial" if any(s.get("status") != "ok" for s in sources) else "ok")
                elif "status" not in data and data.get("skipped_reason"):
                    semantic_status = "skipped"
                ok = semantic_status != "error"
                count = output_count(data)
            except (json.JSONDecodeError, OSError, AttributeError):
                ok = False
        elif ok:
            ok = False

        return {
            "name": name,
            "status": semantic_status if ok else "error",
            "elapsed_s": round(elapsed, 1),
            "count": count,
            "stderr_tail": (result.stderr or "").strip().split("\n")[-3:] if not ok else [],
        }

    except subprocess.TimeoutExpired:
        elapsed = time.time() - t0
        return {
            "name": name,
            "status": "timeout",
            "elapsed_s": round(elapsed, 1),
            "count": 0,
            "stderr_tail": [f"Killed after {timeout}s"],
        }
    except Exception as e:
        elapsed = time.time() - t0
        return {
            "name": name,
            "status": "error",
            "elapsed_s": round(elapsed, 1),
            "count": 0,
            "stderr_tail": [str(e)],
        }


def step_provenance(script, step_args, args):
    """Fingerprint invocation and config contents, never store credentials."""
    configs = {}
    for directory in (args.defaults, args.config):
        if directory:
            directory = directory.resolve()
            configs[str(directory)] = {
                str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(directory.rglob("*.json")) if path.is_file()
            }
    env_names = ("TWITTER_API_BACKEND", "WEB_SEARCH_BACKEND", "BRAVE_PLAN")
    env: Dict[str, Any] = {key: os.getenv(key) for key in env_names}
    for key in ("GETX_API_KEY", "TWITTERAPI_IO_KEY", "X_BEARER_TOKEN", "GITHUB_TOKEN", "BRAVE_API_KEY", "BRAVE_API_KEYS",
                "TAVILY_API_KEY", "REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "GH_APP_ID", "GH_APP_INSTALL_ID", "GH_APP_KEY_FILE"):
        env[key] = bool(os.getenv(key))
    if script == "fetch-twitter.py" and (args.twitter_backend or env["TWITTER_API_BACKEND"]) == "xfeedapi":
        env["XFEEDAPI_API_KEY"] = bool(os.getenv("XFEEDAPI_API_KEY"))
    payload = {"script": script, "args": step_args, "configs": configs,
               "hours": args.hours, "freshness": args.freshness, "env": env}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def read_reusable(path, signature):
    try:
        data = json.loads(path.read_text())
        record = json.loads(path.with_suffix(".provenance.json").read_text())
        generated = datetime.fromisoformat(data["generated"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - generated).total_seconds()
        if (data.get("status") not in ("ok", "empty") or not 0 <= age < 3600
                or record.get("signature") != signature
                or record.get("sha256") != hashlib.sha256(path.read_bytes()).hexdigest()):
            return None
        return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the full tech-news-digest data pipeline in one shot.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _script_dir = Path(__file__).resolve().parent
    _default_defaults = _script_dir.parent / "config" / "defaults"
    parser.add_argument("--defaults", type=Path, default=_default_defaults, help="Skill defaults config dir (default: <skill>/config/defaults)")
    parser.add_argument("--config", type=Path, default=None, help="User config overlay dir")
    parser.add_argument("--hours", type=int, default=48, help="Time window in hours")
    parser.add_argument("--freshness", type=str, default="pd", help="Web search freshness (pd/pw/pm)")
    parser.add_argument("--archive-dir", type=Path, default=None, help="Archive dir for dedup penalty")
    parser.add_argument("--output", "-o", type=Path, default=Path("/tmp/td-merged.json"), help="Final merged output")
    parser.add_argument("--step-timeout", type=int, default=DEFAULT_TIMEOUT, help="Per-step timeout (seconds)")
    parser.add_argument("--twitter-backend", choices=["official", "twitterapiio", "getxapi", "xfeedapi", "auto"], default=None, help="Twitter API backend to use")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--force", action="store_true", help="Force re-fetch ignoring caches")
    parser.add_argument("--enrich", action="store_true", help="Enable full-text enrichment for top articles")
    parser.add_argument("--skip", type=str, default="", help="Comma-separated list of steps to skip (rss,twitter,github,trending,reddit,web)")
    parser.add_argument("--only", type=str, default="", help="Comma-separated list of steps to run (rss,twitter,github,trending,reddit,web). Others are skipped.")
    parser.add_argument("--reuse-dir", type=Path, default=None, help="Reuse existing intermediate directory instead of creating new one")
    parser.add_argument("--debug", action="store_true", help="Keep intermediate fetch outputs (rss.json, twitter.json, etc.) alongside final output")

    args = parser.parse_args()
    logger = setup_logging(args.verbose)

    # Parse --skip and --only into sets of canonical step keys.
    # Keys are matched exactly, so "trending" must be its own key rather than a
    # substring of the display name "GitHub Trending".
    all_step_keys = {"rss", "twitter", "github", "trending", "reddit", "web"}

    def parse_steps(value: str, flag: str) -> set:
        requested = set(s.strip().lower() for s in value.split(',') if s.strip())
        unknown = requested - all_step_keys - {"enrich"}
        if unknown:
            logger.warning(f"⚠️  {flag}: unknown step(s) {sorted(unknown)}; valid: {sorted(all_step_keys)}")
        return requested

    skip_steps = parse_steps(args.skip, "--skip")
    only_steps = parse_steps(args.only, "--only")

    # --only takes precedence: skip everything not in the list
    if only_steps:
        skip_steps = all_step_keys - only_steps
        logger.info(f"🎯 --only {args.only} → running: {sorted(all_step_keys - skip_steps)}")

    # Intermediate output paths
    import tempfile
    if args.reuse_dir:
        _run_dir = str(args.reuse_dir)
        os.makedirs(_run_dir, exist_ok=True)
    else:
        _run_dir = tempfile.mkdtemp(prefix="td-pipeline-")
    tmp_rss = Path(_run_dir) / "rss.json"
    tmp_twitter = Path(_run_dir) / "twitter.json"
    tmp_github = Path(_run_dir) / "github.json"
    tmp_trending = Path(_run_dir) / "trending.json"
    tmp_reddit = Path(_run_dir) / "reddit.json"
    tmp_web = Path(_run_dir) / "web.json"
    logger.info(f"📁 Run directory: {_run_dir}")

    # Common args for all fetch scripts
    common = ["--defaults", str(args.defaults)]
    if args.config:
        common += ["--config", str(args.config)]
    common += ["--hours", str(args.hours)]
    verbose_flag = ["--verbose"] if args.verbose else []

    # Define the 6 parallel fetch steps as (key, display name, script, args, output)
    steps = [
        ("rss", "RSS", "fetch-rss.py", common + verbose_flag, tmp_rss),
        ("twitter", "Twitter", "fetch-twitter.py", common + verbose_flag + (["--backend", args.twitter_backend] if args.twitter_backend else []), tmp_twitter),
        ("github", "GitHub", "fetch-github.py", common + verbose_flag, tmp_github),
        ("trending", "GitHub Trending", "fetch-github.py", ["--trending", "--hours", str(args.hours)] + verbose_flag, tmp_trending),
        ("reddit", "Reddit", "fetch-reddit.py", common + verbose_flag, tmp_reddit),
        ("web", "Web", "fetch-web.py",
         ["--defaults", str(args.defaults)]
         + (["--config", str(args.config)] if args.config else [])
         + ["--freshness", args.freshness]
         + verbose_flag,
         tmp_web),
    ]

    # Only validated, selected outputs may enter merge/health.
    active_steps = []
    step_results = []
    valid_inputs = set()
    health_inputs = set()
    signatures = {}
    for step_key, name, script, step_args, out_path in steps:
        if step_key in skip_steps:
            logger.info(f"  ⏭️  {name}: skipped (--skip)")
            step_results.append(dict(name=name, status="skipped", count=0, elapsed_s=0, stderr_tail=[], reused=False))
            continue
        signature = step_provenance(script, step_args, args)
        signatures[name] = (out_path, signature)
        reusable = read_reusable(out_path, signature) if args.reuse_dir and not args.force else None
        if reusable is not None:
            logger.info(f"  ♻️  {name}: reusing validated {out_path}")
            valid_inputs.add(out_path)
            health_inputs.add(out_path)
            step_results.append(dict(name=name, status=reusable["status"], count=output_count(reusable),
                                     elapsed_s=0, stderr_tail=[], reused=True, reuse_generated=reusable["generated"], provenance=signature))
            continue
        # Delete stale output before invoking even legacy collectors' own resume logic.
        out_path.unlink(missing_ok=True)
        active_steps.append((name, script, step_args, out_path))

    logger.info(f"🚀 Starting pipeline: {len(active_steps)}/{len(steps)} sources, {args.hours}h window, freshness={args.freshness}")
    t_start = time.time()

    # Phase 1: Parallel fetch
    if active_steps:
        with ThreadPoolExecutor(max_workers=len(active_steps)) as pool:
            futures = {}
            for name, script, step_args, out_path in active_steps:
                f = pool.submit(run_step, name, script, step_args, out_path, args.step_timeout, args.force)
                futures[f] = name

            for future in as_completed(futures):
                res = future.result()
                out_path, signature = signatures[res["name"]]
                res.update(reused=False, provenance=signature)
                if out_path.exists():
                    try:
                        if isinstance(json.loads(out_path.read_text()), dict):
                            health_inputs.add(out_path)
                    except (OSError, ValueError):
                        pass
                if res["status"] in ("ok", "empty", "partial") and out_path.exists():
                    valid_inputs.add(out_path)
                    record = {"signature": signature, "sha256": hashlib.sha256(out_path.read_bytes()).hexdigest()}
                    out_path.with_suffix(".provenance.json").write_text(json.dumps(record, indent=2))
                step_results.append(res)
                status_icon = {"ok": "✅", "error": "❌", "timeout": "⏰"}.get(res["status"], "?")
                logger.info(f"  {status_icon} {res['name']}: {res['count']} items ({res['elapsed_s']}s)")
                if res["status"] != "ok" and res["stderr_tail"]:
                    for line in res["stderr_tail"]:
                        logger.debug(f"    {line}")

    fetch_elapsed = time.time() - t_start
    logger.info(f"📡 Fetch phase done in {fetch_elapsed:.1f}s")

    # Phase 2: Merge
    logger.info("🔀 Merging & scoring...")
    merge_args = ["--verbose"] if args.verbose else []
    for flag, path in [("--rss", tmp_rss), ("--twitter", tmp_twitter),
                       ("--github", tmp_github), ("--trending", tmp_trending), ("--reddit", tmp_reddit),
                       ("--web", tmp_web)]:
        if path in valid_inputs:
            merge_args += [flag, str(path)]
    if args.archive_dir:
        merge_args += ["--archive-dir", str(args.archive_dir)]
    # Topic priority order is derived from topics.json, so merge needs the config dirs
    merge_args += ["--defaults", str(args.defaults)]
    if args.config:
        merge_args += ["--config", str(args.config)]

    merge_result = run_step("Merge", "merge-sources.py", merge_args, args.output, timeout=60, force=False)

    # Phase 3: Enrich high-scoring articles with full text
    if merge_result["status"] == "ok" and args.enrich and "enrich" not in skip_steps:
        logger.info("📰 Enriching top articles with full text...")
        # Stage beside the merge so failed enrichment cannot destroy usable data.
        fd, staged_name = tempfile.mkstemp(prefix=f".{args.output.stem}-enrich-", suffix=".json", dir=args.output.parent)
        os.close(fd)
        staged = Path(staged_name)
        staged.unlink()
        enrich_args = ["--input", str(args.output)]
        enrich_args += ["--verbose"] if args.verbose else []
        enrich_result = run_step("Enrich", "enrich-articles.py", enrich_args, staged, timeout=120, force=False)
        if enrich_result["status"] in ("ok", "partial"):
            staged.replace(args.output)
        staged.unlink(missing_ok=True)
    else:
        enrich_result = {"name": "Enrich", "status": "skipped", "elapsed_s": 0, "count": 0, "stderr_tail": []}

    # Phase 4: Record source health from the fetch outputs
    health_output = Path(_run_dir) / "health.json"
    health_args = []
    for flag, path in [("--rss", tmp_rss), ("--twitter", tmp_twitter), ("--github", tmp_github), ("--reddit", tmp_reddit), ("--web", tmp_web)]:
        if path in health_inputs:
            health_args += [flag, str(path)]
    health_args += ["--output", str(health_output)]
    health_args += ["--verbose"] if args.verbose else []
    health_result = run_step("Health", "source-health.py", health_args, health_output, timeout=30, force=False)

    health_summary = None
    if health_result["status"] == "ok" and health_output.exists():
        try:
            with open(health_output) as f:
                health_summary = json.load(f)
        except (json.JSONDecodeError, OSError):
            health_summary = None

    total_elapsed = time.time() - t_start

    # Summary
    logger.info(f"{'=' * 50}")
    logger.info(f"📊 Pipeline Summary ({total_elapsed:.1f}s total)")
    for r in step_results:
        logger.info(f"   {r['name']:10s} {r['status']:7s} {r['count']:4d} items  {r['elapsed_s']:5.1f}s")
    logger.info(f"   {'Merge':10s} {merge_result['status']:7s} {merge_result.get('count',0):4d} items  {merge_result['elapsed_s']:5.1f}s")
    logger.info(f"   {'Health':10s} {health_result['status']:7s} {health_summary.get('tracked_sources', 0) if health_summary else 0:4d} tracked {health_result['elapsed_s']:5.1f}s")
    logger.info(f"   Output: {args.output}")

    if merge_result["status"] != "ok":
        logger.error(f"❌ Merge failed: {merge_result['stderr_tail']}")

    # Write pipeline metadata alongside output for agent consumption
    meta = {
        "pipeline_version": "1.2.0",
        "status": ("error" if merge_result["status"] != "ok" or any(r["status"] in ("error", "timeout") for r in step_results) else
                   "partial" if any(r["status"] == "partial" for r in step_results) or (args.enrich and "enrich" not in skip_steps and enrich_result["status"] != "ok") else
                   "ok" if valid_inputs else "skipped"),
        "merge_inputs": sorted(str(path) for path in valid_inputs),
        "total_elapsed_s": round(total_elapsed, 1),
        "fetch_elapsed_s": round(fetch_elapsed, 1),
        "steps": step_results,
        "merge": merge_result,
        "enrich": enrich_result,
        "health": health_result,
        "health_summary": health_summary,
        "output": str(args.output),
    }
    meta_path = args.output.with_suffix(".meta.json")
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)

    if args.debug:
        # Copy intermediate files next to final output for inspection
        import shutil
        debug_dir = args.output.parent / f"{args.output.stem}-debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        for fname in os.listdir(_run_dir):
            src = Path(_run_dir) / fname
            if src.is_file():
                shutil.copy2(str(src), str(debug_dir / fname))
        logger.info(f"🔍 Debug: intermediate files saved to {debug_dir}")
        meta["debug_dir"] = str(debug_dir)
        # Rewrite meta with debug_dir
        with open(meta_path, "w") as f:
            json.dump(meta, f, indent=2)

    if not args.reuse_dir:
        import shutil
        try:
            shutil.rmtree(_run_dir)
            logger.debug(f"Cleaned up {_run_dir}")
        except Exception:
            pass

    logger.info(f"✅ Done → {args.output}")

    failed_steps = [r for r in step_results if r["status"] in ("error", "timeout")]
    if merge_result["status"] != "ok":
        return 1
    if failed_steps:
        logger.error("❌ Fetch failed for: %s", ", ".join(r["name"] for r in failed_steps))
        return 1
    # Optional enrichment failure is nonfatal with usable merge; metadata says partial.
    return 0


if __name__ == "__main__":
    sys.exit(main())
