#!/usr/bin/env python3
"""Smoke and unit tests for antigravity_usage_scanner."""

import fcntl
import os
import stat
import sys
import tempfile
from pathlib import Path

# Add scripts directory to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from antigravity_usage_scanner import (
    parse_presence,
    prune_stale_locks,
    check_session_working,
    scan,
    default_base_dir,
    sanitize_plain_text,
    read_configured_model,
    compute_bucket_forecast,
    update_quota_snapshots,
    format_hours_duration,
    normalize_timestamp_seconds,
    parse_transcripts,
    check_and_send_quota_notifications,
    kill_session,
    is_valid_conversation_id,
    neutralize_markup,
    ensure_private_dir,
    tighten_existing_cache_files,
    open_private_file,
    write_private_json,
    read_bounded_json,
    iter_bounded_jsonl_lines,
    trigger_bg_quota_refresh,
    fetch_agy_usage_quota,
    serialize_bounded_result,
    _run_bounded_command,
    _is_antigravity_identity,
    _fdinfo_holds_write_flock,
)


import datetime as dt
import json
import unittest


class TestAntigravityScanner(unittest.TestCase):
    def test_sanitize_plain_text(self):
        self.assertEqual(sanitize_plain_text("hello\x00 world\t"), "hello world")
        self.assertEqual(sanitize_plain_text(None), "")
        self.assertEqual(sanitize_plain_text("   spaced   out   "), "spaced out")

    def test_read_configured_model(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            # Default fallback when no settings file exists
            self.assertEqual(read_configured_model(pdir), "Gemini 3.8 Flash (High)")

            # Reads model from settings.json
            settings_file = pdir / "settings.json"
            settings_file.write_text(json.dumps({"model": "Claude Opus 4.6 (Thinking)"}))
            self.assertEqual(read_configured_model(pdir), "Claude Opus 4.6 (Thinking)")

    def test_format_hours_duration(self):
        self.assertEqual(format_hours_duration(0.5), "30m")
        self.assertEqual(format_hours_duration(2.5), "2.5h")
        self.assertEqual(format_hours_duration(26.0), "1d 2h")
        # Rollover fix: 47.7 % 24 = 23.7, round = 24 → should become 2d, not "1d 24h"
        self.assertEqual(format_hours_duration(47.7), "2d")
        self.assertEqual(format_hours_duration(24.0), "1d")
        self.assertEqual(format_hours_duration(0), "0m")

    def test_normalize_timestamp_seconds(self):
        # Epoch seconds should pass through
        self.assertAlmostEqual(normalize_timestamp_seconds(1725753600), 1725753600.0)
        # Epoch milliseconds should be divided by 1000
        self.assertAlmostEqual(normalize_timestamp_seconds(1725753600000), 1725753600.0)
        # None returns 0
        self.assertEqual(normalize_timestamp_seconds(None), 0.0)
        # Invalid string returns 0
        self.assertEqual(normalize_timestamp_seconds("not-a-number"), 0.0)

    def test_compute_bucket_forecast(self):
        now_dt = dt.datetime.now(dt.timezone.utc)
        reset_in_5h = (now_dt + dt.timedelta(hours=5)).isoformat().replace("+00:00", "Z")

        # Stable / idle: burn rate ~ 0
        burn_txt, fc_txt, status = compute_bucket_forecast(90.0, 0.0, reset_in_5h)
        self.assertEqual(status, "stable")
        self.assertEqual(fc_txt, "Paced to reset")

        # Safe pace: 80% remaining, burning 2%/h for 5h -> 70% left at reset
        burn_txt, fc_txt, status = compute_bucket_forecast(80.0, 2.0, reset_in_5h)
        self.assertEqual(status, "safe")
        self.assertIn("On pace", fc_txt)
        self.assertEqual(burn_txt, "2.0%/h")

        # Warning / tight pace: 20% remaining, burning 2%/h for 5h -> 10% left at reset (<15%)
        burn_txt, fc_txt, status = compute_bucket_forecast(20.0, 2.0, reset_in_5h)
        self.assertEqual(status, "warning")
        self.assertIn("Tight pace", fc_txt)

        # Critical: 20% remaining, burning 10%/h for 5h -> depletes in 2.0h before 5h reset
        burn_txt, fc_txt, status = compute_bucket_forecast(20.0, 10.0, reset_in_5h)
        self.assertEqual(status, "critical")
        self.assertIn("Depletes in ~2.0h (before reset)", fc_txt)

    def test_update_quota_snapshots(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            groups = [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-5h", "remaining_fraction": 0.90}
                    ]
                }
            ]
            rates = update_quota_snapshots(pdir, groups)
            # First snapshot establishes baseline
            self.assertIn("gemini-5h", rates)
            self.assertEqual(rates["gemini-5h"], 0.0)

            snap_file = pdir / "cache" / "quota_snapshots.json"
            self.assertTrue(snap_file.exists())

    def test_transcript_caching(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            brain_dir = pdir / "brain"
            tpath = brain_dir / "conv1" / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            tpath.write_text(json.dumps({
                "type": "USER_INPUT",
                "created_at": "2026-09-08T01:00:00Z",
                "tool_calls": [{"name": "run_command"}]
            }) + "\n")

            # First parse: builds cache
            tools1, models1, list1, latest1 = parse_transcripts(brain_dir, "2026-09-08", ["2026-09-08"], base_dir=pdir)
            self.assertEqual(tools1["run_command"], 1)

            cache_file = pdir / "cache" / "transcript_stats_cache.json"
            self.assertTrue(cache_file.exists())

            # Second parse: reads from cache
            tools2, models2, list2, latest2 = parse_transcripts(brain_dir, "2026-09-08", ["2026-09-08"], base_dir=pdir)
            self.assertEqual(tools2["run_command"], 1)

    def test_presence_flock_detection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            lock_held = pdir / "held_session.lock"
            lock_stale = pdir / "stale_session.lock"

            lock_held.touch()
            lock_stale.touch()

            # Hold lock on lock_held
            f = open(lock_held, "rb")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            active = parse_presence(pdir)
            self.assertIn("held_session", active)
            self.assertNotIn("stale_session", active)

            # Release and verify it becomes inactive
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            f.close()

            active_after = parse_presence(pdir)
            self.assertNotIn("held_session", active_after)

    def test_concurrent_presence_detection(self):
        """Verify concurrent multi-monitor scans do not cause false active sessions on stale lock files."""
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            lock_held = pdir / "active_real.lock"
            lock_held.touch()
            # Create several stale lock files
            for i in range(10):
                (pdir / f"stale_{i}.lock").touch()

            # Hold exclusive lock on the one real active session
            f = open(lock_held, "rb")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            try:
                def run_check():
                    return parse_presence(pdir)

                # Simulate 8 concurrent monitor/widget threads checking presence simultaneously
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                    futures = [ex.submit(run_check) for _ in range(20)]
                    for fut in futures:
                        res = fut.result()
                        self.assertEqual(res, {"active_real"}, "Concurrent presence checks must not falsely report stale locks as active")
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                f.close()

    def test_scan_contract(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            cache_dir = base_dir / "cache"
            cache_dir.mkdir(parents=True)
            mock_quota = {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "remaining_fraction": 0.85,
                                "reset_time": "2026-09-11T02:24:22Z"
                            }
                        ]
                    }
                ]
            }
            (cache_dir / "quota_usage_cache.json").write_text(json.dumps(mock_quota))

            data = scan(base_dir, force=False)

            self.assertEqual(data["schemaVersion"], 1)
            self.assertEqual(data["id"], "antigravity")
            self.assertIn("activeStatus", data)
            self.assertIn("todayPrompts", data)
            self.assertIn("todayTotalTokens", data)
            self.assertIn("weekTotalTokens", data)
            self.assertIn("totalTokens", data)
            self.assertIn("tokenGroups", data)
            self.assertIsInstance(data["tokenGroups"], list)
            self.assertIn("recentSessions", data)
            self.assertIsInstance(data["recentSessions"], list)
            self.assertIn("limits", data)
            self.assertIsInstance(data["limits"], list)
            self.assertIn("currentModel", data)
            self.assertEqual(data["currentModel"], "Gemini 3.8 Flash (High)")
            self.assertTrue(len(data["limits"]) > 0)
            self.assertIn("burnRatePerHour", data["limits"][0])
            self.assertIn("forecastText", data["limits"][0])
            self.assertIn("forecastStatus", data["limits"][0])
            # Verify recentDays entries include 'steps' and 'tokens' fields
            self.assertIn("recentDays", data)
            self.assertTrue(len(data["recentDays"]) > 0)
            for day_entry in data["recentDays"]:
                self.assertIn("steps", day_entry)
                self.assertIn("tokens", day_entry)
            self.assertIn("quotaUpdatedAt", data)
            self.assertIn("lastFullRefreshMs", data)
            self.assertTrue(data["lastFullRefreshMs"] > 0)

    def test_quota_notifications_cooldown_and_consolidation(self):
        from unittest.mock import patch
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            low_quota_groups = [
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit", "remainingPercent": 0},
                        {"id": "3p-5h", "name": "5-Hour Limit", "remainingPercent": 2},
                    ]
                }
            ]
            healthy_quota_groups = [
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit", "remainingPercent": 100},
                        {"id": "3p-5h", "name": "5-Hour Limit", "remainingPercent": 100},
                    ]
                }
            ]

            with patch("subprocess.run") as mock_run:
                # 1. First run: sends exactly 1 consolidated notification for the group
                check_and_send_quota_notifications(pdir, low_quota_groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 1)
                args, _ = mock_run.call_args
                cmd = args[0]
                self.assertEqual(cmd[0], "omarchy-notification-send")
                self.assertIn("0%", cmd[7])
                self.assertIn("Weekly Limit (0%)", cmd[8])
                self.assertIn("5-Hour Limit (2%)", cmd[8])

                # 2. Second run immediately after: does NOT send duplicate
                mock_run.reset_mock()
                check_and_send_quota_notifications(pdir, low_quota_groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 0)

                # 3. Third run later while quota remains at 0%: does NOT nag/resend
                check_and_send_quota_notifications(pdir, low_quota_groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 0)

                # 4. Quota replenishes back to 100%
                check_and_send_quota_notifications(pdir, healthy_quota_groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 0)

                # 5. Quota drops again in the future: sends 1 notification
                check_and_send_quota_notifications(pdir, low_quota_groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 1)

    def test_concurrent_quota_notifications(self):
        """Verify concurrent multi-monitor scans do not send duplicate notifications."""
        from unittest.mock import patch
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            low_quota_groups = [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-5h", "name": "5-Hour Limit", "remainingPercent": 3},
                    ]
                }
            ]

            with patch("subprocess.run") as mock_run:
                def run_notify():
                    check_and_send_quota_notifications(pdir, low_quota_groups, threshold_pct=15)

                # Simulate 8 concurrent monitor bar threads checking quota at the exact same moment
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                    futures = [ex.submit(run_notify) for _ in range(16)]
                    for fut in futures:
                        fut.result()

                # Exactly ONE notification must be sent across all concurrent threads
                self.assertEqual(mock_run.call_count, 1)

    def test_cache_permissions_under_umask_022(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir) / "antigravity-cli"
            cache_dir = base_dir / "cache"
            cache_dir.mkdir(parents=True)
            os.chmod(cache_dir, 0o755)

            quota_cache = cache_dir / "quota_usage_cache.json"
            quota_cache.write_text(json.dumps({
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [{
                        "id": "gemini-weekly",
                        "name": "Weekly Limit Remaining",
                        "remaining_fraction": 0.85,
                        "reset_time": "2026-09-11T02:24:22Z",
                    }],
                }]
            }))
            os.chmod(quota_cache, 0o644)

            unrelated_file = cache_dir / "default_project_id.txt"
            unrelated_file.write_text("proj-1")
            os.chmod(unrelated_file, 0o644)

            tpath = base_dir / "brain" / "conv-perm" / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            tpath.write_text(json.dumps({
                "type": "USER_INPUT",
                "created_at": "2026-09-08T01:00:00Z",
                "tool_calls": [{"name": "run_command"}],
            }) + "\n")

            (base_dir / "history.jsonl").write_text(json.dumps({
                "display": "private prompt text",
                "timestamp": 1794812400000,
                "project": "/home/test/repo",
                "conversationId": "conv-perm",
            }) + "\n")

            old_umask = os.umask(0o022)
            try:
                scan(base_dir, force=True)
                check_and_send_quota_notifications(base_dir, [], threshold_pct=15)
            finally:
                os.umask(old_umask)

            self.assertEqual(stat.S_IMODE(cache_dir.stat().st_mode), 0o700)
            for fname in (
                "scanner_cache.json",
                "transcript_stats_cache.json",
                "quota_snapshots.json",
                "quota_usage_cache.json",
            ):
                fpath = cache_dir / fname
                self.assertTrue(fpath.exists(), f"Missing cache file {fname}")
                self.assertEqual(stat.S_IMODE(fpath.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(unrelated_file.stat().st_mode), 0o644)

    def test_token_usage_parsing(self):
        import json
        from datetime import datetime, timedelta
        from antigravity_usage_scanner import parse_transcripts

        with tempfile.TemporaryDirectory() as tmpdir:
            brain_dir = Path(tmpdir) / "brain"
            sess_dir = brain_dir / "session-1" / ".system_generated" / "logs"
            sess_dir.mkdir(parents=True)

            now = datetime.now().astimezone()
            today_str = now.strftime("%Y-%m-%d")
            three_days_ago = now - timedelta(days=3)
            ten_days_ago = now - timedelta(days=10)
            last_7_days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

            steps = [
                {
                    "step_index": 0,
                    "type": "GENERIC",
                    "created_at": now.isoformat(),
                    "content": "Changed `Model Selection` from `Default` to `Gemini 4 Argon (High)`. No need to acknowledge.",
                },
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": now.isoformat(),
                    "content": "Hello today",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": now.isoformat(),
                    "input_tokens": 1200,
                    "output_tokens": 300,
                    "cache_read_tokens": 5000,
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": three_days_ago.isoformat(),
                    "input_tokens": 800,
                    "output_tokens": 200,
                    "cache_read_tokens": 1000,
                },
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "created_at": ten_days_ago.isoformat(),
                    "content": "Changed `Model Selection` from `Gemini 4 Argon (High)` to `Claude Sonnet 4.6 (Thinking)`. No need to acknowledge.",
                },
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "created_at": ten_days_ago.isoformat(),
                    "input_tokens": 400,
                    "output_tokens": 100,
                    "cache_read_tokens": 500,
                },
            ]
            tfile = sess_dir / "transcript.jsonl"
            with open(tfile, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            session_stats = {}
            daily_stats = {
                d: {"tokens": 0, "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "steps": 0, "prompts": 0}
                for d in last_7_days
            }
            _, models_stats, model_list, _ = parse_transcripts(
                brain_dir, today_str, last_7_days, session_stats=session_stats, daily_stats=daily_stats
            )
            by_name = {m["name"]: m for m in model_list}

            m_today = by_name["Gemini 4 Argon (High)"]
            self.assertEqual(m_today["todayTokens"], 6500)
            self.assertEqual(m_today["todayInputTokens"], 1200)
            self.assertEqual(m_today["todayOutputTokens"], 300)
            self.assertEqual(m_today["todayCacheReadTokens"], 5000)
            self.assertEqual(m_today["weekTokens"], 8500)
            self.assertEqual(m_today["totalTokens"], 8500)

            m_old = by_name["Claude Sonnet 4.6 (Thinking)"]
            self.assertEqual(m_old["todayTokens"], 0)
            self.assertEqual(m_old["weekTokens"], 0)
            self.assertEqual(m_old["totalTokens"], 1000)

            self.assertEqual(daily_stats[today_str]["tokens"], 6500)
            self.assertIn("session-1", session_stats)
            self.assertEqual(session_stats["session-1"]["tokens"], 9500)
            self.assertEqual(session_stats["session-1"]["prompts"], 1)
            self.assertEqual(session_stats["session-1"]["steps"], 6)

    def test_collector_limits_only_emits_full_record(self):
        import subprocess
        collector_path = Path(__file__).resolve().parent.parent / "bin" / "omarchy-agent-usage-antigravity"
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir) / "antigravity-cli"
            cache_dir = base_dir / "cache"
            cache_dir.mkdir(parents=True)
            (cache_dir / "quota_usage_cache.json").write_text(json.dumps({
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [{
                        "id": "gemini-weekly",
                        "name": "Weekly Limit Remaining",
                        "remaining_fraction": 0.85,
                        "reset_time": "2026-09-11T02:24:22Z",
                    }],
                }]
            }))

            env = os.environ.copy()
            env["ANTIGRAVITY_DATA_DIR"] = str(base_dir)

            for extra_args in ([], ["--limits-only"]):
                res = subprocess.run(
                    [sys.executable, str(collector_path), *extra_args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                payload = json.loads(res.stdout)
                self.assertIsInstance(payload, dict)
                self.assertEqual(payload.get("id"), "antigravity")
                self.assertEqual(payload.get("name"), "Antigravity")
                self.assertIsInstance(payload.get("limits"), list)
                self.assertGreater(len(payload["limits"]), 0)

    def test_kill_session_rejects_traversal_and_invalid_ids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir) / "antigravity-cli"
            (base_dir / "presence").mkdir(parents=True)
            outside_file = base_dir / "outside.lock"
            outside_file.write_text("keep")

            for bad_id in ("../outside", "..", "-flag", "a/b", "", "a\x00b"):
                self.assertFalse(is_valid_conversation_id(bad_id))
                self.assertFalse(kill_session(bad_id, base_dir))

            self.assertTrue(outside_file.exists())

    def test_quota_notification_neutralizes_markup(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            groups = [{
                "name": '<img src="https://example.invalid/tracker">Group',
                "buckets": [{
                    "id": "b1",
                    "name": "<b>5-Hour</b>",
                    "remainingPercent": 5,
                }],
            }]
            with patch("subprocess.run") as mock_run:
                check_and_send_quota_notifications(pdir, groups, threshold_pct=15)
                self.assertEqual(mock_run.call_count, 1)
                cmd = mock_run.call_args[0][0]
                details = cmd[8]
                self.assertNotIn("<", details)
                self.assertNotIn(">", details)
                self.assertIn("Group", details)
                self.assertIn("5-Hour", details)

    def test_is_antigravity_identity(self):
        self.assertTrue(_is_antigravity_identity("/home/u/.local/bin/agy", "agy", ["agy"]))
        self.assertTrue(_is_antigravity_identity("/usr/bin/antigravity", "antigravity", ["antigravity", "--conversation", "abc"]))
        self.assertTrue(_is_antigravity_identity("/usr/bin/node", "node", ["node", "/opt/antigravity/cli.js"]))
        self.assertTrue(_is_antigravity_identity("/opt/antigravity/language_server_linux_x64", "language_server", ["language_server"]))
        self.assertFalse(_is_antigravity_identity("/usr/bin/bash", "bash", ["bash", "-c", "sleep 10"]))
        self.assertFalse(_is_antigravity_identity("/usr/bin/python3", "python3", ["python3", "work.py"]))
        self.assertFalse(_is_antigravity_identity("/usr/bin/python3", "python3", ["python3", "/tmp/scripts/antigravity_usage_scanner.py"]))

    def test_kill_session_verifies_exact_lock_and_process_identity(self):
        import subprocess
        from unittest.mock import patch

        holder_code = (
            "import fcntl, signal, sys, time\n"
            "f = open(sys.argv[1], 'rb')\n"
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(30)\n"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir) / "antigravity-cli"
            presence_dir = base_dir / "presence"
            presence_dir.mkdir(parents=True)
            lock_file = presence_dir / "sess-real.lock"
            lock_file.write_text("")

            # Spawn an unrelated python3 process holding the exact lock file.
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(lock_file)],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                ready = proc.stdout.readline().strip()
                self.assertEqual(ready, "LOCKED")

                # 1. Must NOT signal unrelated (non-Antigravity) process even when holding the lock
                self.assertFalse(kill_session("sess-real", base_dir))
                self.assertIsNone(proc.poll(), "Unrelated process must not be signaled")

                # 2. Must NOT signal a process holding a different file with the same partial path suffix
                other_presence = Path(tmpdir) / "decoy" / "presence"
                other_presence.mkdir(parents=True)
                decoy_lock = other_presence / "sess-decoy.lock"
                decoy_lock.write_text("")
                real_decoy_target = presence_dir / "sess-decoy.lock"
                real_decoy_target.write_text("")
                decoy_proc = subprocess.Popen(
                    [sys.executable, "-c", holder_code, str(decoy_lock)],
                    stdout=subprocess.PIPE,
                    text=True,
                )
                try:
                    self.assertEqual(decoy_proc.stdout.readline().strip(), "LOCKED")
                    with patch("antigravity_usage_scanner._is_antigravity_process", return_value=True):
                        self.assertFalse(kill_session("sess-decoy", base_dir))
                    self.assertIsNone(decoy_proc.poll(), "Process holding different file must not be signaled")
                finally:
                    decoy_proc.terminate()
                    decoy_proc.wait(timeout=5)
                    decoy_proc.stdout.close()

                # 3. When process identity IS verified as Antigravity AND exact lock+fdinfo match, signal succeeds
                with patch("antigravity_usage_scanner._is_antigravity_process", return_value=True):
                    self.assertTrue(kill_session("sess-real", base_dir))
                proc.wait(timeout=5)
                self.assertNotEqual(proc.poll(), None)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()

    def test_symlink_protection_on_cache_locks_and_flags(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            victim_dir = root / "victim_dir"
            victim_dir.mkdir(mode=0o755)
            os.chmod(victim_dir, 0o755)
            victim_file = root / "victim.txt"
            victim_file.write_text("important user content")
            os.chmod(victim_file, 0o644)

            # 1. Symlinked cache directory must be rejected without modifying victim_dir mode
            base1 = root / "base1"
            base1.mkdir()
            (base1 / "cache").symlink_to(victim_dir)
            with self.assertRaises(OSError):
                ensure_private_dir(base1 / "cache")
            self.assertEqual(stat.S_IMODE(victim_dir.stat().st_mode), 0o755)

            # 2. Symlinked flag, lock, and cache files must never be truncated or chmodded
            base2 = root / "base2"
            cache2 = base2 / "cache"
            cache2.mkdir(parents=True)
            (cache2 / "quota_refresh.flag").symlink_to(victim_file)
            (cache2 / "quota_notification.lock").symlink_to(victim_file)
            (cache2 / "scanner_cache.json").symlink_to(victim_file)

            tighten_existing_cache_files(cache2)
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)

            with self.assertRaises(OSError):
                open_private_file(cache2 / "quota_refresh.flag", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            self.assertEqual(victim_file.read_text(), "important user content")
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)

            with self.assertRaises(OSError):
                write_private_json(cache2 / "scanner_cache.json", {"evil": True})
            self.assertEqual(victim_file.read_text(), "important user content")

            with patch("subprocess.Popen") as mock_popen:
                trigger_bg_quota_refresh(base2, "agy")
                mock_popen.assert_not_called()
            self.assertEqual(victim_file.read_text(), "important user content")

            with patch("subprocess.run") as mock_run:
                check_and_send_quota_notifications(
                    base2,
                    [{"name": "Gemini", "buckets": [{"id": "b1", "name": "5h", "remainingPercent": 1}]}],
                    threshold_pct=15,
                )
                mock_run.assert_not_called()
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)
            self.assertEqual(victim_file.read_text(), "important user content")

    def test_bounded_jsonl_reads_skip_oversized_lines_and_cap_total_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "transcript.jsonl"
            small1 = json.dumps({"idx": 1})
            huge = json.dumps({"idx": 2, "blob": "A" * 5000})
            small2 = json.dumps({"idx": 3})
            small3 = json.dumps({"idx": 4})
            p.write_text(f"{small1}\n{huge}\n{small2}\n{small3}\n", encoding="utf-8")

            # Oversized line is skipped without aborting subsequent lines within file cap
            lines = list(iter_bounded_jsonl_lines(p, max_file_bytes=20000, max_line_bytes=512, max_lines=100))
            parsed = [json.loads(line)["idx"] for line in lines]
            self.assertEqual(parsed, [1, 3, 4])

            # Strict max_file_bytes stops reading early
            capped = list(iter_bounded_jsonl_lines(p, max_file_bytes=100, max_line_bytes=512, max_lines=100))
            self.assertEqual([json.loads(line)["idx"] for line in capped], [1])

    def test_run_bounded_command_enforces_stdout_cap(self):
        # Within limit succeeds
        rc, out, overflowed = _run_bounded_command(
            [sys.executable, "-c", "print('hello-ok')"],
            timeout=5,
            max_stdout_bytes=1024,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(overflowed)
        self.assertEqual(out.strip(), "hello-ok")

        # Exceeding byte limit aborts process and reports overflow
        rc2, out2, overflowed2 = _run_bounded_command(
            [sys.executable, "-c", "import sys; sys.stdout.write('X' * 100000); sys.stdout.flush()"],
            timeout=5,
            max_stdout_bytes=4096,
        )
        self.assertTrue(overflowed2)
        self.assertEqual(out2, "")

    def test_serialize_bounded_result_respects_byte_cap(self):
        huge_result = {
            "schemaVersion": 1,
            "id": "antigravity",
            "name": "Antigravity",
            "ready": True,
            "active": False,
            "activeStatus": "Idle",
            "hasActiveSession": False,
            "hasLocalStats": True,
            "recentSessions": [
                {"conversationId": f"sess-{i}", "title": "T" * 150, "preview": "P" * 250}
                for i in range(100)
            ],
            "modelList": [{"name": f"Model-{i}", "prompts": i} for i in range(100)],
        }
        serialized = serialize_bounded_result(huge_result, max_bytes=4096)
        self.assertLessEqual(len(serialized.encode("utf-8")), 4096)
        self.assertTrue(serialized.isascii())
        parsed = json.loads(serialized)
        self.assertEqual(parsed["id"], "antigravity")
        self.assertTrue(parsed["ready"])

    def test_fdinfo_verifies_lock_owner_pid(self):
        from unittest.mock import patch

        sample = b"pos:\t0\nflags:\t02000000\nino:\t12345\nlock:\t1: FLOCK  ADVISORY  WRITE 4242 00:20:12345 0 EOF\n"
        with patch("antigravity_usage_scanner._read_bounded_proc_bytes", return_value=sample):
            self.assertTrue(_fdinfo_holds_write_flock(4242, "3", 12345))
            # Different PID (e.g., child that inherited fd) must be rejected
            self.assertFalse(_fdinfo_holds_write_flock(9999, "3", 12345))
            # Different inode must be rejected
            self.assertFalse(_fdinfo_holds_write_flock(4242, "3", 54321))

    def test_hardlink_protection_on_cache_locks_and_flags(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            victim_file = root / "victim.txt"
            victim_file.write_text("do not truncate or chmod")
            os.chmod(victim_file, 0o644)

            base = root / "antigravity-cli"
            cache = base / "cache"
            cache.mkdir(parents=True)

            os.link(victim_file, cache / "quota_refresh.flag")
            os.link(victim_file, cache / "quota_notification.lock")
            os.link(victim_file, cache / "scanner_cache.json")

            # 1. Permission repair must not chmod multiply linked files
            tighten_existing_cache_files(cache)
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)

            # 2. open_private_file must refuse hard-linked files without truncating or chmodding
            with self.assertRaises(OSError):
                open_private_file(cache / "quota_refresh.flag", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            self.assertEqual(victim_file.read_text(), "do not truncate or chmod")
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)

            # 3. write_private_json and read_bounded_json must reject hard-linked cache files
            with self.assertRaises(OSError):
                write_private_json(cache / "scanner_cache.json", {"x": 1})
            with self.assertRaises(OSError):
                read_bounded_json(cache / "scanner_cache.json", require_private_dir=True)
            self.assertEqual(victim_file.read_text(), "do not truncate or chmod")

            # 4. trigger_bg_quota_refresh and quota notifications must not touch hard-linked flag/lock
            with patch("subprocess.Popen") as mock_popen:
                trigger_bg_quota_refresh(base, "agy")
                mock_popen.assert_not_called()
            with patch("subprocess.run") as mock_run:
                check_and_send_quota_notifications(
                    base,
                    [{"name": "Gemini", "buckets": [{"id": "b1", "name": "5h", "remainingPercent": 1}]}],
                    threshold_pct=15,
                )
                mock_run.assert_not_called()
            self.assertEqual(victim_file.read_text(), "do not truncate or chmod")
            self.assertEqual(stat.S_IMODE(victim_file.stat().st_mode), 0o644)

    def test_bounded_transcript_discovery_respects_entry_cap(self):
        from unittest.mock import patch
        import antigravity_usage_scanner as scanner_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            brain_dir = base / "brain"
            for i in range(10):
                tpath = brain_dir / f"sess-{i}" / ".system_generated" / "logs" / "transcript.jsonl"
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_text(json.dumps({
                    "type": "USER_INPUT",
                    "created_at": "2026-09-08T01:00:00Z",
                    "tool_calls": [{"name": f"tool_{i}"}],
                }) + "\n")

            with patch.object(scanner_mod, "_MAX_BRAIN_ENTRIES_SCANNED", 3), \
                 patch.object(scanner_mod, "_MAX_TRANSCRIPT_FILES", 2):
                tools, _, _, _ = parse_transcripts(brain_dir, "2026-09-08", ["2026-09-08"], base_dir=base)
                self.assertLessEqual(len(tools), 2)


if __name__ == "__main__":
    unittest.main()
