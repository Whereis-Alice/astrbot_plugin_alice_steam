"""LLM-assisted Steam news summarization, protocol parsing, and result caching."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

from .models import NewsItem


class LlmSummarizerMixin:
    # --- llm helpers ---
    async def _resolve_llm_provider_id(self, umo: str | None) -> str | None:
        provider_id = str(self._cfg("llm_provider_id", "")).strip()
        if provider_id:
            return provider_id
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo or "")
            if provider_id:
                return str(provider_id)
        except Exception as exc:
            self._debug(f"get current chat provider failed: {exc}")
        get_using = getattr(self.context, "get_using_provider", None)
        if callable(get_using):
            try:
                using = get_using(umo=umo) if umo else get_using()
                meta = using.meta() if using is not None and callable(getattr(using, "meta", None)) else None
                pid = getattr(meta, "id", None)
                if pid:
                    return str(pid)
            except Exception as exc:
                self._debug(f"get using provider failed: {exc}")
        try:
            providers = self.context.get_all_providers() or []
        except Exception as exc:
            self._debug(f"list providers failed: {exc}")
            providers = []
        for provider in providers:
            try:
                meta = provider.meta()
                pid = getattr(meta, "id", None)
                if pid:
                    return str(pid)
            except Exception:
                continue
        return None

    def _list_llm_provider_ids(self) -> list[str]:
        try:
            providers = self.context.get_all_providers() or []
        except Exception:
            providers = []
        ids: list[str] = []
        for provider in providers:
            try:
                meta = provider.meta()
                pid = getattr(meta, "id", None)
                if pid:
                    ids.append(str(pid))
            except Exception:
                continue
        return ids

    def _apply_prompt_template(self, template: str, mapping: dict[str, str]) -> str:
        text = template or ""
        for key, value in mapping.items():
            text = text.replace("{" + key + "}", value)
        return text

    def _build_llm_input(
        self,
        items: list[NewsItem],
    ) -> tuple[str, list[str]]:
        try:
            max_chars = int(self._cfg("llm_input_max_chars", 8000))
        except (TypeError, ValueError):
            max_chars = 8000
        max_chars = max(1000, min(max_chars, 20000))
        records: list[list[str]] = []
        ids: list[str] = []
        used_ids: set[str] = set()
        for index, item in enumerate(items, start=1):
            stable_key = str(item.gid or "").strip() or (
                f"{item.appid}|{item.title}|{item.date}|{item.url}"
            )
            item_id = hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:16]
            if item_id in used_ids:
                item_id = f"{item_id}-{index}"
            used_ids.add(item_id)
            ids.append(item_id)
            records.append(
                [
                    item_id,
                    str(item.title or "").strip(),
                    self._format_news_text(item.contents),
                ]
            )

        serialized = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        while len(serialized) > max_chars:
            content_record = max(records, key=lambda record: len(record[2]), default=None)
            if not content_record or not content_record[2]:
                break
            excess = len(serialized) - max_chars
            keep_chars = max(0, len(content_record[2]) - excess - 1)
            content_record[2] = (
                content_record[2][:keep_chars].rstrip() + "…"
                if keep_chars
                else ""
            )
            serialized = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        while len(serialized) > max_chars:
            title_record = max(records, key=lambda record: len(record[1]), default=None)
            if not title_record or not title_record[1]:
                break
            excess = len(serialized) - max_chars
            keep_chars = max(0, len(title_record[1]) - excess - 1)
            title_record[1] = title_record[1][:keep_chars].rstrip() + ("…" if keep_chars else "")
            serialized = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        return serialized, ids

    @staticmethod
    def _llm_cache_key(provider_id: str, prompt: str, max_tokens: int) -> str:
        payload = json.dumps(
            {
                "version": 2,
                "provider_id": provider_id,
                "max_tokens": max_tokens,
                "prompt": prompt,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _load_llm_cache(self) -> dict[str, dict[str, Any]]:
        if self._llm_cache is not None:
            return self._llm_cache
        cache: dict[str, dict[str, Any]] = {}
        if self._llm_cache_path.exists():
            try:
                data = json.loads(self._llm_cache_path.read_text(encoding="utf-8"))
                entries = (
                    data.get("entries")
                    if isinstance(data, dict) and data.get("version") == 2
                    else None
                )
                if isinstance(entries, dict):
                    now = time.time()
                    for key, value in entries.items():
                        if not isinstance(key, str) or not isinstance(value, dict):
                            continue
                        try:
                            created_at = float(value.get("created_at", 0))
                        except (TypeError, ValueError):
                            continue
                        text = str(value.get("text", "")).strip()
                        if text and 0 <= now - created_at <= 86400:
                            cache[key] = {"created_at": created_at, "text": text}
                    while len(cache) > 256:
                        cache.pop(next(iter(cache)))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                self._log_warn(
                    "llm_cache",
                    "load failed; starting with an empty cache",
                    error_type=type(exc).__name__,
                )
        self._llm_cache = cache
        return cache

    def _get_cached_llm_result(
        self,
        cache_key: str,
        expected_ids: set[str],
    ) -> str | None:
        cache = self._load_llm_cache()
        entry = cache.get(cache_key)
        if entry is None:
            return None
        if time.time() - float(entry["created_at"]) > 86400:
            cache.pop(cache_key, None)
            return None
        text = str(entry["text"])
        parsed = self._parse_llm_news_batch(text, expected_ids)
        if parsed is None or set(parsed) != expected_ids:
            cache.pop(cache_key, None)
            return None
        cache.pop(cache_key)
        cache[cache_key] = entry
        return text

    def _save_llm_cache_result(self, cache_key: str, text: str) -> None:
        cache = self._load_llm_cache()
        cache.pop(cache_key, None)
        cache[cache_key] = {"created_at": time.time(), "text": text}
        while len(cache) > 256:
            cache.pop(next(iter(cache)))
        temp_path = self._llm_cache_path.with_suffix(".tmp")
        try:
            temp_path.write_text(
                json.dumps(
                    {"version": 2, "entries": cache},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            temp_path.replace(self._llm_cache_path)
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            self._log_warn(
                "llm_cache",
                "save failed",
                error_type=type(exc).__name__,
            )

    async def _call_llm(
        self,
        prompt: str,
        umo: str | None,
        expected_ids: set[str],
    ) -> str | None:
        provider_id = await self._resolve_llm_provider_id(umo)
        if not provider_id:
            providers = self._list_llm_provider_ids()
            if providers:
                self._debug(f"llm provider not configured. available={providers}")
            else:
                self._debug("llm provider not configured.")
            return None
        max_chars = int(self._cfg("content_max_chars", 800))
        max_tokens = min(2048, max(256, max_chars * 2))
        cache_key = self._llm_cache_key(provider_id, prompt, max_tokens)
        cached_text = self._get_cached_llm_result(cache_key, expected_ids)
        if cached_text:
            self._log_debug("llm", "cache hit", provider_id=provider_id)
            return cached_text
        inflight = self._llm_inflight.get(cache_key)
        if inflight is not None and not inflight.done():
            return await asyncio.shield(inflight)
        task = asyncio.create_task(
            self._request_and_cache_llm(
                cache_key,
                provider_id,
                prompt,
                max_tokens,
                expected_ids,
            )
        )
        self._llm_inflight[cache_key] = task
        return await asyncio.shield(task)

    async def _request_and_cache_llm(
        self,
        cache_key: str,
        provider_id: str,
        prompt: str,
        max_tokens: int,
        expected_ids: set[str],
    ) -> str | None:
        task = asyncio.current_task()
        try:
            text = await self._request_llm(provider_id, prompt, max_tokens)
            parsed = self._parse_llm_news_batch(text, expected_ids) if text else None
            if parsed is not None and set(parsed) == expected_ids:
                self._save_llm_cache_result(cache_key, text)
            elif text:
                self._log_warn(
                    "llm",
                    "batch parse mismatch",
                    provider_id=provider_id,
                    expected=len(expected_ids),
                    parsed=0 if parsed is None else len(parsed),
                    preview=text[:240].replace("\n", "\\n"),
                )
            return text
        finally:
            if self._llm_inflight.get(cache_key) is task:
                self._llm_inflight.pop(cache_key, None)

    async def _request_llm(
        self,
        provider_id: str,
        prompt: str,
        max_tokens: int,
    ) -> str | None:
        t0 = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    max_tokens=max_tokens,
                    temperature=0.2,
                ),
                timeout=self._llm_timeout_sec(),
            )
            self._log_debug(
                "llm",
                "generate ok",
                provider_id=provider_id,
                ms=int((time.perf_counter() - t0) * 1000),
            )
        except asyncio.TimeoutError:
            self._log_warn(
                "llm",
                "request timeout, fallback to plugin mode",
                provider_id=provider_id,
                timeout_sec=self._llm_timeout_sec(),
            )
            return None
        except Exception as exc:
            self._debug(f"llm request failed: {exc}")
            return None
        text = ""
        try:
            if hasattr(resp, "completion_text"):
                text = resp.completion_text or ""
            else:
                text = str(resp)
        except Exception:
            text = str(resp)
        text = self._clean_llm_output(text)
        return text if text else None

    def _clean_llm_output(self, text: str) -> str:
        return self._normalize_llm_news_response(text)

    @staticmethod
    def _normalize_llm_news_response(text: str) -> str:
        if not text:
            return ""
        normalized = str(text).replace("\r\n", "\n").replace("\r", "\n").strip()
        lines = normalized.split("\n")
        if (
            len(lines) >= 2
            and re.fullmatch(r"```[^`]*", lines[0])
            and re.fullmatch(r"```[ \t]*", lines[-1])
        ):
            normalized = "\n".join(lines[1:-1]).strip()
        return normalized

    @staticmethod
    def _strip_llm_protocol_value_prefix(text: str) -> str:
        return re.sub(r"^[ \t]*(?:(?:：|:)[ \t]*)?", "", text, count=1)

    @staticmethod
    def _llm_protocol_marker_present(line: str) -> bool:
        return "【标题】" in line or "【正文】" in line

    @staticmethod
    def _sanitize_llm_protocol_lines(text: str) -> str:
        normalized = LlmSummarizerMixin._normalize_llm_news_response(text)
        lines: list[str] = []
        for line in normalized.split("\n"):
            cleaned = line.replace("【标题】", "").replace("【正文】", "")
            if (
                LlmSummarizerMixin._llm_protocol_marker_present(line)
                and not cleaned.replace("：", "").replace(":", "").strip()
            ):
                continue
            lines.append(cleaned)
        return "\n".join(lines).strip()

    @staticmethod
    def _parse_llm_news_response(text: str) -> tuple[str, str] | None:
        normalized = LlmSummarizerMixin._normalize_llm_news_response(text)
        if not normalized:
            return None
        marker_pattern = re.compile(r"【(?P<kind>标题|正文)】")
        markers = list(marker_pattern.finditer(normalized))
        if [marker.group("kind") for marker in markers] != ["标题", "正文"]:
            return None

        title_region = LlmSummarizerMixin._strip_llm_protocol_value_prefix(
            normalized[markers[0].end() : markers[1].start()]
        )
        title_lines = [line.strip() for line in title_region.split("\n") if line.strip()]
        if len(title_lines) > 1:
            return None
        title = title_lines[0] if title_lines else ""

        body = LlmSummarizerMixin._strip_llm_protocol_value_prefix(
            normalized[markers[1].end() :]
        ).strip()
        if title and LlmSummarizerMixin._title_contains_han_characters(title):
            return title, body
        return "", body

    @staticmethod
    def _extract_json_object_text(normalized: str) -> str:
        start = normalized.find("{")
        end = normalized.rfind("}")
        if start != -1 and end > start:
            return normalized[start : end + 1]
        return normalized

    @staticmethod
    def _parse_llm_news_batch(
        text: str,
        expected_ids: set[str],
    ) -> dict[str, tuple[str, str]] | None:
        normalized = LlmSummarizerMixin._normalize_llm_news_response(text)
        if not normalized:
            return None
        payload = None
        for candidate in (
            normalized,
            LlmSummarizerMixin._extract_json_object_text(normalized),
        ):
            try:
                payload = json.loads(candidate)
                break
            except (TypeError, ValueError):
                payload = None
        if payload is None:
            return None
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            records = payload["items"]
        elif isinstance(payload, list):
            records = payload
        elif isinstance(payload, dict) and ("content" in payload or "title" in payload):
            records = [payload]
        else:
            return None

        parsed: dict[str, tuple[str, str]] = {}
        seen_ids: set[str] = set()
        invalid_ids: set[str] = set()
        for record in records:
            if not isinstance(record, dict):
                continue
            item_id = str(record.get("id", "")).strip()
            if not item_id and len(expected_ids) == 1 and len(records) == 1:
                item_id = next(iter(expected_ids))
            if not item_id:
                continue
            if item_id not in expected_ids:
                if len(expected_ids) == 1 and len(records) == 1:
                    item_id = next(iter(expected_ids))
                else:
                    return None
            if item_id in seen_ids:
                invalid_ids.add(item_id)
                parsed.pop(item_id, None)
                continue
            seen_ids.add(item_id)
            title = record.get("title", "")
            contents = record.get("content")
            if contents is None:
                contents = record.get("contents")
            if not isinstance(title, str) or not isinstance(contents, str):
                invalid_ids.add(item_id)
                continue
            title = title.strip()
            contents = contents.strip()
            if not contents:
                invalid_ids.add(item_id)
                continue
            parsed[item_id] = (title, contents)
        for item_id in invalid_ids:
            parsed.pop(item_id, None)
        return parsed

    @staticmethod
    def _title_contains_han_characters(title: str) -> bool:
        return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ebef\U0002ebf0-\U0002ee5f\U0002f800-\U0002fa1f\U00030000-\U000323af\U000323b0-\U0003347f]", title))

