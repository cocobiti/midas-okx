import asyncio
import logging
import unittest

from core.tasks import BackgroundTaskManager


class TaskManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_task_is_removed(self):
        manager = BackgroundTaskManager()

        async def work():
            await asyncio.sleep(0)
            return 42

        task = manager.create(work(), name="test-work")
        self.assertEqual(await task, 42)
        await asyncio.sleep(0)
        self.assertEqual(manager.count, 0)

    async def test_failure_is_consumed_and_logged(self):
        logger = logging.getLogger("test-background-tasks")
        manager = BackgroundTaskManager(logger)

        async def fail():
            raise RuntimeError("expected")

        with self.assertLogs(logger, level="ERROR") as captured:
            manager.create(fail(), name="test-failure")
            await asyncio.sleep(0.01)
        self.assertIn("test-failure", " ".join(captured.output))
        self.assertEqual(manager.count, 0)

    async def test_drain_cancels_long_running_tasks(self):
        manager = BackgroundTaskManager()
        cancelled = asyncio.Event()

        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        manager.create(work(), name="long-running")
        await asyncio.sleep(0)
        await manager.drain(timeout=0)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(manager.count, 0)


if __name__ == "__main__":
    unittest.main()
