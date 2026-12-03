import unittest
from unittest.mock import Mock, patch

from pmq.sessions import supervise_services, tick


class SessionTest(unittest.TestCase):
    def test_supervisor_starts_only_enabled_idle_workers(self):
        config = {"sessions": {"supervised_services": ["example.service"]}}
        for enabled, active, start in [
            ("enabled", "inactive", True),
            ("enabled", "active", False),
            ("enabled", "activating", False),
            ("enabled", "failed", False),
            ("disabled", "inactive", False),
        ]:
            with (
                self.subTest(enabled=enabled, active=active),
                patch("pmq.sessions.subprocess.run") as run,
            ):
                run.return_value.stdout = (
                    f"UnitFileState={enabled}\nActiveState={active}\n"
                )
                supervise_services(config)
                self.assertEqual(run.call_count, 2 if start else 1)
                if start:
                    self.assertEqual(
                        run.call_args.args[0],
                        [
                            "systemctl",
                            "--user",
                            "start",
                            "--no-block",
                            "--",
                            "example.service",
                        ],
                    )

    def test_paused_wake_skips_worker_supervision(self):
        store = Mock()
        store.get_meta.return_value = "1"
        with patch("pmq.sessions.supervise_services") as supervise:
            tick(store, {"sessions": {"supervised_services": ["example.service"]}})
            supervise.assert_not_called()
