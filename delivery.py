"""Multi-platform message delivery, fallback handling, and temporary image management."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_session import MessageSession

from .models import NotifyTarget, PushResult


class DeliveryMixin:
    # --- send ---
    async def _push_text(
        self,
        targets: list[NotifyTarget],
        text: str,
        target_guard=None,
    ) -> PushResult:
        chain = MessageChain(chain=[Plain(text)])
        return await self._push_chain(targets, chain, target_guard=target_guard)

    async def _push_image(
        self,
        targets: list[NotifyTarget],
        image_bytes: bytes,
        target_guard=None,
    ) -> PushResult:
        path = self._save_temp_image(image_bytes)
        if not path:
            self._log_warn("push", "save temp image failed")
            return PushResult([], list(targets))
        try:
            chain = MessageChain(chain=[Image(file=path)])
        except Exception as exc:
            self._log_warn(
                "push",
                "build image chain failed",
                error_type=type(exc).__name__,
            )
            return PushResult([], list(targets))
        return await self._push_chain(targets, chain, target_guard=target_guard)

    async def _push_chain(
        self,
        targets: list[NotifyTarget],
        chain: MessageChain,
        target_guard=None,
    ) -> PushResult:
        self._log_debug(
            "push",
            "start",
            target_count=len(targets),
            chain_size=len(chain.chain),
        )
        succeeded: list[NotifyTarget] = []
        failed: list[NotifyTarget] = []
        uncertain: list[NotifyTarget] = []
        for index, target in enumerate(targets, start=1):
            if target_guard and not target_guard(target):
                continue
            outcome = await self._send_to_target(
                target,
                chain,
                target_index=index,
                **({"target_guard": target_guard} if target_guard else {}),
            )
            fields = self._target_log_fields(
                target.umo,
                index,
                legacy=bool(target.legacy_group_id),
            )
            if outcome is True:
                succeeded.append(target)
                self._log_debug("push", "target sent", **fields)
            elif outcome is False:
                failed.append(target)
                self._log_warn("push", "target failed", **fields)
            else:
                uncertain.append(target)
                self._log_warn("push", "target delivery outcome unknown", **fields)
        return PushResult(succeeded, failed, uncertain)

    def _qq_official_group_route_unavailable(self, target: NotifyTarget) -> bool:
        _, message_type, session_id = target.umo.split(":", 2)
        if message_type != "GroupMessage":
            return False
        get_platform = getattr(self.context, "get_platform_inst", None)
        platform = get_platform(target.platform_id) if callable(get_platform) else None
        if platform is None or platform.meta().name not in {
            "qq_official",
            "qq_official_webhook",
        }:
            return False

        # Stock AstrBot can report a matched adapter even when it skipped the send.
        scenes = getattr(platform, "_session_scene", None)
        message_ids = getattr(platform, "_session_last_message_id", None)
        if not isinstance(scenes, dict) or not isinstance(message_ids, dict):
            return False
        group_id = session_id.rsplit("_", 1)[-1]
        proactive = scenes.get(group_id) == "group" and getattr(
            platform, "_allow_group_proactive_send", False,
        )
        return not (proactive or message_ids.get(group_id))

    async def _send_to_target(
        self,
        target: NotifyTarget,
        chain: MessageChain,
        target_index: int,
        target_guard=None,
    ) -> bool | None:
        fields = self._target_log_fields(
            target.umo,
            target_index,
            legacy=bool(target.legacy_group_id),
        )
        try:
            if self._qq_official_group_route_unavailable(target):
                self._log_warn("send", "QQ Official group route unavailable", **fields)
                return False
            sent = await self.context.send_message(
                session=target.umo,
                message_chain=chain,
            )
            if sent is True:
                self._log_debug("send", "via session", **fields)
                return True
            self._log_warn(
                "send",
                "session returned non-confirming result",
                result_type=type(sent).__name__,
                **fields,
            )
            return None
        except NotImplementedError:
            self._log_debug("send", "session route not implemented", **fields)
        except Exception as exc:
            self._log_warn(
                "send",
                "session delivery outcome unknown",
                error_type=type(exc).__name__,
                **fields,
            )
            return None

        if target_guard and not target_guard(target):
            return False
        if not target.legacy_group_id:
            return False
        if target.platform_id != str(
            self._last_platform_id or ""
        ).strip():
            return False
        if not self._last_bot or not hasattr(
            self._last_bot,
            "send_group_msg",
        ):
            return False
        legacy_group_id = target.legacy_group_id
        if not (
            legacy_group_id.isascii()
            and legacy_group_id.isdigit()
        ):
            return False
        try:
            group_id = int(legacy_group_id)
        except (TypeError, ValueError):
            return False
        try:
            await self._last_bot.send_group_msg(
                group_id=group_id,
                message=chain.chain,
            )
            self._log_debug("send", "via bot", **fields)
            return True
        except Exception as exc:
            self._log_warn(
                "send",
                "bot fallback delivery outcome unknown",
                error_type=type(exc).__name__,
                **fields,
            )
            return None

    def _save_temp_image(self, image_bytes: bytes) -> str | None:
        if not image_bytes:
            return None
        temp_dir = self._data_dir / "temp"
        try:
            temp_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            path = temp_dir / f"manual_{ts}.png"
            path.write_bytes(image_bytes)
            self._trim_temp_dir(temp_dir, keep=10)
            return str(path)
        except Exception as exc:
            self._log_warn(
                "push",
                "save temp image failed",
                error_type=type(exc).__name__,
            )
            return None

    def _trim_temp_dir(self, temp_dir: Path, keep: int = 10) -> None:
        try:
            files = [p for p in temp_dir.iterdir() if p.is_file()]
        except Exception:
            return
        if len(files) <= keep:
            return
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            try:
                p.unlink()
            except Exception:
                pass

    def _get_event_text(self, event: AstrMessageEvent) -> str:
        text = (event.message_str or "").strip()
        if text:
            return text
        # fallback to adapter helpers if available
        for attr in ("get_message_plain_text", "get_plain_text", "get_message_text"):
            fn = getattr(event, attr, None)
            if callable(fn):
                try:
                    text = str(fn()).strip()
                    if text:
                        return text
                except Exception:
                    pass
        # fallback to message chain
        msg = getattr(event, "message", None)
        if msg is None:
            msg = getattr(event, "message_chain", None)
        chain = getattr(msg, "chain", None) if msg is not None else None
        parts: list[str] = []
        try:
            if isinstance(chain, list):
                for comp in chain:
                    if isinstance(comp, Plain):
                        parts.append(comp.text or "")
            elif isinstance(msg, MessageChain):
                for comp in msg.chain:
                    if isinstance(comp, Plain):
                        parts.append(comp.text or "")
        except Exception:
            pass
        text = "".join(parts).strip()
        return text

