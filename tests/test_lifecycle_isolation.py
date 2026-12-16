import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from support import _load_module


class LifecycleIsolationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _load_module()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.data_dir = Path(self.temp_dir.name)
        with patch.object(
            self.module.StarTools, "get_data_dir", return_value=self.data_dir
        ):
            self.plugin = self.module.Main(None, {})

    def test_entrypoint_declares_terminate_for_astrbot_reload(self):
        # AstrBot 4.25 only calls lifecycle methods declared on the registered class.
        self.assertIn("terminate", self.module.Main.__dict__)

    async def test_legacy_steam_monitor_task_is_not_cancelled(self):
        release = asyncio.Event()

        class SteamUpdatePush:
            # Keep the path equal to exercise the class-name isolation guard.
            _data_dir = self.data_dir

            async def _poll_loop(self):
                await release.wait()

        old_plugin = SteamUpdatePush()
        task = asyncio.create_task(old_plugin._poll_loop())
        self.addAsyncCleanup(self._cancel_task, task)
        await asyncio.sleep(0)

        cancelled = self.plugin._cancel_legacy_poll_tasks()

        self.assertEqual(cancelled, 0)
        self.assertFalse(task.cancelled())
        if hasattr(task, "cancelling"):
            self.assertFalse(task.cancelling())
        release.set()
        await asyncio.wait_for(task, timeout=1)

    async def test_terminate_cancels_and_awaits_owned_background_tasks(self):
        cleanup_started = {
            "poll": asyncio.Event(),
            "app_name": asyncio.Event(),
            "llm_tool": asyncio.Event(),
        }
        finish_cleanup = asyncio.Event()
        client_closed = asyncio.Event()

        async def owned_work(name):
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started[name].set()
                await finish_cleanup.wait()

        class Client:
            async def aclose(self):
                client_closed.set()

        self.plugin._poll_task = asyncio.create_task(owned_work("poll"))
        app_name_task = asyncio.create_task(owned_work("app_name"))
        llm_tool_task = asyncio.create_task(owned_work("llm_tool"))
        self.plugin._app_name_inflight = {"730:schinese": app_name_task}
        self.plugin._active_llm_tool_tasks = {llm_tool_task}
        self.plugin._client = Client()
        await asyncio.sleep(0)

        terminate_task = asyncio.create_task(self.plugin.terminate())
        try:
            waiters = [
                asyncio.create_task(event.wait())
                for event in cleanup_started.values()
            ]
            done, pending = await asyncio.wait(waiters, timeout=1)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self.assertEqual(len(done), len(cleanup_started))
            self.assertFalse(terminate_task.done())
            self.assertFalse(client_closed.is_set())
        finally:
            finish_cleanup.set()
            if terminate_task.done():
                for task in (self.plugin._poll_task, app_name_task, llm_tool_task):
                    if not task.done():
                        task.cancel()
            await asyncio.gather(terminate_task, return_exceptions=True)
            await asyncio.gather(
                self.plugin._poll_task,
                app_name_task,
                llm_tool_task,
                return_exceptions=True,
            )

        self.assertTrue(self.plugin._poll_task.cancelled())
        self.assertTrue(app_name_task.cancelled())
        self.assertTrue(llm_tool_task.cancelled())
        self.assertTrue(client_closed.is_set())

    @staticmethod
    async def _cancel_task(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
