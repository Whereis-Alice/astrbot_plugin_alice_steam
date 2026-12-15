from __future__ import annotations

import importlib
import json
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

from support import _load_module


def _load_tools():
    _load_module()
    api = sys.modules["astrbot.api"]
    if not hasattr(api, "FunctionTool"):
        api.FunctionTool = type("FunctionTool", (), {})
    return importlib.import_module("alice_steam_tests.llm_tools")


class LlmToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools = _load_tools()
        self.umo = "qq-a:GroupMessage:100"
        self.profile = SimpleNamespace(
            games=("730", "570"),
            workshop=("12345",),
            free_games=True,
            enabled=True,
            mode="text",
        )
        self.calls = []
        self.plugin = SimpleNamespace()
        self.plugin._cfg = lambda key, default=None: {
            "llm_tools_enable": True,
            "llm_subscription_write_enable": True,
            "enable_push": True,
        }.get(key, default)
        self.plugin._subscription_target = lambda raw: SimpleNamespace(umo=raw)
        self.plugin._resolve_subscriptions = lambda: {self.umo: self.profile}
        self.plugin._ensure_http_client = self.noop
        self.plugin._get_max_days = lambda: 3
        self.plugin._filter_recent_days = lambda items, days: list(items)
        self.plugin._resolve_app_names = self.resolve_names
        self.plugin._fetch_news_for_appids = self.fetch_games
        self.plugin._fetch_workshop_news_items = self.fetch_workshop
        self.plugin._subscription_summary = lambda profile: "当前会话订阅状态"
        self.plugin._subscription_can_edit = self.can_edit
        self.plugin._subscription_command = self.subscription_command
        self.plugin._free_games_enabled = lambda: True
        self.plugin._get_free_games_calendar = lambda: [{"date": "2026-12-01", "items": []}]
        self.plugin._fetch_free_game_items = self.fetch_free_games
        self.plugin._stop_event = SimpleNamespace(is_set=lambda: False)
        self.plugin._is_current_poll_instance = lambda: True
        self.event = SimpleNamespace(unified_msg_origin=self.umo, message_str="")
        self.context = SimpleNamespace(context=SimpleNamespace(event=self.event))

    @staticmethod
    async def noop():
        return None

    async def resolve_names(self, appids):
        self.calls.append(("names", list(appids)))
        return {appid: f"Game {appid}" for appid in appids}

    async def fetch_games(self, appids, count, *, only_today, **kwargs):
        self.calls.append(("games", list(appids), count, only_today))
        item = SimpleNamespace(
            title="Patch Notes",
            date=int(datetime.now().timestamp()),
            url="https://store.steampowered.com/news/1",
            contents="Changed balance and fixed a bug.",
        )
        return {appid: [item] for appid in appids}, set()

    async def fetch_workshop(self, ids):
        self.calls.append(("workshop", list(ids)))
        return [SimpleNamespace(
            gid="12345:2",
            title="Workshop update",
            date=int(datetime.now().timestamp()),
            url="https://steamcommunity.com/sharedfiles/filedetails/?id=12345",
            contents="Updated item details.",
        )]

    async def fetch_free_games(self):
        self.calls.append(("free_games",))
        return [SimpleNamespace(
            title="Free Game",
            date=int(datetime.now().timestamp()),
            url="https://store.steampowered.com/app/730",
            contents="Ends soon.",
        )]

    async def can_edit(self, event, target_umo):
        self.calls.append(("permission", target_umo))
        return bool(getattr(event, "can_edit", False))

    async def subscription_command(self, event, raw):
        self.calls.append(("edit", raw))
        return "已保存"

    def tool_context(self, umo=None):
        event = self.event
        if umo is not None:
            event = SimpleNamespace(unified_msg_origin=umo, message_str="")
        return SimpleNamespace(context=SimpleNamespace(event=event))

    async def test_game_updates_are_limited_to_current_subscription(self):
        tool = self.tools.AliceSteamQueryUpdatesTool(plugin=self.plugin)
        result = json.loads(await tool.call(self.context, source="games"))
        self.assertIn(("games", ["730", "570"], 50, False), self.calls)
        self.assertIn(("names", ["730", "570"]), self.calls)
        self.assertEqual(result["games"][0]["appid"], "730")
        self.assertIn("Patch Notes", result["games"][0]["updates"][0]["title"])
        self.assertEqual(result["session_umo"], self.umo)

    async def test_workshop_query_uses_only_session_items(self):
        tool = self.tools.AliceSteamQueryUpdatesTool(plugin=self.plugin)
        result = json.loads(await tool.call(self.context, source="workshop"))
        self.assertIn(("workshop", ["12345"]), self.calls)
        self.assertEqual(result["workshop"][0]["published_file_id"], "12345")
        self.assertFalse(any(call[0] == "games" for call in self.calls))

    async def test_query_rejects_unsubscribed_or_paused_sessions(self):
        tool = self.tools.AliceSteamQueryUpdatesTool(plugin=self.plugin)
        result = json.loads(await tool.call(self.tool_context("qq-a:GroupMessage:other")))
        self.assertIn("尚未订阅", result["error"])
        self.assertFalse(self.calls)

        self.profile.enabled = False
        result = json.loads(await tool.call(self.context))
        self.assertIn("已暂停", result["error"])
        self.assertFalse(self.calls)

    async def test_free_games_query_returns_live_items_and_local_history(self):
        tool = self.tools.AliceSteamFreeGamesTool(plugin=self.plugin)
        result = json.loads(await tool.call(self.context))
        self.assertEqual(result["current"][0]["title"], "Free Game")
        self.assertEqual(result["last_7_days"][0]["date"], "2026-12-01")
        self.assertIn(("free_games",), self.calls)

    async def test_subscription_view_and_write_gate(self):
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.assertEqual(await tool.call(self.context), "当前会话订阅状态")

        self.plugin._cfg = lambda key, default=None: {
            "llm_tools_enable": True,
            "llm_subscription_write_enable": False,
            "enable_push": True,
        }.get(key, default)
        result = await tool.call(self.context, action="add_game", ids=["730"])
        self.assertIn("已关闭", result)
        self.assertFalse(any(call[0] == "edit" for call in self.calls))

    async def test_subscription_write_needs_user_request_and_current_chat_permission(self):
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.event.can_edit = True
        self.event.message_str = "请查看游戏更新"
        result = await tool.call(self.context, action="add_game", ids=["730"])
        self.assertIn("明确订阅操作", result)
        self.assertFalse(any(call[0] == "edit" for call in self.calls))

        self.event.message_str = "请在本群订阅游戏 730"
        result = await tool.call(self.context, action="add_game", ids=["730"])
        self.assertEqual(result, "已保存")
        self.assertIn(("edit", "添加 游戏 730"), self.calls)

        self.event.can_edit = False
        self.event.message_str = "请删除游戏 730"
        result = await tool.call(self.context, action="remove_game", ids=["730"])
        self.assertIn("权限不足", result)
        self.assertFalse(any(call == ("edit", "删除 游戏 730") for call in self.calls))

    async def test_subscription_tool_does_not_accept_target_umo(self):
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.assertNotIn("umo", tool.parameters["properties"])

    async def test_subscription_resume_works_for_paused_profile(self):
        self.profile.enabled = False
        self.event.can_edit = True
        self.event.message_str = "请恢复本群 Steam 监控推送"
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.assertEqual(await tool.call(self.context, action="resume"), "已保存")
        self.assertIn(("edit", "恢复"), self.calls)

    async def test_negation_and_id_substring_do_not_trigger_writes(self):
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.event.can_edit = True
        for text in ("不要订阅游戏 730", "如果订阅游戏 730 会怎样", "取消订阅游戏 730", "请订阅游戏 17301"):
            self.event.message_str = text
            result = await tool.call(self.context, action="add_game", ids=["730"])
            self.assertIn("未检测到", result)
        self.assertFalse(any(call[0] == "edit" for call in self.calls))

    async def test_disabled_plugin_and_tools_reject_even_subscription_view(self):
        tool = self.tools.AliceSteamSubscriptionsTool(plugin=self.plugin)
        self.plugin._cfg = lambda key, default=None: False if key == "enable_push" else default
        self.assertIn("已停用", await tool.call(self.context))
        self.plugin._cfg = lambda key, default=None: False if key == "llm_tools_enable" else default
        self.assertIn("已关闭", await tool.call(self.context))

    def test_large_result_remains_valid_json(self):
        result = json.loads(self.tools._json_result({"large": "a" * 20000}))
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
