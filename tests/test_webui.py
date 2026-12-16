import base64
import importlib
import json
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from support import _load_module


class Config(dict):
    def save_config(self):
        self.saved = deepcopy(dict(self))


class WebUITest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.main = _load_module()
        self.web_module = importlib.import_module("alice_steam_tests.webui")
        self.request = importlib.import_module("astrbot.api.web").request
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(
            enable_push=True,
            steam_appids=["730"],
            steam_web_api_key="secret",
            subscription_settings={"sessions": []},
        )
        with patch.object(
            self.main.StarTools, "get_data_dir", return_value=Path(self.tmp.name)
        ):
            self.plugin = self.main.AliceSteamMonitor(None, self.config)
        self.webui = self.web_module.AliceSteamWebUI(self.plugin)

    async def test_settings_hide_secrets_and_write_flat_config(self):
        result = await self.webui.settings()
        data = result["payload"]["data"]
        self.assertEqual(data["secrets"]["steam_web_api_key"], True)
        self.assertEqual(data["groups"]["game_updates"]["values"]["steam_web_api_key"], "")

        self.request.payload = {
            "groups": {
                "game_updates": {
                    "steam_appids": ["730", "570"],
                    "steam_web_api_key": "",
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(self.config["steam_appids"], ["730", "570"])
        self.assertEqual(self.config["steam_web_api_key"], "secret")
        self.assertEqual(self.config["game_updates"]["steam_appids"], ["730", "570"])

    async def test_schema_groups_llm_controls_and_hides_advanced_fields(self):
        schema = self.webui._schema()
        self.assertIn("llm_tools", schema)
        tool_items = schema["llm_tools"]["items"]
        self.assertTrue(tool_items["llm_tools_enable"]["default"])
        self.assertFalse(tool_items["llm_subscription_write_enable"]["default"])
        self.assertTrue(schema["network_proxy"]["items"]["proxy_url"]["collapsed"])

    async def test_grouped_framework_config_is_saved_in_schema_groups(self):
        config = Config(
            basic_settings={"enable_push": True},
            game_updates={"steam_appids": ["730"], "steam_web_api_key": ""},
        )
        with patch.object(
            self.main.StarTools,
            "get_data_dir",
            return_value=Path(self.tmp.name) / "grouped-plugin-data",
        ):
            plugin = self.main.AliceSteamMonitor(None, config)
        webui = self.web_module.AliceSteamWebUI(plugin)
        self.request.payload = {
            "groups": {
                "basic_settings": {"enable_push": False},
                "game_updates": {"steam_appids": ["570"], "steam_web_api_key": ""},
            }
        }
        result = await webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        self.assertFalse(config["basic_settings"]["enable_push"])
        self.assertEqual(config["game_updates"]["steam_appids"], ["570"])
        self.assertNotIn("enable_push", config)
        self.assertNotIn("steam_appids", config)

    async def test_invalid_settings_roll_back_previous_group_changes(self):
        self.request.payload = {
            "groups": {
                "basic_settings": {"enable_push": False},
                "game_updates": {"steam_appids": ["not-an-appid"]},
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 400)
        self.assertTrue(self.config["enable_push"])
        self.assertNotIn("steam_appids", self.config["game_updates"] if "game_updates" in self.config else {})

    async def test_steam_store_and_workshop_links_are_normalized_to_ids(self):
        self.request.payload = {
            "groups": {
                "game_updates": {
                    "steam_appids": ["https://store.steampowered.com/app/570/Dota_2/"],
                },
                "workshop_updates": {
                    "workshop_item_ids": [
                        "https://steamcommunity.com/sharedfiles/filedetails/?id=123456789&searchtext=map"
                    ],
                },
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(self.config["steam_appids"], ["570"])
        self.assertEqual(
            self.config["workshop_updates"]["workshop_item_ids"], ["123456789"]
        )

    async def test_external_links_are_rejected_and_do_not_modify_config(self):
        self.request.payload = {
            "groups": {
                "game_updates": {
                    "steam_appids": ["https://example.com/app/570/"],
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 400)
        self.assertEqual(self.config["steam_appids"], ["730"])

    async def test_stale_settings_page_cannot_overwrite_new_config(self):
        settings = await self.webui.settings()
        revision = settings["payload"]["data"]["revision"]
        self.config["steam_appids"] = ["570"]
        self.request.payload = {
            "revision": revision,
            "groups": {"game_updates": {"steam_appids": ["440"]}},
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 409)
        self.assertEqual(self.config["steam_appids"], ["570"])

    async def test_dashboard_returns_subscription_and_calendar_summary(self):
        self.config["subscription_settings"] = {
            "sessions": [
                {
                    "__template_key": "session",
                    "label": "测试群",
                    "umo": "qq-a:GroupMessage:100",
                    "enabled": True,
                    "steam_appids": ["730"],
                    "workshop_item_ids": [],
                    "free_games_mode": "inherit",
                    "message_mode": "text",
                    "baseline_token": "preserve-me",
                }
            ]
        }
        result = await self.webui.dashboard()
        data = result["payload"]["data"]
        self.assertEqual(data["session_count"], 1)
        self.assertEqual(data["sessions"][0]["label"], "测试群")
        self.assertEqual(data["sessions"][0]["entry_index"], 0)
        self.assertEqual(data["sessions"][0]["target"], "qq-a:GroupMessage:•••")
        self.assertEqual(data["sessions"][0]["platform"], "qq-a")
        self.assertEqual(data["sessions"][0]["conversation_type"], "group")
        self.assertEqual(data["sessions"][0]["conversation_label"], "群聊")
        self.assertNotIn("100", json.dumps(data["sessions"][0], ensure_ascii=False))
        self.assertEqual(len(data["calendar"]), 7)

    async def test_dashboard_classifies_private_sessions_without_exposing_target_id(self):
        self.config["subscription_settings"] = {
            "sessions": [
                {
                    "label": "测试私聊",
                    "umo": "telegram:FriendMessage:user-12345",
                    "enabled": True,
                    "steam_appids": [],
                    "workshop_item_ids": [],
                    "free_games_mode": "inherit",
                    "message_mode": "inherit",
                }
            ]
        }
        result = await self.webui.dashboard()
        session = result["payload"]["data"]["sessions"][0]
        self.assertEqual(session["platform"], "telegram")
        self.assertEqual(session["conversation_type"], "private")
        self.assertEqual(session["conversation_label"], "私聊")
        self.assertNotIn("user-12345", json.dumps(session, ensure_ascii=False))

    async def test_games_endpoint_loads_automatic_name_map(self):
        empty_map = Path(self.tmp.name) / "missing-appid-map.json"
        with (
            patch.object(self.plugin, "_bundled_appid_map_path", return_value=empty_map),
            patch.object(self.plugin, "_appid_map_path", return_value=empty_map),
        ):
            result = await self.webui.games()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(result["payload"]["data"]["items"], [])

    async def test_session_settings_round_trip_hidden_baseline_token(self):
        self.config["subscription_settings"] = {
            "sessions": [
                {
                    "__template_key": "session",
                    "label": "测试群",
                    "umo": "qq-a:GroupMessage:100",
                    "enabled": True,
                    "steam_appids": ["730"],
                    "workshop_item_ids": [],
                    "free_games_mode": "inherit",
                    "message_mode": "text",
                    "baseline_token": "preserve-me",
                }
            ]
        }
        self.request.payload = {
            "groups": {
                "subscription_settings": {
                    "sessions": [
                        {
                            "__template_key": "session",
                            "label": "新备注",
                            "umo": "qq-a:GroupMessage:100",
                            "enabled": False,
                            "steam_appids": ["https://store.steampowered.com/app/570/Dota_2/"],
                            "workshop_item_ids": [
                                "https://steamcommunity.com/sharedfiles/filedetails/?id=123456789"
                            ],
                            "free_games_mode": "off",
                            "message_mode": "card",
                            "baseline_token": "preserve-me",
                        }
                    ]
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        saved = self.config["subscription_settings"]["sessions"][0]
        self.assertEqual(saved["steam_appids"], ["570"])
        self.assertEqual(saved["workshop_item_ids"], ["123456789"])
        self.assertEqual(saved["baseline_token"], "preserve-me")
        self.assertFalse(saved["enabled"])

    async def test_clear_secret_and_validate_command_configuration(self):
        self.request.payload = {
            "groups": {"game_updates": {"steam_web_api_key": ""}},
            "clear_secrets": ["steam_web_api_key"],
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(self.config["steam_web_api_key"], "")
        self.assertEqual(self.config.saved["steam_web_api_key"], "")

        self.request.payload = {
            "groups": {
                "manual_commands": {
                    "manual_query_game_command": ["查更新"],
                    "manual_query_workshop_command": ["查更新 工坊"],
                    "manual_query_free_games_history_command": ["免费游戏"],
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 400)
        self.assertNotIn("manual_query_game_command", self.config)

    async def test_manual_name_override_is_persisted_separately_and_removed(self):
        self.request.payload = {
            "appid": "730",
            "language": "schinese",
            "name": "反恐精英",
        }
        result = await self.webui.save_game()
        self.assertEqual(result["status_code"], 200)
        manual_map = json.loads(self.plugin._manual_appid_name_map_path.read_text(encoding="utf-8"))
        self.assertEqual(manual_map["730"]["schinese"], "反恐精英")
        self.assertNotIn("730", self.plugin._auto_appid_name_map or {})

        self.request.payload = {
            "appid": "730",
            "language": "schinese",
            "delete": True,
        }
        result = await self.webui.save_game()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(
            json.loads(self.plugin._manual_appid_name_map_path.read_text(encoding="utf-8")),
            {},
        )

    async def test_cover_routes_use_astrbot_parameter_syntax_and_paths_are_confined(self):
        registrations = []

        class Context:
            def register_web_api(self, *args):
                registrations.append(args)

        self.plugin.context = Context()
        self.webui.register()
        prefix = "/astrbot_plugin_alice_steam"
        self.assertIn(f"{prefix}/covers/<appid>", [route[0] for route in registrations])
        self.assertIn(f"{prefix}/covers/<appid>/delete", [route[0] for route in registrations])

        self.plugin._app_header_dir.mkdir(parents=True, exist_ok=True)
        image_data = b"cover"
        (self.plugin._app_header_dir / "730.jpg").write_bytes(image_data)
        result = await self.webui.cover_image("730")
        self.assertEqual(result["status_code"], 200)
        payload = result["payload"]["data"]
        self.assertEqual(payload["content_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(payload["base64"]), image_data)

    async def test_cover_image_rejects_invalid_missing_and_oversized_files(self):
        self.plugin._app_header_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin._app_header_dir / "123.jpg").write_bytes(b"x" * 6_000_001)

        invalid_appid = await self.webui.cover_image("../123")
        missing = await self.webui.cover_image("456")
        oversized = await self.webui.cover_image("123")

        self.assertEqual(invalid_appid["status_code"], 400)
        self.assertEqual(missing["status_code"], 404)
        self.assertEqual(oversized["status_code"], 413)

    async def test_cover_image_reports_read_errors(self):
        self.plugin._app_header_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin._app_header_dir / "730.jpg").write_bytes(b"cover")
        with patch.object(Path, "read_bytes", side_effect=OSError("disk unavailable")):
            result = await self.webui.cover_image("730")
        self.assertEqual(result["status_code"], 500)

    def test_plugin_initialization_registers_all_web_api_routes(self):
        registrations = []
        llm_tools = []

        class ToolManager:
            def remove_func(self, name):
                llm_tools[:] = [tool for tool in llm_tools if tool.name != name]

        manager = ToolManager()
        context = type(
            "Context",
            (),
            {
                "register_web_api": lambda _self, *args: registrations.append(args),
                "add_llm_tools": lambda _self, *tools: llm_tools.extend(tools),
                "get_llm_tool_manager": lambda _self: manager,
            },
        )()
        with patch.object(
            self.main.StarTools,
            "get_data_dir",
            return_value=Path(self.tmp.name) / "plugin-data",
        ):
            plugin = self.main.AliceSteamMonitor(context, self.config)
        routes = {(route[0], tuple(route[2])) for route in registrations}
        prefix = "/astrbot_plugin_alice_steam"
        self.assertIn((f"{prefix}/dashboard", ("GET",)), routes)
        self.assertIn((f"{prefix}/settings", ("GET",)), routes)
        self.assertIn((f"{prefix}/settings", ("POST",)), routes)
        self.assertIn((f"{prefix}/games", ("GET",)), routes)
        self.assertIn((f"{prefix}/games", ("POST",)), routes)
        self.assertIn((f"{prefix}/covers", ("GET",)), routes)
        self.assertIn((f"{prefix}/covers/<appid>", ("GET",)), routes)
        self.assertIn((f"{prefix}/covers/<appid>/delete", ("POST",)), routes)
        self.assertIn((f"{prefix}/poll/trigger", ("POST",)), routes)
        self.assertIn((f"{prefix}/resolve-names", ("POST",)), routes)
        self.assertIn((f"{prefix}/metadata/refresh", ("POST",)), routes)
        self.assertEqual(
            {tool.name for tool in llm_tools},
            {
                "alice_steam_query_updates",
                "alice_steam_free_games",
                "alice_steam_subscriptions",
            },
        )
        plugin.config["llm_tools"] = {"llm_tools_enable": False}
        plugin._sync_llm_tools()
        self.assertEqual(llm_tools, [])
        plugin.config["llm_tools"]["llm_tools_enable"] = True
        plugin._sync_llm_tools()
        self.assertEqual(len(llm_tools), 3)

    async def test_webui_resume_rotates_baseline_token(self):
        self.config["subscription_settings"] = {
            "sessions": [
                {
                    "__template_key": "session",
                    "label": "暂停中的群",
                    "umo": "qq-a:GroupMessage:100",
                    "enabled": False,
                    "steam_appids": ["730"],
                    "workshop_item_ids": [],
                    "free_games_mode": "inherit",
                    "message_mode": "inherit",
                    "baseline_token": "old-token",
                }
            ]
        }
        self.request.payload = {
            "groups": {
                "subscription_settings": {
                    "sessions": [
                        {
                            "__template_key": "session",
                            "label": "暂停中的群",
                            "umo": "qq-a:GroupMessage:100",
                            "enabled": True,
                            "steam_appids": ["730"],
                            "workshop_item_ids": [],
                            "free_games_mode": "inherit",
                            "message_mode": "inherit",
                            "baseline_token": "old-token",
                        }
                    ]
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        saved = self.config["subscription_settings"]["sessions"][0]
        self.assertTrue(saved["enabled"])
        self.assertNotEqual(saved["baseline_token"], "old-token")
        self.assertTrue(bool(saved["baseline_token"]))

    async def test_llm_prompt_allows_long_text_and_render_limits_reject_invalid(self):
        self.request.payload = {
            "groups": {
                "content_processing": {
                    "llm_prompt": "x" * 3500,
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(len(self.config["content_processing"]["llm_prompt"]), 3500)

        self.request.payload = {
            "groups": {
                "rendering_and_performance": {
                    "prefetch_image_concurrency": 0,
                }
            }
        }
        result = await self.webui.save_settings()
        self.assertEqual(result["status_code"], 400)

    async def test_trigger_poll_and_resolve_names_endpoints(self):
        self.plugin._poll_once = lambda: None

        async def _fake_poll():
            return None

        self.plugin._poll_once = _fake_poll
        res = await self.webui.trigger_poll()
        self.assertEqual(res["status_code"], 200)
        self.assertTrue(res["payload"]["data"]["triggered"])
        if self.plugin._manual_poll_task is not None:
            await self.plugin._manual_poll_task

        async def _fake_resolve(appids):
            return {aid: f"Game {aid}" for aid in appids}

        self.plugin._resolve_app_names = _fake_resolve
        self.plugin._ensure_http_client = _fake_poll
        self.request.payload = {
            "appids": ["730", "https://store.steampowered.com/app/570/Dota_2/", "bad"]
        }
        res = await self.webui.resolve_names()
        self.assertEqual(res["status_code"], 200)
        self.assertEqual(
            res["payload"]["data"]["names"],
            {"730": "Game 730", "570": "Game 570"},
        )

    async def test_refresh_metadata_and_cached_group_workshop_names(self):
        self.config["subscription_settings"] = {
            "sessions": [
                {
                    "__template_key": "session",
                    "label": "",
                    "umo": "qq-a:GroupMessage:100",
                    "enabled": True,
                    "steam_appids": ["2742830"],
                    "workshop_item_ids": ["2893332653"],
                    "free_games_mode": "inherit",
                    "message_mode": "inherit",
                }
            ]
        }

        async def _fake_group_name(umo, force=False):
            self.plugin._remember_session_group_name(umo, "爱丽丝测试群")
            return "爱丽丝测试群"

        async def _fake_game_meta(appids, refresh_covers=True, force=False):
            cache = self.plugin._load_name_cache()
            cache["2742830:schinese"] = "演示游戏"
            self.plugin._save_name_cache()
            return {"names": {"2742830": "演示游戏"}, "covers": {"2742830": False}}

        async def _fake_ws_names(item_ids, force=False):
            self.plugin._remember_workshop_meta("2893332653", "演示工坊模组", "2742830")
            return {"2893332653": {"title": "演示工坊模组", "consumer_app_id": "2742830"}}

        self.plugin._resolve_group_name = _fake_group_name
        self.plugin._refresh_game_metadata = _fake_game_meta
        self.plugin._resolve_workshop_names = _fake_ws_names

        self.request.payload = {"session_index": 0, "force": True}
        res = await self.webui.refresh_metadata()
        self.assertEqual(res["status_code"], 200)
        payload = res["payload"]["data"]
        self.assertEqual(payload["group_names"]["0"], "爱丽丝测试群")
        self.assertEqual(payload["games"]["2742830"], "演示游戏")
        self.assertEqual(payload["workshop"]["2893332653"]["title"], "演示工坊模组")

        dash = await self.webui.dashboard()
        ddata = dash["payload"]["data"]
        self.assertEqual(ddata["sessions"][0]["group_name"], "爱丽丝测试群")
        self.assertEqual(ddata["workshop_meta"]["2893332653"]["title"], "演示工坊模组")
        self.assertNotIn("100", json.dumps(ddata["sessions"][0], ensure_ascii=False))

        games_res = await self.webui.games()
        items = {item["appid"]: item["name"] for item in games_res["payload"]["data"]["items"]}
        self.assertEqual(items.get("2742830"), "演示游戏")


if __name__ == "__main__":
    unittest.main()
