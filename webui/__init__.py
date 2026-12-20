from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from astrbot.api.web import error_response, json_response, request


_SECRET_KEYS = {"steam_web_api_key", "proxy_url"}
_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")
_APPID_RE = re.compile(r"^[0-9]{1,12}$")
_PLUGIN_ID = "astrbot_plugin_alice_steam"


class AliceSteamWebUI:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self.schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"

    def register(self) -> None:
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/dashboard",
            self.dashboard,
            ["GET"],
            "Alice Steam monitor dashboard",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/settings",
            self.settings,
            ["GET"],
            "Alice Steam monitor settings",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/settings",
            self.save_settings,
            ["POST"],
            "Save Alice Steam monitor settings",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/games",
            self.games,
            ["GET"],
            "Alice Steam game name mappings",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/games",
            self.save_game,
            ["POST"],
            "Save Alice Steam game name mapping",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/covers",
            self.covers,
            ["GET"],
            "Alice Steam cached game covers",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/covers/<appid>",
            self.cover_image,
            ["GET"],
            "Alice Steam cached game cover",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/covers/<appid>/delete",
            self.delete_cover,
            ["POST"],
            "Delete an Alice Steam cached game cover",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/workshop-covers/<item_id>",
            self.workshop_cover_image,
            ["GET"],
            "Alice Steam cached workshop cover",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/poll/trigger",
            self.trigger_poll,
            ["POST"],
            "Trigger an immediate Alice Steam poll cycle",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/resolve-names",
            self.resolve_names,
            ["POST"],
            "Resolve Steam game names for AppIDs",
        )
        self.plugin.context.register_web_api(
            f"/{_PLUGIN_ID}/metadata/refresh",
            self.refresh_metadata,
            ["POST"],
            "Refresh group names, Steam game names/covers, and workshop titles",
        )

    def _schema(self) -> dict[str, Any]:
        try:
            data = json.loads(self.schema_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Unable to load plugin configuration schema: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("Plugin configuration schema must be a JSON object")
        return data

    def _groups(self) -> dict[str, Any]:
        schema = self._schema()
        groups: dict[str, Any] = {}
        for group_name, group_schema in schema.items():
            if not isinstance(group_schema, dict) or not isinstance(
                group_schema.get("items"), dict
            ):
                continue
            group_schema_items = group_schema["items"]
            if group_name == "subscription_settings":
                raw_group = self.plugin.config.get(group_name, {})
                raw_group = raw_group if isinstance(raw_group, dict) else {}
                sessions = raw_group.get("sessions", [])
                if not isinstance(sessions, list):
                    sessions = []
                group_values = {"sessions": deepcopy(sessions)}
            else:
                group_values = {}
                for key, item_schema in group_schema_items.items():
                    if not isinstance(item_schema, dict) or item_schema.get("invisible"):
                        continue
                    group_values[key] = deepcopy(
                        self.plugin._cfg(key, item_schema.get("default"))
                    )
            groups[group_name] = {
                "description": group_schema.get("description", group_name),
                "hint": group_schema.get("hint", ""),
                "items": group_schema_items,
                "values": group_values,
            }
        return groups

    async def dashboard(self):
        await self._warm_missing_group_names()
        sessions = self._session_summaries()
        global_appids = self.plugin._normalize_appids(
            self.plugin._cfg("steam_appids", [])
        )
        global_workshop = self.plugin._normalize_workshop_item_ids(
            self.plugin._cfg("workshop_item_ids", [])
        )
        runtime = deepcopy(self.plugin._webui_poll_state)
        workshop_meta = {}
        if hasattr(self.plugin, "_load_workshop_meta_cache"):
            raw_ws_cache = self.plugin._load_workshop_meta_cache()
            ws_cover_dir = getattr(self.plugin, "_workshop_cover_dir", None)
            for wid, meta in raw_ws_cache.items():
                if isinstance(meta, dict) and meta.get("title"):
                    workshop_meta[str(wid)] = {
                        "title": str(meta.get("title") or "").strip(),
                        "consumer_app_id": str(meta.get("consumer_app_id") or "").strip(),
                        "has_cover": bool(ws_cover_dir is not None and (ws_cover_dir / f"{wid}.jpg").is_file()),
                    }
        return json_response(
            {
                "data": {
                    "enabled": bool(self.plugin._cfg("enable_push", True)),
                    "global": {
                        "game_count": len(global_appids),
                        "workshop_count": len(global_workshop),
                        "workshop_enabled": self.plugin._workshop_enabled(),
                        "free_games_enabled": self.plugin._free_games_enabled(),
                        "proxy_mode": str(self.plugin._cfg("proxy_mode", "system")),
                        "poll_start_time": str(self.plugin._cfg("poll_start_time", "06:00")),
                        "poll_interval_sec": int(self.plugin._get_poll_interval_sec()),
                    },
                    "sessions": sessions,
                    "session_count": len(sessions),
                    "enabled_session_count": sum(
                        1 for session in sessions if session["enabled"]
                    ),
                    "uses_global": not sessions,
                    "runtime": runtime,
                    "calendar": self.plugin._get_free_games_calendar(),
                    "free_games_enabled": self.plugin._free_games_enabled(),
                    "workshop_meta": workshop_meta,
                }
            }
        )

    async def _warm_missing_group_names(self) -> None:
        if not hasattr(self.plugin, "_resolve_group_name"):
            return
        group = self.plugin.config.get("subscription_settings", {})
        entries = group.get("sessions", []) if isinstance(group, dict) else []
        if not isinstance(entries, list):
            return
        missing_umos: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            umo = str(entry.get("umo") or "").strip()
            parts = umo.split(":", 2)
            if len(parts) == 3 and parts[1] == "GroupMessage":
                if not self.plugin._get_cached_group_name(umo) and umo not in missing_umos:
                    missing_umos.append(umo)
        if not missing_umos:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    *(self.plugin._resolve_group_name(umo, force=False) for umo in missing_umos[:10]),
                    return_exceptions=True,
                ),
                timeout=3.0,
            )
        except Exception:
            pass

    def _session_summaries(self) -> list[dict[str, Any]]:
        group = self.plugin.config.get("subscription_settings", {})
        entries = group.get("sessions", []) if isinstance(group, dict) else []
        if not isinstance(entries, list):
            return []
        summaries: list[dict[str, Any]] = []
        for entry_index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            umo = str(entry.get("umo") or "").strip()
            parts = umo.split(":", 2)
            message_type = parts[1] if len(parts) == 3 else ""
            conversation_type = {
                "GroupMessage": "group",
                "FriendMessage": "private",
                "PrivateMessage": "private",
            }.get(message_type, "other")
            target = (
                f"{parts[0]}:{message_type}:•••"
                if len(parts) == 3
                else "会话标识无效"
            )
            try:
                self.plugin._subscription_entry_values(entry)
                valid = True
            except ValueError:
                valid = False
            group_name = (
                self.plugin._get_cached_group_name(umo)
                if hasattr(self.plugin, "_get_cached_group_name")
                else ""
            )
            summaries.append(
                {
                    "entry_index": entry_index,
                    "label": str(entry.get("label") or "").strip()[:80],
                    "group_name": group_name,
                    "target": target,
                    "platform": parts[0] if len(parts) == 3 else "unknown",
                    "conversation_type": conversation_type,
                    "conversation_label": {
                        "group": "群聊",
                        "private": "私聊",
                        "other": "其他会话",
                    }[conversation_type],
                    "enabled": bool(entry.get("enabled", True)),
                    "game_count": len(
                        self.plugin._normalize_appids(entry.get("steam_appids", []))
                    ),
                    "workshop_count": len(
                        self.plugin._normalize_workshop_item_ids(
                            entry.get("workshop_item_ids", [])
                        )
                    ),
                    "free_games_mode": str(entry.get("free_games_mode", "inherit")),
                    "message_mode": str(entry.get("message_mode", "inherit")),
                    "valid": valid,
                }
            )
        return summaries

    async def settings(self):
        try:
            groups = self._groups()
        except RuntimeError as exc:
            return error_response(str(exc), status_code=500)
        secrets = {
            key: bool(self.plugin._cfg(key, ""))
            for key in _SECRET_KEYS
        }
        for group in groups.values():
            for key in _SECRET_KEYS:
                if key in group["values"]:
                    group["values"][key] = ""
        return json_response({"data": {"groups": groups, "secrets": secrets, "revision": self._config_revision()}})

    def _config_revision(self) -> str:
        payload = json.dumps(dict(self.plugin.config), sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def save_settings(self):
        body = await request.json(default={})
        if not isinstance(body, dict) or not isinstance(body.get("groups"), dict):
            return error_response("请求配置格式无效")
        if not hasattr(self.plugin, "_subscription_edit_lock"):
            self.plugin._subscription_edit_lock = asyncio.Lock()
        async with self.plugin._subscription_edit_lock:
            if body.get("revision") is not None and body["revision"] != self._config_revision():
                return error_response("配置已被其他页面或指令修改，请重新载入后再保存", status_code=409)
            snapshot = deepcopy(dict(self.plugin.config))
            try:
                schema = self._schema()
                groups = body["groups"]
                unknown_groups = set(groups) - set(schema)
                if unknown_groups:
                    return error_response("包含未知配置组")
                for group_name, values in groups.items():
                    if group_name == "subscription_settings":
                        self._validate_sessions(values)
                        continue
                    group_schema = schema.get(group_name)
                    if (
                        not isinstance(values, dict)
                        or not isinstance(group_schema, dict)
                        or not isinstance(group_schema.get("items"), dict)
                    ):
                        raise ValueError(f"{group_name} 配置格式无效")
                    self._validate_group(group_name, values, group_schema["items"], body)
                self._apply_secret_changes(body)
                self.plugin.config.save_config()
                sync_tools = getattr(self.plugin, "_sync_llm_tools", None)
                if callable(sync_tools):
                    sync_tools()
            except (ValueError, TypeError) as exc:
                self._restore_config(snapshot)
                return error_response(str(exc))
            except Exception as exc:
                self._restore_config(snapshot)
                self.plugin._log_warn("webui", "configuration save failed", error=exc)
                return error_response("配置保存失败，原配置已恢复", status_code=500)
            return json_response({"data": {"saved": True, "revision": self._config_revision()}})

    def _restore_config(self, snapshot: dict[str, Any]) -> None:
        try:
            self.plugin.config.clear()
            self.plugin.config.update(snapshot)
        except Exception as exc:
            self.plugin._log_warn("webui", "configuration rollback failed", error=exc)

    def _set_group(self, group_name: str, values: dict[str, Any]) -> None:
        previous = self.plugin.config.get(group_name, {})
        merged = dict(previous) if isinstance(previous, dict) else {}
        merged.update(deepcopy(values))
        self.plugin.config[group_name] = merged

    def _set_config_value(self, group_name: str, key: str, value: Any) -> None:
        self._set_group(group_name, {key: value})
        if key in self.plugin.config:
            self.plugin.config[key] = deepcopy(value)

    def _validate_group(
        self,
        group_name: str,
        values: dict[str, Any],
        item_schemas: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        unknown = set(values) - {
            key
            for key, item in item_schemas.items()
            if isinstance(item, dict) and not item.get("invisible")
        }
        if unknown:
            raise ValueError(f"{group_name} 包含未知配置项")
        for key, value in values.items():
            item_schema = item_schemas.get(key)
            if not isinstance(item_schema, dict):
                raise ValueError(f"配置项 {key} 无效")
            if key in _SECRET_KEYS and not value and key not in body.get("clear_secrets", []):
                continue
            clean_value = self._validate_value(key, value, item_schema)
            if group_name == "manual_commands":
                continue
            self._set_config_value(group_name, key, clean_value)
        if group_name == "manual_commands":
            all_commands = []
            for command_key in (
                "manual_query_game_command",
                "manual_query_workshop_command",
                "manual_query_free_games_history_command",
            ):
                command_value = values.get(
                    command_key,
                    self.plugin._cfg(command_key, []),
                )
                all_commands.append(
                    self.plugin._normalize_manual_commands(command_value, [])
                )
            normalized = [
                self.plugin._normalize_manual_command_text(command).casefold()
                for commands in all_commands
                for command in commands
            ]
            for index, command in enumerate(normalized):
                for other in normalized[index + 1 :]:
                    if command == other or command.startswith(other + " ") or other.startswith(command + " "):
                        raise ValueError("游戏、工坊与免费游戏记录指令不能重复或存在前缀冲突")
            for key, value in values.items():
                self._set_config_value(group_name, key, self._validate_value(key, value, item_schemas[key]))

    def _validate_value(self, key: str, value: Any, schema: dict[str, Any]) -> Any:
        kind = schema.get("type")
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{schema.get('description', key)} 必须为布尔值")
            return value
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{schema.get('description', key)} 必须为整数")
            limits = {
                "poll_interval_sec": (30, 86400),
                "max_days": (1, 30),
                "feed_timeout_sec": (1, 120),
                "workshop_timeout_sec": (1, 120),
                "game_query_concurrency": (1, 16),
                "appdetails_retry_attempts": (1, 5),
                "llm_timeout_sec": (5, 300),
                "llm_input_max_chars": (1000, 20000),
                "llm_round_timeout_sec": (30, 300),
                "content_max_chars": (100, 10000),
                "image_max_per_item": (0, 5),
                "image_max_height": (80, 2000),
                "image_download_timeout_sec": (1, 60),
                "header_download_timeout_sec": (1, 60),
                "prefetch_image_concurrency": (1, 16),
                "prefetch_header_concurrency": (1, 16),
                "failed_download_cooldown_sec": (0, 86400),
            }
            if key in limits:
                low, high = limits[key]
                if not low <= value <= high:
                    raise ValueError(f"{schema.get('description', key)} 范围为 {low}-{high}")
            return value
        if kind in {"string", "text"}:
            if not isinstance(value, str):
                raise ValueError(f"{schema.get('description', key)} 必须为文本")
            if len(value) > (10000 if key in {"llm_prompt", "llm_system_prompt", "llm_user_prompt"} else 2000):
                raise ValueError(f"{schema.get('description', key)} 内容过长")
            options = schema.get("options")
            if options and value not in options:
                raise ValueError(f"{schema.get('description', key)} 选项无效")
            if key == "steam_lang" and not re.fullmatch(r"[A-Za-z0-9_-]{2,20}", value.strip()):
                raise ValueError("Steam 语言格式无效")
            if key == "poll_start_time" and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("轮询起始时间格式应为 HH:MM")
            if key == "display_timezone" and value:
                try:
                    from zoneinfo import ZoneInfo

                    ZoneInfo(value)
                except (KeyError, ValueError) as exc:
                    raise ValueError("显示时区必须是有效的 IANA 时区名") from exc
            return value
        if kind == "list":
            if not isinstance(value, list):
                raise ValueError(f"{schema.get('description', key)} 必须为列表")
            if len(value) > 100:
                raise ValueError(f"{schema.get('description', key)} 最多允许 100 项")
            item_type = (schema.get("items") or {}).get("type")
            if item_type == "string":
                if not all(isinstance(item, str) for item in value):
                    raise ValueError(f"{schema.get('description', key)} 列表项必须为文本")
                cleaned = list(
                    dict.fromkeys(
                        self._normalize_steam_id(item, key)
                        for item in value
                        if item.strip()
                    )
                )
                if key in {"steam_appids", "workshop_item_ids"} and any(
                    not item.isascii() or not item.isdecimal() or int(item) <= 0
                    for item in cleaned
                ):
                    raise ValueError(f"{schema.get('description', key)} 必须全部为正整数")
                if key in {"steam_appids", "workshop_item_ids"} and len(cleaned) > 100:
                    raise ValueError(f"{schema.get('description', key)} 最多允许 100 项")
                if key.endswith("_command") and any(len(item) > 80 for item in cleaned):
                    raise ValueError("查询指令关键字最多 80 个字符")
                return cleaned
            return deepcopy(value)
        if kind == "template_list":
            if not isinstance(value, list):
                raise ValueError(f"{schema.get('description', key)} 必须为列表")
            return deepcopy(value)
        if kind == "object":
            if not isinstance(value, dict):
                raise ValueError(f"{schema.get('description', key)} 必须为对象")
            return deepcopy(value)
        if kind in {"float", "number"}:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError(f"{schema.get('description', key)} 必须为数字")
            return value
        return deepcopy(value)

    @staticmethod
    def _normalize_steam_id(value: str, key: str) -> str:
        """Accept an ID or a matching official Steam link pasted from the browser."""
        candidate = value.strip()
        if key not in {"steam_appids", "workshop_item_ids"}:
            return candidate
        if _APPID_RE.fullmatch(candidate) and int(candidate) > 0:
            return candidate
        if len(candidate) > 2048:
            raise ValueError("Steam 链接过长")
        try:
            parsed = urlparse(candidate)
        except ValueError as exc:
            raise ValueError("Steam ID 或链接格式无效") from exc
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
            raise ValueError("请填写有效的 Steam 网页链接")
        if key == "steam_appids":
            if host not in {"store.steampowered.com", "steampowered.com"}:
                raise ValueError("游戏列表请填写 AppID 或 Steam 商店游戏链接")
            match = re.match(r"^/app/([0-9]{1,12})(?:/|$)", parsed.path)
            appid = match.group(1) if match else ""
        elif key == "workshop_item_ids":
            if host not in {"steamcommunity.com", "www.steamcommunity.com"}:
                raise ValueError("创意工坊列表请填写条目 ID 或 Steam 社区链接")
            if parsed.path.rstrip("/") not in {"/sharedfiles/filedetails", "/workshop/filedetails"}:
                raise ValueError("请使用创意工坊条目的详情链接")
            query = parse_qs(parsed.query)
            appid = next(iter(query.get("id", [])), "")
        else:
            return candidate
        if not _APPID_RE.fullmatch(appid) or int(appid) <= 0:
            raise ValueError("Steam 链接中未找到有效的数字 ID")
        return appid

    def _validate_sessions(self, group: Any) -> None:
        if not isinstance(group, dict) or not isinstance(group.get("sessions"), list):
            raise ValueError("分会话订阅必须是列表")
        if len(group["sessions"]) > 500:
            raise ValueError("分会话订阅最多允许 500 项")
        seen: set[str] = set()
        cleaned: list[dict[str, Any]] = []
        template_items = self._schema()["subscription_settings"]["items"]["sessions"]["templates"]["session"]["items"]
        allowed_fields = set(template_items) | {"baseline_token", "__template_key"}
        for entry in group["sessions"]:
            if not isinstance(entry, dict):
                raise ValueError("分会话订阅条目必须为对象")
            if set(entry) - allowed_fields:
                raise ValueError("分会话订阅包含未知配置项")
            entry = deepcopy(entry)
            for id_key in ("steam_appids", "workshop_item_ids"):
                raw_ids = entry.get(id_key, [])
                if not isinstance(raw_ids, list):
                    raise ValueError("订阅 ID 必须为列表")
                entry[id_key] = list(
                    dict.fromkeys(
                        self._normalize_steam_id(str(value), id_key)
                        for value in raw_ids
                        if str(value).strip()
                    )
                )
            self.plugin._subscription_entry_values(entry)
            target = self.plugin._subscription_target(entry.get("umo"))
            if target.umo in seen:
                raise ValueError("分会话订阅中存在重复 UMO")
            seen.add(target.umo)
            mode = entry.get("message_mode", "inherit")
            free_mode = entry.get("free_games_mode", "inherit")
            if mode not in {"inherit", "card", "text"}:
                raise ValueError("会话消息模式无效")
            if free_mode not in {"inherit", "on", "off"}:
                raise ValueError("会话免费领取模式无效")
            if not isinstance(entry.get("enabled", True), bool):
                raise ValueError("会话启用状态必须为布尔值")
            label = str(entry.get("label") or "").strip()
            if len(label) > 80:
                raise ValueError("会话备注最多 80 个字符")
            previous = next(
                (
                    old
                    for old in self.plugin.config.get("subscription_settings", {}).get("sessions", [])
                    if isinstance(old, dict) and old.get("umo") == target.umo
                ),
                {},
            )
            prev_token = str(previous.get("baseline_token") or "")
            incoming_token = str(entry.get("baseline_token") or "")
            resuming = previous.get("enabled") is False and entry.get("enabled", True) is True
            if resuming and (not incoming_token or incoming_token == prev_token):
                baseline_token = uuid.uuid4().hex
            else:
                baseline_token = incoming_token or prev_token
            cleaned_entry = deepcopy(entry)
            cleaned_entry.update(
                {
                    "label": label,
                    "umo": target.umo,
                    "enabled": entry.get("enabled", True),
                    "steam_appids": list(self.plugin._normalize_appids(entry.get("steam_appids", []))),
                    "workshop_item_ids": list(self.plugin._normalize_workshop_item_ids(entry.get("workshop_item_ids", []))),
                    "free_games_mode": free_mode,
                    "message_mode": mode,
                    "baseline_token": baseline_token,
                }
            )
            cleaned.append(cleaned_entry)
        self._set_group("subscription_settings", {"sessions": cleaned})

    def _apply_secret_changes(self, body: dict[str, Any]) -> None:
        clear_secrets = body.get("clear_secrets", [])
        if not isinstance(clear_secrets, list) or not all(
            isinstance(key, str) for key in clear_secrets
        ):
            raise ValueError("清除凭据参数格式无效")
        if set(clear_secrets) - _SECRET_KEYS:
            raise ValueError("清除凭据包含未知字段")
        for group_name in ("game_updates", "network_proxy"):
            group = body.get("groups", {}).get(group_name, {})
            if not isinstance(group, dict):
                continue
            for key in _SECRET_KEYS:
                if key in group and group[key]:
                    if not isinstance(group[key], str) or len(group[key]) > 2000:
                        raise ValueError(f"{key} 格式无效")
                    self._set_config_value(group_name, key, group[key])
                elif key in clear_secrets:
                    self._set_config_value(group_name, key, "")

    async def games(self):
        manual_map = self._read_manual_appid_map()
        merged_map = self.plugin._load_appid_name_map()
        name_cache = self.plugin._load_name_cache() if hasattr(self.plugin, "_load_name_cache") else {}
        cached_names: dict[str, dict[str, str]] = {}
        if isinstance(name_cache, dict):
            for cache_key, raw_val in name_cache.items():
                if not isinstance(cache_key, str) or ":" not in cache_key:
                    continue
                cid, clang = cache_key.split(":", 1)
                if not _APPID_RE.fullmatch(cid):
                    continue
                val = self.plugin._name_cache_value(raw_val) if hasattr(self.plugin, "_name_cache_value") else ""
                if isinstance(raw_val, str) and val and not val.startswith("AppID "):
                    cached_names.setdefault(cid, {})[clang.lower()] = val
        appids = set(merged_map) | set(manual_map) | set(cached_names)
        for path in self.plugin._app_header_dir.glob("*.jpg"):
            if _APPID_RE.fullmatch(path.stem):
                appids.add(path.stem)
        language = self.plugin._steam_lang().lower()
        items = []
        for appid in sorted(appids, key=lambda value: (len(value), value)):
            manual_names = manual_map.get(appid, {})
            if isinstance(manual_names, str):
                manual_names = {"default": manual_names}
            mapped = merged_map.get(appid, {})
            cached_entry = cached_names.get(appid, {})
            resolved_name = (
                self.plugin._pick_name_from_map(mapped, language)
                or cached_entry.get(language)
                or cached_entry.get("schinese")
                or cached_entry.get("english")
                or next(iter(cached_entry.values()), "")
                or self.plugin._app_name_fallback(appid)
            )
            items.append(
                {
                    "appid": appid,
                    "name": resolved_name,
                    "manual_names": manual_names if isinstance(manual_names, dict) else {},
                    "has_cover": (self.plugin._app_header_dir / f"{appid}.jpg").is_file(),
                }
            )
        return json_response({"data": {"items": items, "language": language}})

    async def save_game(self):
        body = await request.json(default={})
        if not isinstance(body, dict):
            return error_response("游戏映射请求格式无效")
        appid = str(body.get("appid") or "").strip()
        language = str(body.get("language") or "").strip()
        if not _APPID_RE.fullmatch(appid):
            return error_response("AppID 必须是数字")
        if not _LANGUAGE_RE.fullmatch(language):
            return error_response("语言代码格式无效")
        language = language.lower()
        manual_map = self._read_manual_appid_map()
        names = manual_map.get(appid)
        if not isinstance(names, dict):
            names = {}
        if body.get("delete") is True:
            names.pop(language, None)
            if not names:
                manual_map.pop(appid, None)
            else:
                manual_map[appid] = names
        else:
            name = body.get("name")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
                return error_response("游戏名称不能为空且最多 120 个字符")
            names[language] = name.strip()
            manual_map[appid] = names
        try:
            self._write_json_atomic(self.plugin._manual_appid_name_map_path, manual_map)
        except OSError as exc:
            self.plugin._log_warn("webui", "manual AppID map save failed", error=exc)
            return error_response("游戏名称保存失败", status_code=500)
        self.plugin._appid_name_map = None
        return json_response({"data": {"saved": True}})

    def _read_manual_appid_map(self) -> dict[str, Any]:
        path = self.plugin._manual_appid_name_map_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.plugin._log_warn("webui", "manual AppID map load failed", error=exc)
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _write_json_atomic(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{id(data)}.tmp")
        try:
            temp_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)

    async def covers(self):
        items = []
        try:
            paths = sorted(self.plugin._app_header_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            self.plugin._log_warn("webui", "cover cache listing failed", error=exc)
            return error_response("封面缓存读取失败", status_code=500)
        for path in paths:
            if path.is_file() and path.suffix.lower() == ".jpg" and _APPID_RE.fullmatch(path.stem):
                items.append({"appid": path.stem, "size": path.stat().st_size})
        return json_response({"data": {"items": items}})

    async def cover_image(self, appid: str):
        if not _APPID_RE.fullmatch(str(appid)):
            return error_response("AppID 必须是数字", status_code=400)
        directory = self.plugin._app_header_dir.resolve()
        path = (directory / f"{appid}.jpg").resolve()
        if path.parent != directory or not path.is_file():
            return error_response("封面缓存不存在", status_code=404)
        try:
            if path.stat().st_size > 6_000_000:
                return error_response("封面缓存文件过大", status_code=413)
            image_data = path.read_bytes()
        except OSError as exc:
            self.plugin._log_warn("webui", "cover cache read failed", appid=appid, error=exc)
            return error_response("封面缓存读取失败", status_code=500)
        if len(image_data) > 6_000_000:
            return error_response("封面缓存文件过大", status_code=413)
        return json_response(
            {
                "data": {
                    "content_type": "image/jpeg",
                    "base64": base64.b64encode(image_data).decode("ascii"),
                }
            }
        )

    async def workshop_cover_image(self, item_id: str):
        if not _APPID_RE.fullmatch(str(item_id)):
            return error_response("创意工坊 ID 必须是数字", status_code=400)
        ws_dir = getattr(self.plugin, "_workshop_cover_dir", None)
        if ws_dir is None:
            return error_response("封面缓存不存在", status_code=404)
        directory = ws_dir.resolve()
        path = (directory / f"{item_id}.jpg").resolve()
        if path.parent != directory or not path.is_file():
            return error_response("封面缓存不存在", status_code=404)
        try:
            if path.stat().st_size > 6_000_000:
                return error_response("封面缓存文件过大", status_code=413)
            image_data = path.read_bytes()
        except OSError as exc:
            self.plugin._log_warn("webui", "workshop cover read failed", item_id=item_id, error=exc)
            return error_response("封面缓存读取失败", status_code=500)
        return json_response(
            {
                "data": {
                    "content_type": "image/jpeg",
                    "base64": base64.b64encode(image_data).decode("ascii"),
                }
            }
        )

    async def delete_cover(self, appid: str):
        if not _APPID_RE.fullmatch(str(appid)):
            return error_response("AppID 必须是数字")
        directory = self.plugin._app_header_dir.resolve()
        path = (directory / f"{appid}.jpg").resolve()
        if path.parent != directory:
            return error_response("封面路径无效")
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            self.plugin._log_warn("webui", "cover deletion failed", appid=appid, error=exc)
            return error_response("封面删除失败", status_code=500)
        return json_response({"data": {"deleted": True}})

    async def trigger_poll(self):
        trigger = getattr(self.plugin, "trigger_manual_poll", None)
        if not callable(trigger):
            return error_response("当前版本不支持手动触发轮询", status_code=501)
        ok, message = trigger()
        if not ok:
            return error_response(message, status_code=409)
        return json_response({"data": {"triggered": True, "message": message}})

    async def resolve_names(self):
        body = await request.json(default={})
        if not isinstance(body, dict) or not isinstance(body.get("appids"), list):
            return error_response("请求参数必须包含 appids 列表")
        raw_ids = body["appids"][:50]
        appids = []
        for raw in raw_ids:
            try:
                appid = self._normalize_steam_id(str(raw), "steam_appids")
            except ValueError:
                continue
            if appid not in appids:
                appids.append(appid)
        if not appids:
            return json_response({"data": {"names": {}}})
        try:
            await self.plugin._ensure_http_client()
            resolved = await self.plugin._resolve_app_names(appids)
        except Exception as exc:
            self.plugin._log_warn("webui", "resolve app names failed", error=exc)
            resolved = {appid: self.plugin._app_name_fallback(appid) for appid in appids}
        return json_response({"data": {"names": resolved}})

    async def refresh_metadata(self):
        body = await request.json(default={})
        if not isinstance(body, dict):
            return error_response("请求参数格式无效")

        force = bool(body.get("force", False))
        refresh_covers = bool(body.get("refresh_covers", True))
        refresh_groups = bool(body.get("refresh_groups", False))
        refresh_all = bool(body.get("refresh_all", False))
        session_index = body.get("session_index")

        group = self.plugin.config.get("subscription_settings", {})
        entries = group.get("sessions", []) if isinstance(group, dict) else []
        if not isinstance(entries, list):
            entries = []

        target_sessions: list[tuple[int, dict[str, Any]]] = []
        if isinstance(session_index, int) and 0 <= session_index < len(entries):
            if isinstance(entries[session_index], dict):
                target_sessions.append((session_index, entries[session_index]))
        elif refresh_all or (
            refresh_groups
            and not body.get("appids")
            and not body.get("workshop_ids")
        ):
            for idx, entry in enumerate(entries):
                if isinstance(entry, dict):
                    target_sessions.append((idx, entry))

        appids: list[str] = []
        workshop_ids: list[str] = []

        if isinstance(body.get("appids"), list):
            for raw in body["appids"][:50]:
                try:
                    aid = self._normalize_steam_id(str(raw), "steam_appids")
                except ValueError:
                    continue
                if aid not in appids:
                    appids.append(aid)

        if isinstance(body.get("workshop_ids"), list):
            for raw in body["workshop_ids"][:50]:
                try:
                    wid = self._normalize_steam_id(str(raw), "workshop_item_ids")
                except ValueError:
                    continue
                if wid not in workshop_ids:
                    workshop_ids.append(wid)

        if not appids and not workshop_ids and target_sessions:
            for _, entry in target_sessions:
                for aid in self.plugin._normalize_appids(entry.get("steam_appids", [])):
                    if aid not in appids:
                        appids.append(aid)
                for wid in self.plugin._normalize_workshop_item_ids(entry.get("workshop_item_ids", [])):
                    if wid not in workshop_ids:
                        workshop_ids.append(wid)
            if refresh_all:
                for aid in self.plugin._normalize_appids(self.plugin._cfg("steam_appids", [])):
                    if aid not in appids:
                        appids.append(aid)
                for wid in self.plugin._normalize_workshop_item_ids(self.plugin._cfg("workshop_item_ids", [])):
                    if wid not in workshop_ids:
                        workshop_ids.append(wid)

        group_names: dict[str, str] = {}
        if (refresh_groups or refresh_all or session_index is not None) and hasattr(
            self.plugin, "_resolve_group_name"
        ):
            async def _fetch_gname(idx: int, umo: str) -> None:
                name = await self.plugin._resolve_group_name(umo, force=force)
                if name:
                    group_names[str(idx)] = name

            await asyncio.gather(
                *(
                    _fetch_gname(idx, str(entry.get("umo") or ""))
                    for idx, entry in target_sessions
                ),
                return_exceptions=True,
            )

        game_result: dict[str, Any] = {"names": {}, "covers": {}}
        if appids and hasattr(self.plugin, "_refresh_game_metadata"):
            game_result = await self.plugin._refresh_game_metadata(
                appids[:50],
                refresh_covers=refresh_covers,
                force=force,
            )

        workshop_result: dict[str, Any] = {}
        if workshop_ids and hasattr(self.plugin, "_resolve_workshop_names"):
            workshop_result = await self.plugin._resolve_workshop_names(
                workshop_ids[:50],
                force=force,
            )

        return json_response(
            {
                "data": {
                    "group_names": group_names,
                    "games": game_result.get("names", {}),
                    "covers": game_result.get("covers", {}),
                    "workshop": workshop_result,
                }
            }
        )
