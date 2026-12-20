import asyncio
from copy import deepcopy
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None
import hashlib
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from PIL import Image as PilImage
from PIL import ImageFont

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.filter.command import GreedyStr

from .card_renderer import CardRendererMixin
from .data_fetch import DataFetchMixin
from .delivery import DeliveryMixin
from .llm_summarizer import LlmSummarizerMixin
from .models import (
    CARD_HORIZONTAL_PADDING,
    CARD_WIDTH,
    FREE_GAMES_API,
    MAX_CARD_RENDER_PIXELS,
    MAX_NEWS_IMAGE_BYTES,
    MAX_NEWS_IMAGE_CACHE_FILES,
    MAX_NEWS_IMAGE_PIXELS,
    NEWS_IMAGE_TOP_MARGIN,
    PLUGIN_ID,
    STEAM_IMAGE_DOMAINS,
    STEAM_NEWS_API,
    STEAM_NEWS_FEED_API,
    STEAM_WORKSHOP_DETAILS_API,
    AppSection,
    NewsItem,
    NotifyTarget,
    PushResult,
    RenderBlock,
)
from .subscription_polling import SubscriptionPollingMixin
from .subscriptions import SubscriptionMixin


class AliceSteamMonitor(
    SubscriptionPollingMixin,
    SubscriptionMixin,
    DataFetchMixin,
    LlmSummarizerMixin,
    CardRendererMixin,
    DeliveryMixin,
    Star,
):
    _CFG_GROUP_KEYS = (
        "basic_settings",
        "game_updates",
        "free_games",
        "workshop_updates",
        "manual_commands",
        "polling_settings",
        "network_proxy",
        "content_processing",
        "rendering_and_performance",
        "debug_settings",
        "llm_tools",
    )

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._data_dir = StarTools.get_data_dir(PLUGIN_ID)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._state_path = self._data_dir / "state.json"
        self._app_header_dir = self._data_dir / "app_headers"
        self._app_header_dir.mkdir(parents=True, exist_ok=True)
        self._workshop_cover_dir = self._data_dir / "workshop_covers"
        self._workshop_cover_dir.mkdir(parents=True, exist_ok=True)
        self._news_image_dir = self._data_dir / "news_images"
        self._news_image_dir.mkdir(parents=True, exist_ok=True)
        self._free_games_history_path = self._data_dir / "free_games_history.json"
        self._manual_appid_name_map_path = self._data_dir / "manual_appid_name_map.json"
        self._session_meta_path = self._data_dir / "session_meta_cache.json"
        self._workshop_meta_path = self._data_dir / "workshop_meta_cache.json"
        self._session_meta_cache: dict[str, dict[str, Any]] | None = None
        self._workshop_meta_cache: dict[str, dict[str, Any]] | None = None

        self._client: httpx.AsyncClient | None = None
        self._client_signature: str = ""
        self._news_query_semaphore: asyncio.Semaphore | None = None
        self._news_query_semaphore_limit: int | None = None
        self._poll_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._terminating = False
        self._last_platform_id: str | None = None
        self._last_bot: Any | None = None
        self._appid_name_map: dict[str, Any] | None = None
        self._auto_appid_name_map: dict[str, Any] | None = None
        self._name_cache: dict[str, Any] | None = None
        self._name_cache_path = self._data_dir / "app_name_cache.json"
        self._llm_cache_path = self._data_dir / "llm_result_cache.json"
        self._llm_cache: dict[str, dict[str, Any]] | None = None
        self._llm_inflight: dict[str, asyncio.Task[str | None]] = {}
        self._app_name_inflight: dict[str, asyncio.Task[str]] = {}
        self._name_cache_lock: asyncio.Lock | None = None
        self._trace_seq = 0
        self._image_fail_until: dict[str, float] = {}
        self._header_fail_until: dict[str, float] = {}
        self._last_workshop_url_network_error = False
        self._poll_lock_path = self._data_dir / ".poll.lock"
        self._poll_lock_fd: int | None = None
        self._poll_lock_owner = False
        self._poll_instance_path = self._data_dir / ".poll.instance"
        self._poll_instance_token = ""
        self._webui_poll_state: dict[str, Any] = {
            "status": "waiting",
            "last_started": None,
            "last_finished": None,
            "last_error": "",
            "next_run": None,
        }
        self._registered_llm_tool_names: list[str] = []
        self._active_llm_tool_tasks: set[asyncio.Task] = set()
        self._manual_poll_task: asyncio.Task | None = None
        if context is not None:
            from .webui import AliceSteamWebUI

            self._webui = AliceSteamWebUI(self)
            self._webui.register()
            self._sync_llm_tools()

    # --- lifecycle ---
    async def initialize(self):
        await self._ensure_http_client()
        self._cancel_legacy_poll_tasks()
        self._record_paused_subscriptions()
        self._claim_poll_instance()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def terminate(self):
        self._terminating = True
        self._stop_event.set()
        self._unregister_llm_tools()

        current_task = asyncio.current_task()
        while True:
            owned_tasks = {
                task
                for task in (
                    self._poll_task,
                    self._manual_poll_task,
                    *self._llm_inflight.values(),
                    *self._app_name_inflight.values(),
                    *self._active_llm_tool_tasks,
                )
                if task is not None and task is not current_task and not task.done()
            }
            if not owned_tasks:
                break
            for task in owned_tasks:
                task.cancel()
            await asyncio.gather(*owned_tasks, return_exceptions=True)

        self._llm_inflight.clear()
        self._app_name_inflight.clear()
        self._active_llm_tool_tasks.clear()
        self._release_poll_lock()
        self._release_poll_instance_claim()
        if self._client:
            await self._client.aclose()
        self._client = None
        self._client_signature = ""

    def _unregister_llm_tools(self) -> None:
        if not self._registered_llm_tool_names or self.context is None:
            return
        try:
            get_manager = getattr(self.context, "get_llm_tool_manager", None)
            manager = get_manager() if callable(get_manager) else None
            remove_func = getattr(manager, "remove_func", None)
            if callable(remove_func):
                for name in self._registered_llm_tool_names:
                    remove_func(name)
            else:
                deactivate = getattr(self.context, "deactivate_llm_tool", None)
                if callable(deactivate):
                    for name in self._registered_llm_tool_names:
                        deactivate(name)
        except Exception as exc:
            self._log_warn("llm_tool", "tool cleanup failed", error=exc)
        finally:
            self._registered_llm_tool_names.clear()

    def _sync_llm_tools(self) -> None:
        if not self._cfg("llm_tools_enable", True):
            self._unregister_llm_tools()
            return
        if (
            self.context is None
            or self._registered_llm_tool_names
            or self._terminating
        ):
            return
        try:
            from .llm_tools import (
                AliceSteamFreeGamesTool,
                AliceSteamQueryUpdatesTool,
                AliceSteamSubscriptionsTool,
            )

            tools = (
                AliceSteamQueryUpdatesTool(plugin=self),
                AliceSteamFreeGamesTool(plugin=self),
                AliceSteamSubscriptionsTool(plugin=self),
            )
            self.context.add_llm_tools(*tools)
            self._registered_llm_tool_names = [tool.name for tool in tools]
        except Exception as exc:
            self._log_warn("llm_tool", "tool registration failed", error=exc)

    def _try_acquire_poll_lock(self) -> bool:
        if fcntl is None:
            return True
        if self._poll_lock_owner:
            return True
        try:
            if self._poll_lock_fd is None:
                self._poll_lock_path.parent.mkdir(parents=True, exist_ok=True)
                self._poll_lock_fd = os.open(
                    self._poll_lock_path,
                    os.O_RDWR | os.O_CREAT,
                    0o644,
                )
            fcntl.flock(self._poll_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._poll_lock_owner = True
            return True
        except BlockingIOError:
            return False
        except Exception as exc:
            self._log_warn("poll", "poll lock acquire failed", error=exc)
            return True

    def _release_poll_lock(self) -> None:
        fd = self._poll_lock_fd
        self._poll_lock_owner = False
        self._poll_lock_fd = None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception as exc:
            self._log_warn("poll", "poll lock release failed", error=exc)
        try:
            os.close(fd)
        except Exception as exc:
            self._log_warn("poll", "poll lock close failed", error=exc)

    def _get_poll_instance_path(self) -> Path:
        path = getattr(self, "_poll_instance_path", None)
        if isinstance(path, Path):
            return path
        data_dir = getattr(self, "_data_dir", None)
        if isinstance(data_dir, Path):
            return data_dir / ".poll.instance"
        return Path(".poll.instance")

    @staticmethod
    def _new_poll_instance_token() -> str:
        return f"{os.getpid()}-{uuid.uuid4().hex}"

    def _claim_poll_instance(self) -> None:
        token = self._new_poll_instance_token()
        path = self._get_poll_instance_path()
        self._poll_instance_token = token
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(token, encoding="utf-8")
        except Exception as exc:
            self._log_warn("poll", "poll instance claim failed", error=exc)

    def _release_poll_instance_claim(self) -> None:
        token = str(getattr(self, "_poll_instance_token", "")).strip()
        if not token:
            return
        path = self._get_poll_instance_path()
        try:
            current_token = path.read_text(encoding="utf-8").strip() if path.exists() else ""
            if current_token == token:
                path.unlink(missing_ok=True)
        except Exception as exc:
            self._log_warn("poll", "poll instance release failed", error=exc)
        self._poll_instance_token = ""

    def _is_current_poll_instance(self) -> bool:
        token = str(getattr(self, "_poll_instance_token", "")).strip()
        if not token:
            return True
        path = self._get_poll_instance_path()
        try:
            claimed_token = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return False
        except Exception as exc:
            self._log_warn("poll", "poll instance read failed", error=exc)
            return False
        return claimed_token == token

    def _cancel_legacy_poll_tasks(self) -> int:
        cancelled = 0
        for task in asyncio.all_tasks():
            try:
                coro = task.get_coro()
            except Exception:
                continue
            qualname = str(getattr(coro, "__qualname__", "") or "")
            if not qualname.endswith("AliceSteamMonitor._poll_loop"):
                continue
            frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
            owner = frame.f_locals.get("self") if frame and getattr(frame, "f_locals", None) else None
            if owner is None:
                continue
            owner_dir = getattr(owner, "_data_dir", None)
            if owner_dir != self._data_dir:
                continue
            try:
                task.cancel()
                cancelled += 1
            except Exception as exc:
                self._log_warn("poll", "legacy poll task cancel failed", error=exc)
        if cancelled:
            self._log_warn("poll", "cancelled legacy poll tasks", count=cancelled)
        return cancelled

    # --- config helpers ---
    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            value = self.config.get(key, None)
            if value is not None:
                return value

            # Support grouped config schema in WebUI while keeping backward
            # compatibility with legacy flat-key configs.
            for group_key in self._CFG_GROUP_KEYS:
                group_value = self.config.get(group_key, None)
                if isinstance(group_value, dict):
                    nested = group_value.get(key, None)
                    if nested is not None:
                        return nested
            return default
        except Exception:
            return default

    def _cfg_list_values(self, key: str) -> list[str]:
        raw = self._cfg(key, []) or []
        values = raw if isinstance(raw, (list, tuple)) else [raw]
        return [str(value or "").strip() for value in values]

    @staticmethod
    def _target_ref(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]

    def _target_log_fields(
        self,
        value: str,
        target_index: int,
        *,
        legacy: bool,
        message_type: str = "",
    ) -> dict[str, Any]:
        detected_type = message_type
        if not detected_type:
            try:
                detected_type = (
                    MessageSession.from_str(value)
                    .message_type
                    .value
                )
            except Exception:
                detected_type = ""
        return {
            "target_index": target_index,
            "target_ref": self._target_ref(value),
            "message_type": detected_type,
            "legacy": legacy,
        }

    def _invalid_notify_target(
        self,
        value: str,
        target_index: int,
        *,
        legacy: bool,
    ) -> None:
        self._log_warn(
            "notify_target",
            "invalid umo",
            **self._target_log_fields(
                value,
                target_index,
                legacy=legacy,
            ),
        )
        return None

    def _parse_notify_target(
        self,
        value: str,
        *,
        target_index: int,
        legacy_group_id: str = "",
    ) -> NotifyTarget | None:
        legacy = bool(legacy_group_id)
        if not value:
            return self._invalid_notify_target(
                value,
                target_index,
                legacy=legacy,
            )
        try:
            session = MessageSession.from_str(value)
        except Exception:
            return self._invalid_notify_target(
                value,
                target_index,
                legacy=legacy,
            )
        normalized = str(session)
        return NotifyTarget(
            umo=normalized,
            platform_id=str(session.platform_id),
            legacy_group_id=legacy_group_id,
        )

    def _resolve_notify_targets(self) -> list[NotifyTarget]:
        targets: list[NotifyTarget] = []
        seen: set[str] = set()

        def append(target: NotifyTarget | None) -> None:
            if target is None or target.umo in seen:
                return
            seen.add(target.umo)
            targets.append(target)

        for index, value in enumerate(
            self._cfg_list_values("notify_umos"),
            start=1,
        ):
            append(
                self._parse_notify_target(
                    value,
                    target_index=index,
                )
            )

        platform_id = str(self._cfg("platform_id", "") or "").strip()
        if not platform_id:
            platform_id = str(self._last_platform_id or "").strip()

        for index, value in enumerate(
            self._cfg_list_values("notify_group_ids"),
            start=1,
        ):
            if ":" in value:
                append(
                    self._parse_notify_target(
                        value,
                        target_index=index,
                    )
                )
                continue
            if not value:
                continue
            if not platform_id:
                self._log_warn(
                    "notify_target",
                    "legacy target missing platform id",
                    **self._target_log_fields(
                        value,
                        index,
                        legacy=True,
                        message_type="GroupMessage",
                    ),
                )
                continue
            append(
                self._parse_notify_target(
                    f"{platform_id}:GroupMessage:{value}",
                    target_index=index,
                    legacy_group_id=value,
                )
            )
        return targets

    def _manual_query_allowed(self, event_umo: str) -> bool:
        try:
            return self._subscription_target(event_umo).umo in self._resolve_subscriptions()
        except ValueError:
            return False

    def _debug(self, msg: str):
        if self._cfg("debug_log", False):
            logger.info("[alice_steam] " + msg)

    def _proxy_mode(self) -> str:
        mode = str(self._cfg("proxy_mode", "system")).strip().lower()
        if mode not in {"off", "system", "custom", "reverse"}:
            return "system"
        return mode

    def _proxy_url(self) -> str:
        return str(self._cfg("proxy_url", "")).strip()

    def _reverse_proxy_bases(self) -> dict[str, str]:
        api_base = str(self._cfg("reverse_proxy_api_base", "")).strip()
        grid_base = str(self._cfg("reverse_proxy_steamgriddb_base", "")).strip()
        bases: dict[str, str] = {}
        if api_base:
            bases["api.steampowered.com"] = api_base
            bases["store.steampowered.com"] = api_base
        if grid_base:
            bases["www.steamgriddb.com"] = grid_base
            bases["steamgriddb.com"] = grid_base
            bases["cdn2.steamgriddb.com"] = grid_base
        return bases

    def _route_reverse_proxy_url(self, url: str) -> str:
        if self._proxy_mode() != "reverse":
            return url
        try:
            parsed = urlparse(str(url or ""))
        except ValueError:
            return url
        if parsed.scheme.lower() not in {"http", "https"}:
            return url
        proxy_base = self._reverse_proxy_bases().get((parsed.hostname or "").lower())
        if not proxy_base:
            return url
        proxy = urlparse(proxy_base)
        return urlunparse(parsed._replace(scheme=proxy.scheme, netloc=proxy.netloc))

    @staticmethod
    def _mask_proxy_url(url: str) -> str:
        if not url:
            return ""
        # Hide credentials if user accidentally configured auth in URL.
        return re.sub(r"://([^:@/]+):([^@/]+)@", r"://\1:***@", url)

    def _build_http_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(10.0)
        query_concurrency = self._game_query_concurrency()
        limits = httpx.Limits(
            max_connections=max(16, query_concurrency * 2),
            max_keepalive_connections=max(8, query_concurrency),
        )
        mode = self._proxy_mode()

        if mode in {"off", "reverse"}:
            self._log_debug("network", "client init", proxy_mode=mode, trust_env=False)
            return httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False)

        if mode == "system":
            # Use OS/container proxy env such as HTTP_PROXY / HTTPS_PROXY.
            self._log_debug("network", "client init", proxy_mode=mode, trust_env=True)
            return httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=True)

        proxy_url = self._proxy_url()
        if not proxy_url:
            self._log_warn(
                "network",
                "proxy_mode=custom but proxy_url is empty; fallback to direct",
            )
            return httpx.AsyncClient(timeout=timeout, trust_env=False)

        masked = self._mask_proxy_url(proxy_url)
        try:
            self._log_debug("network", "client init", proxy_mode=mode, proxy=masked)
            return httpx.AsyncClient(
                timeout=timeout,
                limits=limits,
                proxy=proxy_url,
                trust_env=False,
            )
        except Exception as exc:
            self._log_warn(
                "network",
                "custom proxy init failed; fallback to direct",
                proxy=masked,
                error=exc,
            )
            return httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False)

    def _http_client_signature(self) -> str:
        return f"{self._proxy_mode()}|{self._proxy_url()}"

    async def _ensure_http_client(self) -> None:
        signature = self._http_client_signature()
        if self._client is not None and self._client_signature == signature:
            return
        old_client = self._client
        self._client = self._build_http_client()
        self._client_signature = signature
        if old_client is not None:
            try:
                await old_client.aclose()
            except Exception:
                pass

    @staticmethod
    def _exc_text(exc: Exception | None) -> str:
        if exc is None:
            return ""
        return f"{type(exc).__name__}: {exc!r}"

    @staticmethod
    def _is_retryable_network_error(exc: Exception) -> bool:
        return isinstance(exc, httpx.RequestError | httpx.TimeoutException)

    @staticmethod
    def _is_retryable_reverse_proxy_status(status_code: int) -> bool:
        return status_code in {429, 502, 503, 504}

    async def _request_with_network_fallback(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        await self._ensure_http_client()
        if self._client is None:
            raise RuntimeError("http client not ready")
        request_url = self._route_reverse_proxy_url(url)

        if (
            self._proxy_mode() == "reverse"
            and request_url != url
            and method.upper() == "GET"
        ):
            for attempt in range(2):
                try:
                    response = await self._client.request(method, request_url, **kwargs)
                except Exception as exc:
                    if attempt > 0 or not self._is_retryable_network_error(exc):
                        raise
                    self._log_warn(
                        "network",
                        "reverse proxy request failed; retrying once",
                        method=method.upper(),
                        error=self._exc_text(exc),
                    )
                else:
                    if (
                        attempt > 0
                        or not self._is_retryable_reverse_proxy_status(
                            response.status_code
                        )
                    ):
                        return response
                    self._log_warn(
                        "network",
                        "reverse proxy returned a transient status; retrying once",
                        method=method.upper(),
                        status=response.status_code,
                    )
                    await response.aclose()

                await asyncio.sleep(0.5)

        try:
            return await self._client.request(method, request_url, **kwargs)
        except Exception as exc:
            if not isinstance(exc, Exception) or not self._is_retryable_network_error(exc):
                raise

            mode = self._proxy_mode()
            fallback_kind = ""
            fallback_kwargs: dict[str, Any] = {"trust_env": False}
            if mode == "custom":
                # Custom proxy may be unavailable; retry direct once.
                fallback_kind = "direct"
            elif mode in {"off", "system"}:
                # If user filled proxy_url but mode is not custom, retry once with proxy URL.
                proxy_url = self._proxy_url()
                if proxy_url:
                    fallback_kind = "custom_proxy"
                    fallback_kwargs["proxy"] = proxy_url

            if not fallback_kind:
                raise

            self._log_warn(
                "network",
                "primary request failed, retrying once",
                method=method.upper(),
                mode=mode,
                fallback=fallback_kind,
                error=self._exc_text(exc),
            )
            fallback_limits = httpx.Limits(
                max_connections=max(16, self._game_query_concurrency() * 2),
                max_keepalive_connections=max(8, self._game_query_concurrency()),
            )
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10.0),
                limits=fallback_limits,
                **fallback_kwargs,
            ) as client:
                return await client.request(method, request_url, **kwargs)

    def _next_trace_id(self, prefix: str) -> str:
        self._trace_seq = (self._trace_seq + 1) % 1_000_000
        return f"{prefix}-{datetime.now().strftime('%H%M%S')}-{self._trace_seq:06d}"

    @staticmethod
    def _fmt_kv(**kwargs: Any) -> str:
        parts = []
        for key, value in kwargs.items():
            if value is None:
                continue
            parts.append(f"{key}={value}")
        return " ".join(parts)

    def _log_debug(self, stage: str, msg: str, **kwargs: Any) -> None:
        if not self._cfg("debug_log", False):
            return
        kv = self._fmt_kv(**kwargs)
        if kv:
            logger.info(f"[alice_steam][{stage}] {msg} | {kv}")
        else:
            logger.info(f"[alice_steam][{stage}] {msg}")

    def _log_warn(self, stage: str, msg: str, **kwargs: Any) -> None:
        kv = self._fmt_kv(**kwargs)
        if kv:
            logger.warning(f"[alice_steam][{stage}] {msg} | {kv}")
        else:
            logger.warning(f"[alice_steam][{stage}] {msg}")

    def _log_error(self, stage: str, msg: str, **kwargs: Any) -> None:
        kv = self._fmt_kv(**kwargs)
        if kv:
            logger.error(f"[alice_steam][{stage}] {msg} | {kv}")
        else:
            logger.error(f"[alice_steam][{stage}] {msg}")

    def _get_max_days(self) -> int:
        raw = self._cfg("max_days", 1)
        try:
            value = int(raw)
        except Exception:
            value = 1
        return max(1, value)

    def _enable_feed_fallback(self) -> bool:
        return bool(self._cfg("enable_feed_fallback", True))

    def _free_games_enabled(self) -> bool:
        return bool(self._cfg("free_games_enable", False))

    def _free_games_manual_only_when_no_news(self) -> bool:
        return bool(self._cfg("free_games_manual_only_when_no_news", True))

    def _get_feed_timeout_sec(self) -> int:
        try:
            timeout = int(self._cfg("feed_timeout_sec", 10))
        except Exception:
            timeout = 10
        return max(3, min(timeout, 60))

    def _game_query_concurrency(self) -> int:
        try:
            value = int(self._cfg("game_query_concurrency", 4))
        except Exception:
            value = 4
        return max(1, min(value, 8))

    def _get_news_query_semaphore(self) -> asyncio.Semaphore:
        limit = self._game_query_concurrency()
        semaphore = getattr(self, "_news_query_semaphore", None)
        semaphore_limit = getattr(self, "_news_query_semaphore_limit", None)
        if (
            semaphore is None
            or semaphore_limit != limit
        ):
            semaphore = asyncio.Semaphore(limit)
            self._news_query_semaphore = semaphore
            self._news_query_semaphore_limit = limit
        return semaphore

    def _workshop_enabled(self) -> bool:
        return bool(self._cfg("workshop_enable", False))

    def _workshop_api_base(self) -> str:
        base = str(self._cfg("workshop_api_base", "https://api.steampowered.com")).strip()
        if not base:
            base = "https://api.steampowered.com"
        return base.rstrip("/")

    def _workshop_timeout_sec(self) -> int:
        try:
            timeout = int(self._cfg("workshop_timeout_sec", 10))
        except Exception:
            timeout = 10
        return max(3, min(timeout, 60))

    def _workshop_api_retry_attempts(self) -> int:
        try:
            value = int(self._cfg("workshop_api_retry_attempts", 2))
        except Exception:
            value = 2
        return max(1, min(value, 5))

    def _workshop_url_retry_attempts(self) -> int:
        try:
            value = int(self._cfg("workshop_url_retry_attempts", 2))
        except Exception:
            value = 2
        return max(1, min(value, 5))

    def _llm_timeout_sec(self) -> int:
        try:
            value = int(self._cfg("llm_timeout_sec", 30))
        except Exception:
            value = 30
        return max(5, min(value, 30))

    def _llm_round_timeout_sec(self) -> int:
        try:
            value = int(self._cfg("llm_round_timeout_sec", 90))
        except (TypeError, ValueError):
            value = 90
        return max(30, min(value, 300))

    def _workshop_push_on_first_seen(self) -> bool:
        return bool(self._cfg("workshop_push_on_first_seen", False))

    def _news_image_timeout_sec(self) -> int:
        try:
            timeout = int(self._cfg("image_download_timeout_sec", 6))
        except Exception:
            timeout = 6
        return max(2, min(timeout, 20))

    def _header_download_timeout_sec(self) -> int:
        try:
            timeout = int(self._cfg("header_download_timeout_sec", 6))
        except Exception:
            timeout = 6
        return max(2, min(timeout, 20))

    def _prefetch_image_concurrency(self) -> int:
        try:
            n = int(self._cfg("prefetch_image_concurrency", 3))
        except Exception:
            n = 3
        return max(1, min(n, 8))

    def _prefetch_header_concurrency(self) -> int:
        try:
            n = int(self._cfg("prefetch_header_concurrency", 2))
        except Exception:
            n = 2
        return max(1, min(n, 6))

    def _enable_app_headers(self) -> bool:
        return bool(self._cfg("enable_app_headers", True))

    def _failed_download_cooldown_sec(self) -> int:
        try:
            n = int(self._cfg("failed_download_cooldown_sec", 1800))
        except Exception:
            n = 1800
        return max(30, min(n, 86_400))

    def _is_in_fail_cooldown(self, cache: dict[str, float], key: str) -> bool:
        if not key:
            return False
        now = time.monotonic()
        until = cache.get(key, 0.0)
        if until <= now:
            if key in cache:
                cache.pop(key, None)
            return False
        return True

    def _mark_fail_cooldown(self, cache: dict[str, float], key: str) -> None:
        if not key:
            return
        cache[key] = time.monotonic() + float(self._failed_download_cooldown_sec())
        # Keep the cooldown map bounded.
        if len(cache) > 2000:
            now = time.monotonic()
            for k in list(cache.keys())[:1000]:
                if cache.get(k, 0.0) <= now:
                    cache.pop(k, None)

    @staticmethod
    def _clear_fail_cooldown(cache: dict[str, float], key: str) -> None:
        if key in cache:
            cache.pop(key, None)

    def _normalize_workshop_item_ids(self, raw_list: Any) -> list[str]:
        item_ids: list[str] = []
        for item in raw_list or []:
            val = str(item).strip()
            if not val:
                continue
            if val.isdigit():
                item_ids.append(val)
            else:
                self._log_warn("workshop", "skip invalid workshop id", value=val)
        # de-dup while keeping order
        seen: set[str] = set()
        uniq: list[str] = []
        for item_id in item_ids:
            if item_id not in seen:
                seen.add(item_id)
                uniq.append(item_id)
        return uniq

    @staticmethod
    def _font_height(font: ImageFont.FreeTypeFont | None, sample: str = "测") -> int:
        if not font:
            return 0
        x0, y0, x1, y1 = font.getbbox(sample)
        return max(0, y1 - y0)

    @staticmethod
    def _is_allowed_image_url(url: str) -> bool:
        try:
            parsed = urlparse(url)
        except Exception:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        for domain in STEAM_IMAGE_DOMAINS:
            if host == domain or host.endswith("." + domain):
                return True
        return False

    def _get_poll_start_time(self) -> tuple[int, int]:
        raw = str(self._cfg("poll_start_time", "00:00")).strip()
        match = re.match(r"^(\d{1,2}):(\d{1,2})$", raw)
        if not match:
            return 0, 0
        hour = max(0, min(23, int(match.group(1))))
        minute = max(0, min(59, int(match.group(2))))
        return hour, minute

    def _get_poll_interval_sec(self) -> int:
        try:
            interval = int(self._cfg("poll_interval_sec", 600))
        except Exception:
            interval = 600
        return max(30, interval)

    def _next_poll_time(self, now: datetime) -> datetime:
        hour, minute = self._get_poll_start_time()
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now <= start:
            return start
        interval = self._get_poll_interval_sec()
        elapsed = (now - start).total_seconds()
        k = math.ceil(elapsed / interval)
        return start + timedelta(seconds=k * interval)

    # --- state ---
    def _load_state(self) -> dict[str, str]:
        if not self._state_path.exists():
            return {}
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            self._debug(f"load state failed: {exc}")
            return {}

    def _save_state(self, state: dict[str, str]) -> None:
        temporary = self._state_path.with_name(self._state_path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._state_path)
        except Exception as exc:
            self._log_warn("state", "state persistence failed", error_type=type(exc).__name__)
            raise
        finally:
            temporary.unlink(missing_ok=True)

    # --- polling ---
    def trigger_manual_poll(self) -> tuple[bool, str]:
        if self._terminating or self._stop_event.is_set():
            return False, "插件正在重载或关闭，请稍后再试"
        if not bool(self._cfg("enable_push", True)):
            return False, "插件当前已停用，请先启用插件"
        if self._webui_poll_state.get("status") == "running" or (
            self._manual_poll_task is not None and not self._manual_poll_task.done()
        ):
            return False, "当前已有轮询任务正在执行中"

        async def _runner() -> None:
            if not self._try_acquire_poll_lock():
                return
            try:
                self._webui_poll_state.update(
                    status="running",
                    last_started=datetime.now().astimezone().isoformat(),
                    last_error="",
                )
                await self._poll_once()
                self._webui_poll_state.update(
                    status="success",
                    last_finished=datetime.now().astimezone().isoformat(),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self._webui_poll_state.update(
                    status="failed",
                    last_finished=datetime.now().astimezone().isoformat(),
                    last_error="手动触发轮询发生错误，请查看插件日志。",
                )
                logger.exception("[alice_steam][poll] manual trigger failed")

        self._manual_poll_task = asyncio.create_task(_runner())
        return True, "已触发一次立即轮询"

    async def _poll_loop(self):
        while not self._stop_event.is_set():
            if not self._is_current_poll_instance():
                self._release_poll_lock()
                self._log_warn("poll", "stale poll instance detected; exiting loop")
                break
            now = datetime.now().astimezone()
            next_run = self._next_poll_time(now)
            self._webui_poll_state["next_run"] = next_run.isoformat()
            wait_sec = max(0, (next_run - now).total_seconds())
            self._log_debug("poll", "next schedule", now=now.isoformat(), next=next_run.isoformat(), wait_sec=int(wait_sec))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
                if self._stop_event.is_set():
                    break
            except asyncio.TimeoutError:
                pass
            if not self._is_current_poll_instance():
                self._release_poll_lock()
                self._log_warn("poll", "stale poll instance detected before execution")
                break
            if not self._try_acquire_poll_lock():
                self._log_debug("poll", "skip: lock held by another instance")
                continue
            try:
                self._webui_poll_state.update(
                    status="running",
                    last_started=datetime.now().astimezone().isoformat(),
                    last_error="",
                )
                await self._poll_once()
                self._webui_poll_state.update(
                    status="success",
                    last_finished=datetime.now().astimezone().isoformat(),
                )
            except Exception:
                self._webui_poll_state.update(
                    status="failed",
                    last_finished=datetime.now().astimezone().isoformat(),
                    last_error="最近一次轮询发生错误，请查看插件日志。",
                )
                logger.exception("[alice_steam][poll] loop execution failed")


    async def _deliver_poll_payload(
        self,
        targets: list[NotifyTarget],
        sections: list[AppSection],
        publish_text: str,
        query_text: str,
        card_kind: str,
        mode: str,
        target_guard=None,
    ) -> PushResult:
        guard_kwargs = {"target_guard": target_guard} if target_guard else {}
        if mode == "text":
            text = self._build_text_message(
                sections,
                publish_text,
            )
            return await self._push_text(targets, text, **guard_kwargs)

        image_bytes = await self._render_card(
            sections,
            publish_text,
            query_text,
            card_kind=card_kind,
        )
        if not image_bytes:
            text = self._build_text_message(
                sections,
                publish_text,
            )
            return await self._push_text(targets, text, **guard_kwargs)

        image_result = await self._push_image(
            targets,
            image_bytes,
            **guard_kwargs,
        )
        if not image_result.failed:
            return image_result

        self._log_warn(
            "poll",
            "image target failed, fallback to text",
            card_kind=card_kind,
            failed_count=len(image_result.failed),
        )
        text = self._build_text_message(
            sections,
            publish_text,
        )
        text_result = await self._push_text(
            image_result.failed,
            text,
            **guard_kwargs,
        )
        succeeded_targets = set(image_result.succeeded)
        succeeded_targets.update(text_result.succeeded)
        failed_targets = set(text_result.failed)
        uncertain_targets = set(image_result.uncertain)
        uncertain_targets.update(text_result.uncertain)
        return PushResult(
            succeeded=[
                target for target in targets
                if target in succeeded_targets
            ],
            failed=[
                target for target in targets
                if target in failed_targets
            ],
            uncertain=[
                target for target in targets
                if target in uncertain_targets
            ],
        )

    async def _manual_query(self, umo: str | None = None, query_kind: str = "all"):
        profile = None
        if umo is not None:
            try:
                profile = self._resolve_subscriptions().get(self._subscription_target(umo).umo)
            except ValueError:
                return None, "会话订阅配置无效"
            if profile is None:
                return None, "当前会话尚未订阅"
        await self._ensure_http_client()
        trace = self._next_trace_id("manual")
        kind = str(query_kind or "all").strip().lower()
        if kind not in {"all", "game", "workshop"}:
            kind = "all"
        want_game = kind in {"all", "game"}
        want_workshop = kind in {"all", "workshop"}
        want_free_games = want_game and (profile.free_games if profile else self._free_games_enabled())

        appids = list(profile.games) if profile else self._normalize_appids(self._cfg("steam_appids", []))
        workshop_ids = list(profile.workshop) if profile else self._normalize_workshop_item_ids(self._cfg("workshop_item_ids", []))
        workshop_enabled = want_workshop and self._workshop_enabled() and bool(workshop_ids)
        game_source_available = bool(appids) or want_free_games

        if kind == "game" and not game_source_available:
            self._log_warn("manual", "skip: no source for game query", trace=trace, query_kind=kind)
            if kind == "game":
                return None, "\u672a\u914d\u7f6e\u6e38\u620f AppID \u6216\u672a\u542f\u7528\u9650\u65f6\u514d\u8d39\u9886\u53d6\uff0c\u65e0\u6cd5\u67e5\u8be2"

        if kind == "workshop" and not workshop_enabled:
            self._log_warn("manual", "skip: workshop disabled or ids empty", trace=trace, query_kind=kind)
            if kind == "workshop":
                return None, "\u672a\u542f\u7528\u521b\u610f\u5de5\u574a\u8ba2\u9605\u76d1\u63a7\u6216\u672a\u914d\u7f6e\u8ba2\u9605ID\uff0c\u65e0\u6cd5\u67e5\u8be2"

        if not game_source_available and not workshop_enabled:
            self._log_warn("manual", "skip: no effective source", trace=trace, query_kind=kind)
            return None, "\u672a\u914d\u7f6e\u53ef\u7528\u7684\u67e5\u8be2\u6e90\uff0c\u65e0\u6cd5\u67e5\u8be2"

        max_days = self._get_max_days()
        fetch_count = max(max_days, 50)
        self._log_debug(
            "manual",
            "start",
            trace=trace,
            query_kind=kind,
            app_count=len(appids),
            workshop_count=len(workshop_ids) if workshop_enabled else 0,
            max_days=max_days,
            fetch_count=fetch_count,
            umo=umo,
        )

        updates_by_app: dict[str, list[NewsItem]] = {}
        failed_appids: set[str] = set()
        if want_game:
            fetched_updates, failed_appids = await self._fetch_news_for_appids(
                appids,
                fetch_count,
                only_today=True,
                trace=trace,
            )
            for appid in appids:
                items = fetched_updates.get(appid, [])
                if not items:
                    self._log_debug("manual", "today has no updates", trace=trace, appid=appid)
                    continue
                updates_by_app[appid] = items

        workshop_all = await self._fetch_workshop_news_items(workshop_ids) if workshop_enabled else []
        workshop_updates = self._filter_today_items(workshop_all) if workshop_all else []
        free_game_items_result = await self._fetch_free_game_items() if want_free_games else []
        free_game_items = list(free_game_items_result or [])

        if (
            want_game
            and free_game_items
            and not updates_by_app
            and not workshop_updates
            and not failed_appids
            and self._free_games_manual_only_when_no_news()
        ):
            self._log_debug(
                "manual",
                "free games only path used",
                trace=trace,
                query_kind=kind,
                free_game_count=len(free_game_items),
            )
            game_sections = self._merge_game_sections_with_free_games(
                [],
                free_game_items,
                free_only_when_no_news=True,
            )
            payload_batches = [("game", game_sections)] if game_sections else []
            query_text = datetime.now().strftime("%Y/%m/%d %H:%M")
            mode = profile.mode if profile else str(self._cfg("message_mode", "card")).lower()
            results: list[bytes | str] = []
            for card_kind, sections in payload_batches:
                latest_ts = max(
                    (item.date for sec in sections for item in sec.updates if item.date),
                    default=int(datetime.now().timestamp()),
                )
                publish_text = datetime.fromtimestamp(latest_ts).strftime("%Y/%m/%d %H:%M")
                if mode == "text":
                    results.append(self._build_text_message(sections, publish_text))
                    continue
                image_bytes = await self._render_card(
                    sections,
                    publish_text,
                    query_text,
                    card_kind=card_kind,
                )
                results.append(image_bytes if image_bytes else self._build_text_message(sections, publish_text))
            return results, None

        notice = ""
        free_games_only_without_appids = bool(want_game and free_game_items and not appids)
        if not updates_by_app and not workshop_updates:
            if max_days > 1:
                notice = f"\u6ca1\u6709\u627e\u5230\u5f53\u5929\u7684\u66f4\u65b0\u4fe1\u606f\uff0c\u4ee5\u4e0b\u662f\u6700\u8fd1 {max_days} \u5929\u7684\u66f4\u65b0\u5185\u5bb9"
            else:
                notice = "\u6ca1\u6709\u627e\u5230\u5f53\u5929\u7684\u66f4\u65b0\u4fe1\u606f\uff0c\u4ee5\u4e0b\u662f\u6700\u8fd1\u4e00\u6b21\u7684\u66f4\u65b0\u5185\u5bb9"
            if want_game:
                fetched_updates, failed_appids = await self._fetch_news_for_appids(
                    appids,
                    fetch_count,
                    only_today=False,
                    trace=trace,
                )
                for appid in appids:
                    items = self._filter_recent_days(
                        fetched_updates.get(appid, []),
                        max_days,
                    )
                    if not items:
                        self._log_debug("manual", "fallback has no updates", trace=trace, appid=appid)
                        continue
                    updates_by_app[appid] = items
            if workshop_all:
                # Workshop fallback keeps latest item of each subscribed ID.
                workshop_updates = workshop_all
            self._log_debug(
                "manual",
                "fallback path used",
                trace=trace,
                query_kind=kind,
                app_count=len(updates_by_app),
                workshop_update_count=len(workshop_updates),
                max_days=max_days,
            )

        if not updates_by_app and not workshop_updates and not failed_appids:
            self._log_warn(
                "manual",
                "no updates from all sources",
                trace=trace,
                query_kind=kind,
                appids=",".join(appids),
            )
            if not free_games_only_without_appids:
                return None, "\u672a\u83b7\u53d6\u5230\u66f4\u65b0\u6570\u636e"
            notice = ""

        payload_batches: list[tuple[str, list[AppSection]]] = []
        if want_game and (updates_by_app or free_game_items or failed_appids):
            visible_appids = [appid for appid in appids if appid in updates_by_app]
            llm_deadline = time.monotonic() + self._llm_round_timeout_sec()
            game_sections = (
                await self._build_sections(
                    visible_appids,
                    updates_by_app,
                    umo,
                    llm_deadline=llm_deadline,
                )
                if visible_appids
                else []
            )
            if failed_appids:
                game_sections.extend(await self._build_query_error_sections(failed_appids))
            merged_game_sections = self._merge_game_sections_with_free_games(
                game_sections,
                free_game_items,
                free_only_when_no_news=self._free_games_manual_only_when_no_news() or not appids,
            )
            if merged_game_sections:
                payload_batches.append(("game", merged_game_sections))
        if workshop_enabled:
            workshop_sections = await self._build_workshop_sections(
                workshop_updates, umo=umo
            )
            if workshop_sections:
                payload_batches.append(("workshop", workshop_sections))

        query_text = datetime.now().strftime("%Y/%m/%d %H:%M")
        mode = profile.mode if profile else str(self._cfg("message_mode", "card")).lower()
        results: list[bytes | str] = []
        first_batch = True
        for card_kind, sections in payload_batches:
            latest_ts = max(
                (
                    item.date
                    for sec in sections
                    for item in sec.updates
                    if item.date
                ),
                default=int(datetime.now().timestamp()),
            )
            publish_text = datetime.fromtimestamp(latest_ts).strftime("%Y/%m/%d %H:%M")
            batch_notice = notice if first_batch else ""
            first_batch = False

            if mode == "text":
                results.append(self._build_text_message(sections, publish_text, batch_notice))
                continue

            image_bytes = await self._render_card(
                sections,
                publish_text,
                query_text,
                notice=batch_notice,
                card_kind=card_kind,
            )
            if image_bytes:
                results.append(image_bytes)
            else:
                self._log_warn("manual", "card render failed, fallback text", trace=trace, card_kind=card_kind)
                results.append(self._build_text_message(sections, publish_text, batch_notice))

        self._log_debug("manual", "done", trace=trace, mode=mode, payload_count=len(results))
        return results, None


    def _normalize_manual_commands(self, raw: Any, default_commands: list[str]) -> list[str]:
        commands: list[str] = []
        if isinstance(raw, str):
            parts = [p.strip() for p in raw.split(",")]
            commands.extend([p for p in parts if p])
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                val = str(item).strip()
                if val:
                    commands.append(val)
        else:
            val = str(raw).strip()
            if val:
                commands.append(val)
        if not commands:
            commands = [str(c).strip() for c in default_commands if str(c).strip()]
        # de-dup while keeping order
        seen: set[str] = set()
        uniq: list[str] = []
        for cmd in commands:
            if cmd not in seen:
                seen.add(cmd)
                uniq.append(cmd)
        return uniq

    def _manual_game_query_commands(self) -> list[str]:
        raw = self._cfg("manual_query_game_command", None)
        if raw is None:
            # Backward compatibility for old config key.
            raw = self._cfg("manual_query_command", ["STEAM更新", "steam更新"])
        return self._normalize_manual_commands(raw, ["STEAM更新", "steam更新"])

    def _manual_workshop_query_commands(self) -> list[str]:
        raw = self._cfg("manual_query_workshop_command", ["\u521b\u610f\u5de5\u574a\u66f4\u65b0", "\u5de5\u574a\u66f4\u65b0"])
        return self._normalize_manual_commands(raw, ["\u521b\u610f\u5de5\u574a\u66f4\u65b0", "\u5de5\u574a\u66f4\u65b0"])

    def _manual_free_games_history_commands(self) -> list[str]:
        raw = self._cfg("manual_query_free_games_history_command", ["免费游戏近7天", "免费游戏"])
        return self._normalize_manual_commands(raw, ["免费游戏近7天", "免费游戏"])

    @staticmethod
    def _normalize_manual_command_text(text: str) -> str:
        clean = str(text or "").strip()
        if clean.startswith(("/", "\uFF0F")):
            clean = clean[1:].strip()
        clean = re.sub(r"\s+", " ", clean)
        return clean

    def _match_command(self, text: str, commands: list[str]) -> bool:
        if not commands:
            return False
        normalized_text = self._normalize_manual_command_text(text)
        if not normalized_text:
            return False
        text_cf = normalized_text.casefold()
        normalized_commands = [
            self._normalize_manual_command_text(cmd) for cmd in commands if self._normalize_manual_command_text(cmd)
        ]
        if not normalized_commands:
            return False
        if text_cf in {cmd.casefold() for cmd in normalized_commands}:
            return True
        # Allow suffix args, e.g. "创意工坊更新 3240880604"
        return any(text_cf.startswith(cmd.casefold() + " ") for cmd in normalized_commands)


    @filter.command("STEAM订阅", alias={"steam_sub"})
    async def steam_subscriptions(self, event: AstrMessageEvent, args: GreedyStr):
        """查看或管理当前会话的 Steam 订阅。"""
        yield event.plain_result(await self._subscription_command(event, args))
        event.stop_event()

    @filter.command("STEAM全局订阅", alias={"steam_sub_global"})
    async def steam_global_subscriptions(self, event: AstrMessageEvent, args: GreedyStr):
        """AstrBot 管理员通过完整 UMO 管理指定会话。"""
        yield event.plain_result(await self._subscription_command(event, args, global_scope=True))
        event.stop_event()

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def alice_steam_on_group_message(self, event: AstrMessageEvent):
        async for result in self._alice_steam_on_message(event):
            yield result

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def alice_steam_on_private_message(self, event: AstrMessageEvent):
        async for result in self._alice_steam_on_message(event):
            yield result

    async def _alice_steam_on_message(self, event: AstrMessageEvent):
        game_commands = self._manual_game_query_commands()
        workshop_commands = self._manual_workshop_query_commands()
        free_games_history_commands = self._manual_free_games_history_commands()
        text = self._normalize_manual_command_text(self._get_event_text(event))
        if not text:
            return
        is_game_cmd = self._match_command(text, game_commands)
        is_workshop_cmd = self._match_command(text, workshop_commands)
        is_free_games_history_cmd = self._match_command(text, free_games_history_commands)
        if not is_game_cmd and not is_workshop_cmd and not is_free_games_history_cmd:
            return
        if is_free_games_history_cmd and not is_game_cmd and not is_workshop_cmd:
            query_kind = "free_games_history"
        else:
            query_kind = "game" if is_game_cmd and not is_workshop_cmd else "workshop"
        if is_game_cmd and is_workshop_cmd:
            query_kind = "game"
            self._log_warn(
                "manual_cmd",
                "command overlaps between game/workshop; default to game",
                command=text,
            )

        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        user_id = ""
        for attr in ("get_sender_id", "get_user_id"):
            fn = getattr(event, attr, None)
            if callable(fn):
                try:
                    user_id = str(fn() or "").strip()
                    if user_id:
                        break
                except Exception:
                    continue
        self._log_debug(
            "manual_cmd",
            "command matched",
            command=text,
            query_kind=query_kind,
            group_id=group_id,
            user_id=user_id,
        )
        if not bool(self._cfg("enable_push", True)):
            self._log_warn("manual_cmd", "reject: plugin disabled", group_id=group_id, user_id=user_id)
            yield event.plain_result("插件未启用")
            event.stop_event()
            return

        event_umo = str(event.unified_msg_origin or "").strip()
        if query_kind == "free_games_history" and not group_id:
            yield event.plain_result("近7天免费游戏记录仅支持群聊查询")
            event.stop_event()
            return
        if not self._manual_query_allowed(event_umo):
            self._log_warn(
                "manual_cmd",
                "reject: session not subscribed",
                group_id=group_id,
                user_id=user_id,
            )
            yield event.plain_result("当前会话未启用插件")
            event.stop_event()
            return

        if query_kind == "free_games_history":
            yield event.plain_result(self._format_free_games_history_message())
            event.stop_event()
            return
        if query_kind == "workshop":
            yield event.plain_result("\u6b63\u5728\u67e5\u8be2\u521b\u610f\u5de5\u574a\u66f4\u65b0\uff0c\u8bf7\u7a0d\u540e...")
        else:
            yield event.plain_result("\u6b63\u5728\u67e5\u8be2\u6e38\u620f\u66f4\u65b0\uff0c\u8bf7\u7a0d\u540e...")
        result, err = await self._manual_query(event.unified_msg_origin, query_kind=query_kind)
        if err:
            self._log_warn("manual_cmd", "query failed", group_id=group_id, user_id=user_id, error=err)
            yield event.plain_result(err)
            event.stop_event()
            return
        payloads: list[bytes | str] = []
        if isinstance(result, list):
            payloads = result
        elif result is not None:
            payloads = [result]

        if not payloads:
            yield event.plain_result("暂无更新")
            event.stop_event()
            return

        for payload in payloads:
            if isinstance(payload, bytes):
                path = self._save_temp_image(payload)
                if path:
                    self._log_debug("manual_cmd", "reply image", group_id=group_id, user_id=user_id, path=path)
                    yield event.image_result(path)
                else:
                    self._log_warn("manual_cmd", "reply image failed", group_id=group_id, user_id=user_id)
                    yield event.plain_result("图片生成失败，请稍后重试")
            else:
                self._log_debug("manual_cmd", "reply text", group_id=group_id, user_id=user_id)
                yield event.plain_result(str(payload) or "暂无更新")
        event.stop_event()




    @filter.command("steam_update_ping")
    async def steam_update_ping(self, event: AstrMessageEvent):
        """捕获平台实例信息用于旧群号推送兼容。"""
        self._last_platform_id = str(
            event.get_platform_id() or ""
        ).strip()
        self._last_bot = (
            event.bot
            if isinstance(event, AiocqhttpMessageEvent)
            else None
        )
        self._log_debug(
            "ping",
            "captured sender context",
            platform_ref=self._target_ref(self._last_platform_id),
            has_bot=bool(self._last_bot),
        )
        yield event.plain_result("Steam 更新推送已就绪")


class Main(AliceSteamMonitor):
    async def terminate(self):
        # AstrBot checks the registered class's own methods during reload.
        await super().terminate()
