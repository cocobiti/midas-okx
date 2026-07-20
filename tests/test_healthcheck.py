import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "healthcheck.py"
SPEC = importlib.util.spec_from_file_location("midas_healthcheck", SCRIPT)
healthcheck = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(healthcheck)


class HealthcheckTests(unittest.TestCase):
    def test_heartbeat_freshness(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat = Path(directory) / "heartbeat"
            heartbeat.touch()
            self.assertTrue(healthcheck.check_heartbeat(heartbeat, 10)[0])
            old = time.time() - 20
            __import__("os").utime(heartbeat, (old, old))
            self.assertFalse(healthcheck.check_heartbeat(heartbeat, 10)[0])

    def test_state_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            healthcheck.save_state(state_path, {"healthy": True})
            self.assertEqual(healthcheck.load_state(state_path), {"healthy": True})
            self.assertEqual(json.loads(state_path.read_text()), {"healthy": True})

    def test_failed_transition_notification_is_retried(self):
        previous = {"healthy": False, "notified_healthy": False}
        self.assertTrue(healthcheck.notification_needed(previous, True))
        previous["healthy"] = True
        self.assertTrue(healthcheck.notification_needed(previous, True))
        previous["notified_healthy"] = True
        self.assertFalse(healthcheck.notification_needed(previous, True))


if __name__ == "__main__":
    unittest.main()
