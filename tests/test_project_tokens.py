import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pmq.dashboard import usage_panel
from pmq.store import QueueStore
from pmq.usage import count_tokens, hourly_usage, utc_hour


class ProjectTokensTest(unittest.TestCase):
    def test_counters_follow_provider_semantics(self):
        codex = {
            "input_tokens": 50,
            "cached_input_tokens": 40,
            "output_tokens": 8,
            "reasoning_output_tokens": 5,
        }
        self.assertEqual(count_tokens({"type": "turn.completed", "usage": codex}), 58)
        tokens = {
            "input": 2,
            "output": 3,
            "reasoning": 4,
            "cache": {"read": 8, "write": 1},
        }
        step = {"type": "step_finish", "part": {"tokens": tokens}}
        self.assertEqual(count_tokens(step), 18)
        tokens["total"] = 19
        self.assertEqual(count_tokens(step), 19)
        self.assertIsNone(count_tokens({"type": "turn.completed", "usage": {}}))
        self.assertIsNone(
            count_tokens({"type": "step_start", "part": {"tokens": tokens}})
        )

    def test_history_live_growth_focus_and_missing_data(self):
        with tempfile.TemporaryDirectory() as tmp, QueueStore(":memory:") as store:
            root = Path(tmp)
            config = {"paths": {"logs": tmp, "runs": tmp}}
            store.create_task("alpha", "Plan")
            store.create_task("beta", "Review")
            now = datetime.now(UTC)
            current_hour = utc_hour(now)
            previous = current_hour - timedelta(hours=2)
            timestamp = int(previous.timestamp() * 1000)
            log = root / "Q1-triage-1.json"
            event = {
                "type": "step_finish",
                "timestamp": timestamp,
                "part": {"tokens": {"total": 12}},
            }
            log.write_text(json.dumps(event) + "\n")
            (root / "Q1-r3-review-2.json").write_text("invalid\n")
            (root / "Q2-triage-3.json").write_text(
                '{"type":"turn.completed","usage":{"input_tokens":9,"output_tokens":1}}\n'
            )
            obsolete = root / "Q2-triage-4.json"
            obsolete.write_bytes(log.read_bytes())
            expired = (now - timedelta(days=10)).timestamp()
            os.utime(obsolete, (expired, expired))
            hours, totals, missing = hourly_usage(store, config, now=now)
            self.assertEqual(hours[-1], current_hour)
            self.assertEqual(len(hours), 24)
            self.assertEqual(totals["alpha"], {previous: 12})
            self.assertEqual(totals["beta"], {current_hour: 10})
            self.assertEqual(missing, {"alpha": {current_hour}})
            with log.open("a") as out:
                out.write(json.dumps(event) + "\n")
            self.assertEqual(
                hourly_usage(store, config, now=now)[1]["alpha"][previous], 24
            )
            chart = usage_panel(store, config, "alpha", ["alpha", "beta", "unmetered"])
            self.assertIn("24 reported tokens", chart)
            self.assertNotIn("10 reported tokens", chart)
            self.assertIn("No reports in this window for unmetered", chart)
            self.assertIn("Some calls lack usage reports for alpha.", chart)

    def test_hour_boundary_week_window_and_retired_project(self):
        with tempfile.TemporaryDirectory() as tmp, QueueStore(":memory:") as store:
            config = {
                "paths": {"logs": tmp, "runs": tmp},
                "dashboard": {"hidden_projects": ["archived-project"]},
            }
            store.create_task("example-project", "Active")
            store.create_task("archived-project", "Retired")
            now = datetime(2026, 11, 20, 1, 15, tzinfo=UTC)
            times = [
                now.replace(hour=0, minute=59),
                now.replace(minute=0),
                now - timedelta(days=2),
            ]
            raw = "".join(
                json.dumps(
                    {
                        "type": "step_finish",
                        "timestamp": int(stamp.timestamp() * 1000),
                        "part": {"tokens": {"total": 8}},
                    }
                )
                + "\n"
                for stamp in times
            )
            for task_id in ("Q1", "Q2"):
                path = Path(tmp) / f"{task_id}-triage-1.json"
                path.write_text(raw)
                os.utime(path, (now.timestamp(), now.timestamp()))
            for length, expected in [(24, 16), (168, 24)]:
                buckets, totals, missing = hourly_usage(
                    store, config, now=now, hours=length
                )
                self.assertEqual(len(buckets), length)
                self.assertEqual(set(totals), {"example-project"})
                self.assertEqual(totals["example-project"][buckets[-2]], 8)
                self.assertEqual(totals["example-project"][buckets[-1]], 8)
                self.assertEqual(sum(totals["example-project"].values()), expected)
                self.assertEqual(missing, {})
