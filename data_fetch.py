"""Steam News, Feed, Workshop, GamerPower free games, AppDetails, and image fetching."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import html
import json
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import sys
from PIL import Image as _PilImageModule


def _pil_image():
    return sys.modules.get('PIL.Image', _PilImageModule)


PilImage = _PilImageModule

from .models import (
    EPIC_FREE_GAMES_API,
    FREE_GAMES_API,
    MAX_NEWS_IMAGE_BYTES,
    MAX_NEWS_IMAGE_CACHE_FILES,
    MAX_NEWS_IMAGE_PIXELS,
    STEAM_NEWS_API,
    STEAM_NEWS_FEED_API,
    STEAM_WORKSHOP_DETAILS_API,
    AppSection,
    NewsItem,
)


class DataFetchMixin:
    # --- data fetch ---
    def _steam_lang(self) -> str:
        return str(self._cfg("steam_lang", "schinese")).strip() or "schinese"


    @staticmethod
    def _stable_news_gid(item: NewsItem) -> str:
        gid = str(item.gid or "").strip()
        if gid:
            return gid
        raw = f"{item.url}|{item.title}|{item.date}|{item.contents[:120]}"
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]

    def _normalize_news_items(self, items: list[NewsItem]) -> list[NewsItem]:
        merged: dict[str, NewsItem] = {}
        for item in items or []:
            gid = self._stable_news_gid(item)
            if not gid:
                continue
            normalized = NewsItem(
                gid=gid,
                title=item.title,
                url=item.url,
                contents=item.contents,
                date=int(item.date or 0),
                appid=str(item.appid or ""),
                image_url=str(item.image_url or ""),
                image_candidates=tuple(getattr(item, "image_candidates", ()) or ()),
            )
            old = merged.get(gid)
            if old is None:
                merged[gid] = normalized
                continue

            if normalized.date > old.date:
                old.date = normalized.date
            if len(normalized.contents or "") > len(old.contents or ""):
                old.contents = normalized.contents
            if normalized.title and not old.title:
                old.title = normalized.title
            if normalized.url and not old.url:
                old.url = normalized.url
            if normalized.appid and not old.appid:
                old.appid = normalized.appid
            if normalized.image_url and not old.image_url:
                old.image_url = normalized.image_url
            if normalized.image_candidates:
                old.image_candidates = tuple(
                    dict.fromkeys(
                        (*old.image_candidates, *normalized.image_candidates)
                    )
                )

        result = list(merged.values())
        result.sort(key=lambda x: (int(x.date or 0), str(x.gid)), reverse=True)
        return result

    @staticmethod
    def _news_seen_state_key(appid: str) -> str:
        return f"news_seen:{appid}"

    @classmethod
    def _target_delivery_state_key(
        cls,
        target: NotifyTarget,
        source: str,
        item_id: str,
    ) -> str:
        return f"delivery:{cls._target_ref(target.umo)}:{source}:{item_id}"

    def _query_error_notice_due(
        self,
        state: dict[str, str],
        target: NotifyTarget,
        appid: str,
    ) -> bool:
        key = self._target_delivery_state_key(target, "query_error", appid)
        try:
            last_notified = float(state.get(key, "0"))
        except (TypeError, ValueError):
            last_notified = 0
        return time.time() - last_notified >= 6 * 60 * 60

    def _target_news_seen_gids(
        self,
        state: dict[str, str],
        target: NotifyTarget,
        appid: str,
        items: list[NewsItem],
    ) -> set[str]:
        key = self._target_delivery_state_key(target, "news", appid)
        uncertain_key = self._target_delivery_state_key(
            target,
            "news_uncertain",
            appid,
        )
        if key not in state:
            legacy_seen = self._decode_news_seen_state(
                state.get(self._news_seen_state_key(appid), "")
            )
            if not legacy_seen:
                legacy_gid = str(state.get(appid, "")).strip()
                boundary_idx = next(
                    (idx for idx, item in enumerate(items) if item.gid == legacy_gid),
                    -1,
                )
                if boundary_idx >= 0:
                    legacy_seen = [item.gid for item in items[boundary_idx:]]
                elif legacy_gid:
                    legacy_seen = [legacy_gid]
            state[key] = self._encode_seen_gids(legacy_seen)
        return set(
            self._decode_news_seen_state(state.get(key, ""))
            + self._decode_news_seen_state(state.get(uncertain_key, ""))
        )

    def _news_seen_state_limit(self) -> int:
        try:
            limit = int(self._cfg("news_seen_state_limit", 120))
        except Exception:
            limit = 120
        return max(20, min(limit, 500))

    def _encode_seen_gids(self, gids: list[str]) -> str:
        unique_gids = list(dict.fromkeys(str(gid).strip() for gid in gids if str(gid).strip()))
        return json.dumps(unique_gids[: self._news_seen_state_limit()], ensure_ascii=False)

    def _encode_news_seen_state(self, items: list[NewsItem]) -> str:
        gids: list[str] = []
        seen: set[str] = set()
        for item in items:
            gid = str(item.gid or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            gids.append(gid)
            if len(gids) >= self._news_seen_state_limit():
                break
        return json.dumps(gids, ensure_ascii=False)

    @staticmethod
    def _decode_news_seen_state(raw: Any) -> list[str]:
        if raw is None:
            return []
        text = str(raw).strip()
        if not text:
            return []
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except Exception:
            pass
        return [x.strip() for x in text.split(",") if x.strip()]

    @staticmethod
    def _free_games_state_key() -> str:
        return "free_games_active_gids"

    def _free_games_display_timezone_name(self) -> str:
        return str(self._cfg("display_timezone", "")).strip()

    def _free_games_local_date(self):
        return datetime.now(self._get_display_timezone()).date()

    def _load_free_games_history(self) -> dict[str, Any]:
        path = self._free_games_history_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self._log_warn("free_games", "history load failed", error=exc)
            return {}
        days = data.get("days") if isinstance(data, dict) else None
        return days if isinstance(days, dict) else {}

    def _save_free_games_observation(
        self,
        items: list[NewsItem] | None,
    ) -> None:
        today = self._free_games_local_date()
        date_key = today.isoformat()
        days = self._load_free_games_history()
        existing = days.get(date_key)
        if items is None:
            if isinstance(existing, dict) and existing.get("status") == "success":
                return
            days[date_key] = {
                "status": "failed",
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "items": [],
            }
        else:
            previous_items = (
                existing.get("items", [])
                if isinstance(existing, dict) and isinstance(existing.get("items"), list)
                else []
            )
            by_gid: dict[str, dict[str, Any]] = {
                str(item.get("gid") or ""): item
                for item in previous_items
                if isinstance(item, dict) and str(item.get("gid") or "")
            }
            for item in items:
                gid = self._stable_news_gid(item)
                by_gid[gid] = {
                    "gid": gid,
                    "title": item.title[:300],
                    "url": item.url[:2000],
                    "contents": item.contents[:3000],
                    "date": int(item.date or 0),
                    "appid": str(item.appid or "")[:20],
                }
            days[date_key] = {
                "status": "success",
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "items": list(by_gid.values())[:100],
            }

        oldest = (today - timedelta(days=6)).isoformat()
        days = {
            key: value
            for key, value in days.items()
            if isinstance(key, str) and key >= oldest and key <= date_key
        }
        path = self._free_games_history_path
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.write_text(
                json.dumps({"days": days}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(path)
        except OSError as exc:
            self._log_warn("free_games", "history save failed", error=exc)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _get_free_games_calendar(self) -> list[dict[str, Any]]:
        today = self._free_games_local_date()
        records = self._load_free_games_history()
        result: list[dict[str, Any]] = []
        for offset in range(6, -1, -1):
            date_key = (today - timedelta(days=offset)).isoformat()
            record = records.get(date_key)
            if not isinstance(record, dict):
                result.append({"date": date_key, "status": "unknown", "items": []})
                continue
            status = record.get("status")
            result.append(
                {
                    "date": date_key,
                    "status": status if status in {"success", "failed"} else "unknown",
                    "observed_at": record.get("observed_at"),
                    "items": record.get("items", [])
                    if isinstance(record.get("items"), list)
                    else [],
                }
            )
        return result

    def _format_free_games_history_message(self) -> str:
        if not self._free_games_enabled():
            notice = "免费游戏采集已关闭，已有记录可能不完整。\n"
        else:
            notice = ""
        calendar = self._get_free_games_calendar()
        lines = [notice + "近7天限时免费游戏记录（按展示时区）"]
        for day in calendar:
            lines.append(f"\n{day['date']}")
            if day["status"] == "failed":
                lines.append("查询失败，无法确认")
            elif day["status"] == "unknown":
                lines.append("暂无记录")
            elif not day["items"]:
                lines.append("当天未发现限时免费游戏")
            else:
                for item in day["items"]:
                    title = str(item.get("title") or "未知游戏").strip()
                    contents = str(item.get("contents") or "").strip()
                    url = str(item.get("url") or "").strip()
                    lines.append(title)
                    if contents:
                        lines.append(contents)
                    if url:
                        lines.append(url)
        message = "\n".join(lines)
        return message if len(message) <= 3800 else message[:3780].rstrip() + "\n…内容过长，已截断"

    @staticmethod
    def _system_tzinfo():
        def _zoneinfo_name_from_path(path_text: str) -> str:
            raw = str(path_text or "").strip()
            if not raw:
                return ""
            path = Path(raw)
            try:
                resolved = path.resolve()
            except Exception:
                resolved = path
            parts = resolved.parts
            for idx, part in enumerate(parts):
                if part == "zoneinfo" and idx + 1 < len(parts):
                    return "/".join(parts[idx + 1 :])
            return ""

        def _load_zoneinfo(candidate: str):
            tz_name = str(candidate or "").strip()
            if not tz_name:
                return None
            if tz_name.startswith(":"):
                tz_name = tz_name[1:].strip()
            if not tz_name:
                return None
            try:
                return ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError):
                zone_name = _zoneinfo_name_from_path(tz_name)
                if not zone_name:
                    return None
                try:
                    return ZoneInfo(zone_name)
                except (ZoneInfoNotFoundError, ValueError):
                    return None

        for candidate in (
            os.environ.get("TZ", ""),
            Path("/etc/timezone").read_text(encoding="utf-8", errors="ignore").strip()
            if Path("/etc/timezone").is_file()
            else "",
        ):
            tzinfo = _load_zoneinfo(candidate)
            if tzinfo is not None:
                return tzinfo

        for config_path in (Path("/etc/sysconfig/clock"), Path("/etc/conf.d/clock")):
            if not config_path.is_file():
                continue
            try:
                lines = config_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except Exception:
                continue
            for line in lines:
                match = re.match(
                    r'^\s*(?:ZONE|TIMEZONE)\s*=\s*["\']?([^"\']+)["\']?\s*$',
                    line,
                )
                if not match:
                    continue
                tzinfo = _load_zoneinfo(match.group(1))
                if tzinfo is not None:
                    return tzinfo

        localtime_path = Path("/etc/localtime")
        tzinfo = _load_zoneinfo("/etc/localtime")
        if tzinfo is not None:
            return tzinfo
        if localtime_path.is_file():
            try:
                with localtime_path.open("rb") as fh:
                    return ZoneInfo.from_file(fh)
            except Exception:
                pass

        return datetime.now().astimezone().tzinfo or timezone.utc

    def _get_display_timezone(self):
        tz_name = self._free_games_display_timezone_name()
        if not tz_name:
            return self._system_tzinfo()
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            self._log_warn(
                "free_games",
                "invalid display timezone, fallback to system",
                tz_name=tz_name,
            )
            return self._system_tzinfo()

    @staticmethod
    def _parse_free_game_datetime(raw: Any) -> int:
        text = str(raw or "").strip()
        if not text or text.lower() in {"n/a", "null", "none"}:
            return 0
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except Exception:
                continue
        try:
            iso_text = text.replace("Z", "+00:00")
            if "T" not in iso_text and " " in iso_text:
                iso_text = iso_text.replace(" ", "T", 1)
            dt = datetime.fromisoformat(iso_text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            return 0

    @staticmethod
    def _format_free_game_title(title: str, official_name: str = "") -> str:
        base = str(title or "").strip() or "未知游戏"
        official = str(official_name or "").strip()
        if not official or official.casefold() == base.casefold():
            return base
        return f"{base}（{official}）"

    @staticmethod
    def _extract_free_game_appid(entry: dict[str, Any]) -> str:
        if not isinstance(entry, dict):
            return ""
        for key in ("_store_url", "store_url", "open_giveaway_url", "gamerpower_url", "description", "instructions"):
            text = str(entry.get(key) or "").strip()
            if not text:
                continue
            match = re.search(r"/app/(\d+)", text)
            if match:
                return match.group(1)
        return ""

    def _is_free_game_active(self, entry: dict[str, Any], now_ts: int | None = None) -> bool:
        if not isinstance(entry, dict):
            return False
        status = str(entry.get("status") or "").strip().lower()
        if status and status != "active":
            return False
        end_ts = self._parse_free_game_datetime(entry.get("end_date"))
        if end_ts <= 0:
            return False
        current_ts = int(now_ts if now_ts is not None else time.time())
        return end_ts > current_ts

    def _free_game_entry_to_news(
        self,
        entry: dict[str, Any],
        official_name: str = "",
        appid: str = "",
    ) -> NewsItem:
        title = self._format_free_game_title(entry.get("title", ""), official_name)
        url = str(
            entry.get("_store_url")
            or entry.get("store_url")
            or entry.get("open_giveaway_url")
            or entry.get("gamerpower_url")
            or ""
        ).strip()
        gid = str(entry.get("id") or "").strip() or url
        if not gid:
            raw = f"{title}|{entry.get('published_date') or ''}|{entry.get('end_date') or ''}"
            gid = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]
        published_ts = self._parse_free_game_datetime(entry.get("published_date"))
        end_ts = self._parse_free_game_datetime(entry.get("end_date"))
        appid = str(appid or self._extract_free_game_appid(entry)).strip()
        end_text = self._format_free_game_time(end_ts) if end_ts else (str(entry.get("end_date") or "").strip() or "未知")
        worth = str(entry.get("worth") or "").strip() or "未知"
        lines = [
            f"截止时间: {end_text}",
            f"原价: {worth}",
        ]
        return NewsItem(
            gid=gid,
            title=title,
            url=url,
            contents="\n".join(lines),
            date=published_ts or end_ts,
            appid=appid,
            image_url=str(entry.get("thumbnail") or "").strip(),
        )

    async def _resolve_free_game_store_url(self, url: str) -> str:
        target = str(url or "").strip()
        if not target or not self._client:
            return ""
        if "/app/" in target:
            return target
        headers = {"User-Agent": "Mozilla/5.0"}
        try:
            resp = await self._request_with_network_fallback(
                "GET",
                target,
                headers=headers,
                timeout=10,
                follow_redirects=False,
            )
            location = str(resp.headers.get("location") or "").strip()
            if location and "/app/" in location:
                return location
        except Exception as exc:
            self._log_debug("free_games", "store url resolve failed", url=target, error=self._exc_text(exc))
        return ""

    def _split_new_free_game_items(
        self,
        items: list[NewsItem],
        previous_gids: list[str],
    ) -> tuple[list[NewsItem], list[str]]:
        previous = {str(gid).strip() for gid in previous_gids if str(gid).strip()}
        snapshot: list[str] = []
        snapshot_seen: set[str] = set()
        new_items: list[NewsItem] = []
        for item in items or []:
            gid = str(item.gid or "").strip()
            if not gid or gid in snapshot_seen:
                continue
            snapshot_seen.add(gid)
            snapshot.append(gid)
            if gid not in previous:
                new_items.append(item)
        return new_items, snapshot

    @dataclass(frozen=True)
    class PollFreeGameSelection:
        attached_items: list[NewsItem]
        standalone_items: list[NewsItem]

    def _select_poll_free_game_items(
        self,
        has_game_updates: bool,
        active_items: list[NewsItem],
        new_items: list[NewsItem],
    ) -> "DataFetchMixin.PollFreeGameSelection":
        if has_game_updates:
            return self.PollFreeGameSelection(
                attached_items=list(active_items or []),
                standalone_items=[],
            )
        return self.PollFreeGameSelection(
            attached_items=[],
            standalone_items=list(new_items or []),
        )

    def _merge_game_sections_with_free_games(
        self,
        game_sections: list[AppSection],
        free_game_items: list[NewsItem],
        free_only_when_no_news: bool,
    ) -> list[AppSection]:
        merged = list(game_sections or [])
        if not free_game_items:
            return merged
        free_section = AppSection(
            appid="free_games",
            title="限时免费领取",
            updates=list(free_game_items),
        )
        if merged:
            merged.append(free_section)
            return merged
        return [free_section] if free_only_when_no_news else []

    async def _fetch_news(self, appid: str, count: int, only_today: bool = True) -> list[NewsItem]:
        if not self._client:
            raise RuntimeError("Steam HTTP client is not ready")

        api_error: Exception | None = None
        try:
            api_items = await self._fetch_news_api(appid, count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            api_error = exc
            api_items = []
            self._log_warn(
                "fetch",
                "Steam News API failed",
                appid=appid,
                error=self._exc_text(exc),
            )

        source = "api"
        items = api_items
        if not items and self._enable_feed_fallback():
            self._log_debug("fetch", "api empty or failed, fallback to feed", appid=appid)
            try:
                items = await self._fetch_news_feed(appid, count)
                source = "feed"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if api_error is not None:
                    raise RuntimeError(
                        f"Steam News API and feed both failed for AppID {appid}"
                    ) from exc
                self._log_warn(
                    "fetch",
                    "Steam feed fallback failed after an empty API response",
                    appid=appid,
                    error=self._exc_text(exc),
                )
                items = []
        elif api_error is not None:
            raise RuntimeError(f"Steam News API failed for AppID {appid}") from api_error

        if not items:
            self._log_debug("fetch", "query succeeded with no news", appid=appid, only_today=only_today)
            return []

        items = self._normalize_news_items(items)

        if only_today:
            filtered = self._normalize_news_items(self._filter_today_items(items))
            self._log_debug(
                "fetch",
                "news fetched and filtered",
                appid=appid,
                source=source,
                total=len(items),
                today=len(filtered),
            )
            return filtered

        self._log_debug("fetch", "news fetched", appid=appid, source=source, total=len(items))
        return items

    def _epic_free_games_enabled(self) -> bool:
        return self._free_games_enabled() and bool(self._cfg("epic_free_games_enable", True))

    @staticmethod
    def _parse_iso_ts(raw: Any) -> int:
        text = str(raw or "").strip()
        if not text:
            return 0
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            return 0

    def _epic_element_to_news(self, element: dict[str, Any], now_ts: int) -> NewsItem | None:
        promotions = element.get("promotions")
        if not isinstance(promotions, dict):
            return None
        groups = promotions.get("promotionalOffers")
        if not isinstance(groups, list):
            return None

        active_offer: dict[str, Any] | None = None
        for group in groups:
            if not isinstance(group, dict):
                continue
            offers = group.get("promotionalOffers")
            if not isinstance(offers, list):
                continue
            for offer in offers:
                if not isinstance(offer, dict):
                    continue
                discount = offer.get("discountSetting") or {}
                if discount.get("discountPercentage") != 0:
                    continue
                start_ts = self._parse_iso_ts(offer.get("startDate"))
                end_ts = self._parse_iso_ts(offer.get("endDate"))
                if start_ts and start_ts > now_ts:
                    continue
                if end_ts and end_ts <= now_ts:
                    continue
                active_offer = offer
                break
            if active_offer is not None:
                break

        if active_offer is None:
            return None

        title = str(element.get("title") or "").strip()
        if not title or "mystery game" in title.lower():
            return None

        item_id = str(element.get("id") or "").strip() or hashlib.sha1(title.encode("utf-8")).hexdigest()[:12]
        start_ts = self._parse_iso_ts(active_offer.get("startDate")) or now_ts
        end_ts = self._parse_iso_ts(active_offer.get("endDate"))

        slug = ""
        offer_mappings = element.get("offerMappings")
        if isinstance(offer_mappings, list):
            for mapping in offer_mappings:
                if isinstance(mapping, dict) and mapping.get("pageSlug"):
                    slug = str(mapping["pageSlug"]).strip()
                    break
        if not slug:
            catalog_ns = element.get("catalogNs") or {}
            if isinstance(catalog_ns, dict) and isinstance(catalog_ns.get("mappings"), list):
                for mapping in catalog_ns["mappings"]:
                    if isinstance(mapping, dict) and mapping.get("pageSlug"):
                        slug = str(mapping["pageSlug"]).strip()
                        break
        if not slug:
            slug = str(element.get("productSlug") or element.get("urlSlug") or "").strip()
        slug = slug.split("/")[0].strip()
        url = (
            f"https://store.epicgames.com/zh-CN/p/{slug}"
            if slug
            else "https://store.epicgames.com/zh-CN/free-games"
        )

        image_url = ""
        key_images = element.get("keyImages")
        if isinstance(key_images, list):
            preferred = ("OfferImageWide", "DieselStoreFrontWide", "Thumbnail", "VaultClosed")
            for ptype in preferred:
                for img in key_images:
                    if isinstance(img, dict) and img.get("type") == ptype and img.get("url"):
                        image_url = str(img["url"]).strip()
                        break
                if image_url:
                    break
            if not image_url:
                for img in key_images:
                    if isinstance(img, dict) and img.get("url"):
                        image_url = str(img["url"]).strip()
                        break

        price_info = (element.get("price") or {}).get("totalPrice") or {}
        fmt_price = (price_info.get("fmtPrice") or {}) if isinstance(price_info, dict) else {}
        original_price = str(fmt_price.get("originalPrice") or "").strip()

        lines = ["平台: Epic Games"]
        if original_price and original_price not in {"0", "¥0.00", "$0.00"}:
            lines.append(f"原价: {original_price}")
        if end_ts:
            lines.append(f"截止时间: {self._format_time(end_ts)}")
        desc = str(element.get("description") or "").strip()
        if desc:
            lines.append(f"简介: {self._summarize_text(desc, 160)}")

        return NewsItem(
            gid=f"epic_free:{item_id}:{start_ts}",
            title=f"[Epic 限免] {title}",
            url=url,
            contents="\n".join(lines),
            date=start_ts,
            appid="free_games",
            image_url=image_url,
            image_candidates=(image_url,) if image_url else (),
        )

    async def _fetch_epic_free_game_items(self) -> list[NewsItem] | None:
        if not self._client or not self._epic_free_games_enabled():
            return []
        try:
            resp = await self._request_with_network_fallback(
                "GET",
                EPIC_FREE_GAMES_API,
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            self._log_warn("epic_free_games", "request failed", error=self._exc_text(exc))
            return None

        elements = (
            payload.get("data", {})
            .get("Catalog", {})
            .get("searchStore", {})
            .get("elements", [])
            if isinstance(payload, dict)
            else []
        )
        if not isinstance(elements, list):
            return []

        now_ts = int(time.time())
        items: list[NewsItem] = []
        for elem in elements:
            if not isinstance(elem, dict):
                continue
            news_item = self._epic_element_to_news(elem, now_ts)
            if news_item is not None:
                items.append(news_item)
        return items

    async def _fetch_steam_free_game_items(self) -> list[NewsItem] | None:
        if not self._client or not self._free_games_enabled():
            return []
        try:
            resp = await self._request_with_network_fallback(
                "GET",
                FREE_GAMES_API,
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            self._log_warn("free_games", "request failed", error=self._exc_text(exc))
            return None
        if isinstance(payload, dict):
            if self._is_no_active_free_games_payload(payload):
                return []
            payload = self._extract_free_games_payload_list(payload)

        if not isinstance(payload, list):
            self._log_warn("free_games", "unexpected payload", payload_type=type(payload).__name__)
            return None

        active_entries = [
            entry for entry in payload
            if isinstance(entry, dict) and self._is_free_game_active(entry)
        ]
        if not active_entries:
            return []

        open_urls: list[str] = []
        for entry in active_entries:
            open_url = str(entry.get("open_giveaway_url") or "").strip()
            if open_url and open_url not in open_urls:
                open_urls.append(open_url)
        store_url_map: dict[str, str] = {}
        if open_urls:
            results = await asyncio.gather(
                *[self._resolve_free_game_store_url(url) for url in open_urls],
                return_exceptions=True,
            )
            for open_url, store_url in zip(open_urls, results):
                if isinstance(store_url, Exception):
                    continue
                clean_url = str(store_url or "").strip()
                if clean_url:
                    store_url_map[open_url] = clean_url

        enriched_entries: list[dict[str, Any]] = []
        for entry in active_entries:
            enriched = dict(entry)
            open_url = str(enriched.get("open_giveaway_url") or "").strip()
            if open_url and open_url in store_url_map:
                enriched["_store_url"] = store_url_map[open_url]
            enriched_entries.append(enriched)

        appids: list[str] = []
        for entry in enriched_entries:
            appid = self._extract_free_game_appid(entry)
            if appid and appid not in appids:
                appids.append(appid)
        official_names: dict[str, str] = {}
        if appids:
            results = await asyncio.gather(
                *[self._get_free_game_official_name(appid) for appid in appids],
                return_exceptions=True,
            )
            for appid, name in zip(appids, results):
                if isinstance(name, Exception):
                    continue
                clean_name = str(name or "").strip()
                if clean_name:
                    official_names[appid] = clean_name

        return [
            self._free_game_entry_to_news(
                entry,
                official_name=official_names.get(self._extract_free_game_appid(entry), ""),
                appid=self._extract_free_game_appid(entry),
            )
            for entry in enriched_entries
        ]

    async def _fetch_free_game_items(self) -> list[NewsItem] | None:
        if not self._client or not self._free_games_enabled():
            return []
        steam_task = self._fetch_steam_free_game_items()
        epic_task = (
            self._fetch_epic_free_game_items()
            if self._epic_free_games_enabled()
            else None
        )
        if epic_task is not None:
            steam_items, epic_items = await asyncio.gather(steam_task, epic_task)
        else:
            steam_items = await steam_task
            epic_items = []

        if steam_items is None and (epic_task is None or epic_items is None):
            self._save_free_games_observation(None)
            return None

        combined: list[NewsItem] = []
        if steam_items:
            combined.extend(steam_items)
        if epic_items:
            combined.extend(epic_items)

        combined = self._normalize_news_items(combined)
        combined.sort(key=lambda item: (item.date, item.title), reverse=True)
        self._save_free_games_observation(combined)
        return combined

    @staticmethod
    def _is_no_active_free_games_payload(payload: dict[str, Any]) -> bool:
        status = str(payload.get("status", "")).strip()
        status_message = str(payload.get("status_message", "")).strip().lower()
        return status == "0" and "no active giveaways" in status_message

    @staticmethod
    def _extract_free_games_payload_list(payload: dict[str, Any]) -> Any:
        for key in ("giveaways", "data", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        return payload

    async def _fetch_workshop_details(self, item_ids: list[str]) -> list[dict[str, Any]]:
        if not self._client:
            self._log_warn("workshop", "http client not ready")
            return []
        if not item_ids:
            return []

        async def _request(ids: list[str]) -> tuple[list[dict[str, Any]] | None, Exception | None]:
            url = f"{self._workshop_api_base()}{STEAM_WORKSHOP_DETAILS_API}"
            data: dict[str, Any] = {"itemcount": len(ids)}
            for i, item_id in enumerate(ids):
                data[f"publishedfileids[{i}]"] = item_id
            api_key = str(self._cfg("steam_web_api_key", "")).strip()
            if api_key:
                data["key"] = api_key
            last_exc: Exception | None = None
            attempts = self._workshop_api_retry_attempts()
            for attempt in range(1, attempts + 1):
                try:
                    resp = await self._request_with_network_fallback(
                        "POST",
                        url,
                        data=data,
                        timeout=self._workshop_timeout_sec(),
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    details = payload.get("response", {}).get("publishedfiledetails", []) or []
                    return [item for item in details if isinstance(item, dict)], None
                except Exception as exc:
                    last_exc = exc
                    if attempt < attempts:
                        await asyncio.sleep(0.6 * attempt)
                    continue
            self._log_warn(
                "workshop",
                "details request failed",
                error=self._exc_text(last_exc),
                count=len(ids),
                attempts=attempts,
            )
            return None, last_exc

        batch, batch_err = await _request(item_ids)
        if batch is not None:
            self._log_debug("workshop", "details request ok", count=len(batch), mode="batch")
            return batch

        if len(item_ids) <= 1:
            return []

        # If network itself is unreachable, per-ID fallback usually only adds long delay.
        if isinstance(batch_err, httpx.RequestError | httpx.TimeoutException):
            self._log_warn("workshop", "skip single fallback due network error", count=len(item_ids))
            return []

        # Fallback: query each ID independently to avoid one bad item affecting all.
        merged: list[dict[str, Any]] = []
        for item_id in item_ids:
            single, _ = await _request([item_id])
            if single:
                merged.extend(single)
        self._log_debug("workshop", "details request fallback done", count=len(merged), mode="single")
        return merged

    @staticmethod
    def _extract_meta_content(page_text: str, key: str) -> str:
        if not page_text:
            return ""
        # Match both `property=` and `name=` style meta tags.
        patterns = [
            rf'<meta\s+[^>]*property=["\']{re.escape(key)}["\'][^>]*content=["\']([^"\']+)["\'][^>]*>',
            rf'<meta\s+[^>]*name=["\']{re.escape(key)}["\'][^>]*content=["\']([^"\']+)["\'][^>]*>',
        ]
        for pattern in patterns:
            match = re.search(pattern, page_text, flags=re.I | re.S)
            if match:
                return html.unescape(match.group(1).strip())
        return ""

    @staticmethod
    def _strip_html_text(raw_text: str) -> str:
        if not raw_text:
            return ""
        text = re.sub(r"<[^>]+>", "", raw_text, flags=re.S)
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    def _parse_workshop_time_text(self, text: str) -> int:
        clean = self._strip_html_text(text)
        if not clean:
            return 0
        clean = clean.replace(" at ", " @ ")
        now = datetime.now()
        fmts = [
            "%d %b, %Y @ %I:%M%p",
            "%d %b @ %I:%M%p",
            "%d %b, %Y @ %H:%M",
            "%d %b @ %H:%M",
        ]
        for fmt in fmts:
            try:
                parsed = datetime.strptime(clean, fmt)
                if "%Y" not in fmt:
                    parsed = parsed.replace(year=now.year)
                    if parsed > now + timedelta(days=2):
                        parsed = parsed.replace(year=now.year - 1)
                return int(parsed.timestamp())
            except Exception:
                continue
        return 0

    def _extract_workshop_timestamp(self, page_text: str) -> int:
        if not page_text:
            return 0
        # First prefer raw unix timestamp embedded in script payload.
        ts_patterns = [
            r'"time_updated"\s*:\s*"?(?P<ts>\d{9,13})"?',
            r"time_updated\\\"\s*:\s*(?P<ts>\d{9,13})",
            r"'time_updated'\s*:\s*(?P<ts>\d{9,13})",
        ]
        for pattern in ts_patterns:
            match = re.search(pattern, page_text, flags=re.I)
            if not match:
                continue
            try:
                ts = int(match.group("ts"))
                if ts > 10_000_000_000:
                    ts //= 1000
                if ts > 0:
                    return ts
            except Exception:
                continue

        # Fallback to visible "Updated" row.
        left_labels = re.findall(
            r'<div class="detailsStatLeft">\s*(.*?)\s*</div>',
            page_text,
            flags=re.I | re.S,
        )
        right_values = re.findall(
            r'<div class="detailsStatRight">\s*(.*?)\s*</div>',
            page_text,
            flags=re.I | re.S,
        )
        for idx, left in enumerate(left_labels):
            label = self._strip_html_text(left).lower()
            if "updated" not in label:
                continue
            if idx >= len(right_values):
                continue
            ts = self._parse_workshop_time_text(right_values[idx])
            if ts > 0:
                return ts
        return 0

    @staticmethod
    def _parse_steamcommunity_author_path(path: str) -> str:
        p = str(path or "").strip().lstrip("/")
        if p.startswith("profiles/"):
            return p.split("/", 1)[1].strip()
        if p.startswith("id/"):
            return p.split("/", 1)[1].strip()
        return ""

    def _extract_workshop_author_from_item_page(self, page_text: str) -> str:
        if not page_text:
            return ""
        m = re.search(
            r"Created by[\s\S]{0,800}?href=[\"']https?://steamcommunity\.com/(?P<path>(?:profiles/\d{17}|id/[A-Za-z0-9_\-]+))",
            page_text,
            flags=re.I,
        )
        if m:
            return self._parse_steamcommunity_author_path(m.group("path"))
        m = re.search(
            r"href=[\"']https?://steamcommunity\.com/(?P<path>(?:profiles/\d{17}|id/[A-Za-z0-9_\-]+))",
            page_text,
            flags=re.I,
        )
        if m:
            return self._parse_steamcommunity_author_path(m.group("path"))
        return ""

    def _extract_workshop_changelog_note(self, page_text: str) -> str:
        if not page_text:
            return ""
        lower = page_text.lower()
        idx = lower.find("workshopannouncement")
        if idx < 0:
            return ""
        chunk = page_text[idx : idx + 8000]
        m = re.search(r"<p[^>]*>(?P<note>.*?)</p>", chunk, flags=re.I | re.S)
        if not m:
            return ""
        return self._strip_html_text(m.group("note"))

    def _extract_workshop_author_from_changelog_page(self, page_text: str) -> str:
        if not page_text:
            return ""
        lower = page_text.lower()
        idx = lower.find("workshopannouncement")
        if idx < 0:
            return ""
        chunk = page_text[idx : idx + 4000]
        m = re.search(
            r"changelog author[\s\S]{0,500}?href=[\"']https?://steamcommunity\.com/(?P<path>(?:profiles/\d{17}|id/[A-Za-z0-9_\-]+))",
            chunk,
            flags=re.I,
        )
        if not m:
            return ""
        return self._parse_steamcommunity_author_path(m.group("path"))

    def _build_workshop_content(self, workshop_id: str, author: str, ts: int, change_text: str) -> str:
        lines = [f"ID: {workshop_id}"]
        if author:
            lines.append(f"作者ID: {author}")
        lines.append(f"更新时间: {self._format_time(ts)}")
        lines.append(f"改动: {change_text or '暂无'}")
        return "\n".join(lines)

    def _extract_workshop_author_from_contents(self, contents: str) -> str:
        if not contents:
            return ""
        m = re.search(r"作者ID:\s*(.+)", contents)
        return m.group(1).strip() if m else ""

    async def _fetch_workshop_changelog_meta(self, workshop_id: str) -> tuple[str, str]:
        if not self._client or not workshop_id:
            return "", ""
        url = f"https://steamcommunity.com/sharedfiles/filedetails/changelog/{workshop_id}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        attempts = self._workshop_url_retry_attempts()
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._request_with_network_fallback(
                    "GET",
                    url,
                    headers=headers,
                    timeout=self._workshop_timeout_sec(),
                    follow_redirects=True,
                )
                resp.raise_for_status()
                text = resp.text
                note = self._extract_workshop_changelog_note(text)
                author = self._extract_workshop_author_from_changelog_page(text)
                return note, author
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    await asyncio.sleep(0.4 * attempt)
                continue
        self._log_warn(
            "workshop_changelog",
            "changelog request failed",
            workshop_id=workshop_id,
            error=self._exc_text(last_exc),
        )
        return "", ""

    def _workshop_page_to_news(
        self,
        workshop_id: str,
        page_text: str,
        final_url: str = "",
    ) -> NewsItem | None:
        if not workshop_id or not page_text:
            return None

        # Title
        title = ""
        match = re.search(
            r'<div class="workshopItemTitle">\s*(.*?)\s*</div>',
            page_text,
            flags=re.I | re.S,
        )
        if match:
            title = self._strip_html_text(match.group(1))
        if not title:
            title = self._extract_meta_content(page_text, "og:title")
        if not title:
            title_tag = re.search(r"<title>(.*?)</title>", page_text, flags=re.I | re.S)
            if title_tag:
                title = self._strip_html_text(title_tag.group(1))
        if title.lower().startswith("steam workshop::"):
            title = title.split("::", 1)[-1].strip()
        if not title:
            title = f"创意工坊项目 {workshop_id}"

        # App ID
        appid = ""
        for pattern in [
            r'"consumer_app_id"\s*:\s*"?(?P<id>\d+)"?',
            r'"consumer_appid"\s*:\s*"?(?P<id>\d+)"?',
            r'data-miniprofile-appid="(?P<id>\d+)"',
            r"/app/(?P<id>\d+)",
        ]:
            m = re.search(pattern, page_text, flags=re.I)
            if m:
                appid = str(m.group("id")).strip()
                break

        # URL path: use author id shown in page link.
        author = self._extract_workshop_author_from_item_page(page_text)

        # Updated timestamp
        ts = self._extract_workshop_timestamp(page_text)
        if ts <= 0:
            return None

        # Summary
        summary_raw = self._extract_meta_content(page_text, "og:description")
        if not summary_raw:
            summary_raw = self._extract_meta_content(page_text, "description")
        summary_raw = re.sub(r"^Steam Workshop:\s*", "", summary_raw, flags=re.I).strip()
        summary = self._summarize_text(summary_raw, 180) if summary_raw else ""

        # Cover image
        image_url = self._extract_meta_content(page_text, "og:image")

        item_url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
        if final_url and "filedetails/?id=" in final_url:
            item_url = final_url.split("&", 1)[0]

        content_lines = [f"ID: {workshop_id}"]
        if author:
            content_lines.append(f"作者ID: {author}")
        content_lines.append(f"更新时间: {self._format_time(ts)}")
        content_lines.append(f"摘要: {summary or '暂无'}")

        return NewsItem(
            gid=f"{workshop_id}:{ts}",
            title=title,
            url=item_url,
            contents=self._build_workshop_content(workshop_id, author, ts, ""),
            date=ts,
            appid=appid,
            image_url=image_url,
        )

    async def _fetch_workshop_detail_by_url(self, workshop_id: str) -> NewsItem | None:
        if not self._client or not workshop_id:
            return None
        self._last_workshop_url_network_error = False
        item_url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}&l=english"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        last_exc: Exception | None = None
        attempts = self._workshop_url_retry_attempts()
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._request_with_network_fallback(
                    "GET",
                    item_url,
                    headers=headers,
                    timeout=self._workshop_timeout_sec(),
                    follow_redirects=True,
                )
                resp.raise_for_status()
                news = self._workshop_page_to_news(workshop_id, resp.text, str(resp.url))
                if news:
                    self._log_debug("workshop_url", "url fallback hit", workshop_id=workshop_id, attempt=attempt)
                else:
                    self._log_warn("workshop_url", "url parse failed", workshop_id=workshop_id)
                return news
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    await asyncio.sleep(0.6 * attempt)
                continue
        if isinstance(last_exc, httpx.RequestError | httpx.TimeoutException):
            self._last_workshop_url_network_error = True
        self._log_warn("workshop_url", "url fallback failed", workshop_id=workshop_id, error=self._exc_text(last_exc))
        return None

    def _workshop_item_to_news(self, item: dict[str, Any]) -> NewsItem | None:
        workshop_id = str(item.get("publishedfileid") or "").strip()
        if not workshop_id:
            return None
        title = str(item.get("title") or f"创意工坊项目 {workshop_id}").strip()
        time_updated_raw = item.get("time_updated")
        try:
            ts = int(time_updated_raw or 0)
        except Exception:
            ts = 0
        if ts <= 0:
            return None
        url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
        preview_url = str(item.get("preview_url") or "").strip()
        appid = str(
            item.get("consumer_app_id")
            or item.get("consumer_appid")
            or item.get("creator_app_id")
            or item.get("creator_appid")
            or ""
        ).strip()
        author = str(item.get("creator") or "").strip()
        summary_raw = str(item.get("file_description") or "").strip()
        summary = self._summarize_text(summary_raw, 180) if summary_raw else ""
        content_lines = [f"ID: {workshop_id}"]
        if author:
            content_lines.append(f"作者ID: {author}")
        content_lines.append(f"更新时间: {self._format_time(ts)}")
        content_lines.append(f"摘要: {summary or '暂无'}")
        return NewsItem(
            gid=f"{workshop_id}:{ts}",
            title=title,
            url=url,
            contents=self._build_workshop_content(workshop_id, author, ts, ""),
            date=ts,
            appid=appid,
            image_url=preview_url,
        )

    async def _fetch_workshop_news_items(self, item_ids: list[str] | None = None) -> list[NewsItem]:
        if not self._workshop_enabled():
            return []
        if item_ids is None:
            item_ids = self._normalize_workshop_item_ids(self._cfg("workshop_item_ids", []))
        if not item_ids:
            return []
        details = await self._fetch_workshop_details(item_ids)
        detail_map: dict[str, dict[str, Any]] = {}
        for detail in details:
            workshop_id = str(detail.get("publishedfileid") or "").strip()
            if workshop_id:
                detail_map[workshop_id] = detail

        items: list[NewsItem] = []
        url_network_unreachable = False
        for workshop_id in item_ids:
            news: NewsItem | None = None
            from_api = False

            detail = detail_map.get(workshop_id)
            if detail:
                news = self._workshop_item_to_news(detail)
                if news:
                    from_api = True
                    self._log_debug("workshop", "api hit", workshop_id=workshop_id)
                else:
                    self._log_warn("workshop", "api miss, fallback to url", workshop_id=workshop_id)
            else:
                self._log_warn("workshop", "api miss, fallback to url", workshop_id=workshop_id)

            if not news:
                if url_network_unreachable:
                    self._log_warn("workshop", "skip url fallback due previous network timeout", workshop_id=workshop_id)
                else:
                    news = await self._fetch_workshop_detail_by_url(workshop_id)
                    if news is None and self._last_workshop_url_network_error:
                        url_network_unreachable = True

            if news:
                if news.title and not news.title.startswith("创意工坊 #"):
                    consumer_app = (
                        str(detail.get("consumer_app_id") or "").strip()
                        if isinstance(detail, dict)
                        else ""
                    ) or str(news.appid or "").strip()
                    self._remember_workshop_meta(workshop_id, news.title, consumer_app)
                change_note_raw, url_author = await self._fetch_workshop_changelog_meta(workshop_id)
                change_note = self._summarize_text(change_note_raw, 180) if change_note_raw else "暂无"
                if from_api:
                    # API path: keep official creator field.
                    author = str(detail.get("creator") or "").strip() if isinstance(detail, dict) else ""
                else:
                    # URL path: use the author id shown in URL/page.
                    author = url_author or self._extract_workshop_author_from_contents(news.contents)
                news.contents = self._build_workshop_content(workshop_id, author, news.date, change_note)
                items.append(news)
            else:
                self._log_warn("workshop", "skip item after api+url miss", workshop_id=workshop_id)

        items.sort(key=lambda x: x.date, reverse=True)
        return items

    async def _collect_workshop_updates_for_poll(
        self,
        state: dict[str, str],
    ) -> tuple[list[NewsItem], dict[str, str]]:
        items = await self._fetch_workshop_news_items()
        if not items:
            return [], {}

        updates: list[NewsItem] = []
        state_updates: dict[str, str] = {}
        push_on_first = self._workshop_push_on_first_seen()
        for item in items:
            workshop_id = item.gid.split(":", 1)[0]
            state_key = f"workshop:{workshop_id}"
            prev_raw = str(state.get(state_key, "")).strip()
            try:
                prev_ts = int(prev_raw) if prev_raw else 0
            except Exception:
                prev_ts = 0

            if prev_ts <= 0:
                state_updates[state_key] = str(item.date)
                if push_on_first:
                    updates.append(item)
                continue

            if item.date > prev_ts:
                updates.append(item)
                state_updates[state_key] = str(item.date)
            elif state_key not in state:
                state_updates[state_key] = str(item.date)

        updates.sort(key=lambda x: x.date, reverse=True)
        return updates, state_updates

    async def _build_workshop_sections(
        self,
        items: list[NewsItem],
        umo: str | None = None,
        llm_deadline: float | None = None,
    ) -> list[AppSection]:
        if not items:
            return []
        grouped: dict[str, list[NewsItem]] = {}
        for item in sorted(items, key=lambda x: x.date, reverse=True):
            appid = str(item.appid or "").strip()
            if not appid.isdigit():
                appid = "unknown"
            grouped.setdefault(appid, []).append(item)

        appids = [aid for aid in grouped.keys() if aid.isdigit()]
        app_names = await self._resolve_app_names(appids) if appids else {}

        order = sorted(
            grouped.keys(),
            key=lambda aid: max((it.date for it in grouped.get(aid, []) if it.date), default=0),
            reverse=True,
        )

        mode = str(self._cfg("content_process_mode", "plugin")).lower().strip()
        if mode == "llm" and hasattr(self, "_build_sections_llm"):
            ws_order = [f"workshop:{aid}" for aid in order]
            ws_grouped = {f"workshop:{aid}": grouped[aid] for aid in order}
            try:
                llm_sections = await self._build_sections_llm(
                    ws_order,
                    ws_grouped,
                    umo,
                    llm_deadline,
                )
            except Exception as exc:
                self._log_warn("llm", "workshop llm summarization failed", error=exc)
                llm_sections = None
            if llm_sections is not None:
                sections: list[AppSection] = []
                for sec in llm_sections:
                    aid = str(sec.appid).removeprefix("workshop:")
                    title = app_names.get(aid, "未知游戏") if aid != "unknown" else "未知游戏"
                    sections.append(
                        AppSection(
                            appid=f"workshop:{aid}",
                            title=title,
                            updates=sec.updates,
                            llm_fallback=sec.llm_fallback,
                            query_error=sec.query_error,
                        )
                    )
                return sections

        sections = []
        for aid in order:
            title = app_names.get(aid, "未知游戏") if aid != "unknown" else "未知游戏"
            sections.append(
                AppSection(
                    appid=f"workshop:{aid}",
                    title=title,
                    updates=grouped.get(aid, []),
                )
            )
        return sections

    async def _fetch_news_api(self, appid: str, count: int) -> list[NewsItem]:
        params = {
            "appid": appid,
            "count": max(1, count),
            "maxlength": 0,
            "format": "json",
            "l": self._steam_lang(),
        }
        api_key = str(self._cfg("steam_web_api_key", "")).strip()
        has_key = bool(api_key)
        if api_key:
            params["key"] = api_key
        try:
            resp = await self._request_with_network_fallback("GET", STEAM_NEWS_API, params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            self._log_warn("fetch_api", "request failed", appid=appid, error=self._exc_text(exc), has_key=has_key)
            raise

        if not isinstance(data, dict):
            raise ValueError("Steam News API response is not an object")
        appnews = data.get("appnews")
        if not isinstance(appnews, dict):
            raise ValueError("Steam News API response is missing appnews")
        items = appnews.get("newsitems", []) or []
        if not isinstance(items, list):
            raise ValueError("Steam News API newsitems is not a list")

        results: list[NewsItem] = []
        skipped_external = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url", ""))
            if self._is_external_news(
                url,
                bool(item.get("is_external_url", False)),
            ):
                skipped_external += 1
                continue
            contents = str(item.get("contents", ""))
            image_candidates = self._extract_news_image_candidates(contents)
            results.append(
                NewsItem(
                    gid=str(item.get("gid", "")),
                    title=str(item.get("title", "")),
                    url=url,
                    contents=contents,
                    date=int(item.get("date", 0)),
                    appid=str(appid),
                    image_url=image_candidates[0] if image_candidates else "",
                    image_candidates=tuple(image_candidates),
                )
            )
        self._log_debug(
            "fetch_api",
            "request ok",
            appid=appid,
            status=resp.status_code,
            item_count=len(results),
            skipped_external=skipped_external,
            has_key=has_key,
        )
        return results

    @staticmethod
    def _feed_text_to_plain(text: str) -> str:
        if not text:
            return ""
        text = html.unescape(text)
        text = re.sub(r"(?i)<br\s*/?>", "\n", text)
        text = re.sub(r"(?is)<[^>]+>", "", text)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    @staticmethod
    def _gid_from_feed(link: str, title: str, ts: int) -> str:
        link = (link or "").strip()
        official_gid = DataFetchMixin._official_announcement_gid(link)
        if official_gid:
            return official_gid
        match = re.search(r"/view/(\d+)", link)
        if match:
            return match.group(1)
        raw = f"{link}|{title}|{ts}"
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]

    @staticmethod
    def _official_announcement_gid(url: str) -> str:
        try:
            parsed = urlparse(str(url or ""))
        except ValueError:
            return ""
        if parsed.hostname not in {"steamstore-a.akamaihd.net", "store.steampowered.com"}:
            return ""
        match = re.fullmatch(
            r"/news/externalpost/steam_community_announcements/(\d+)/?",
            parsed.path,
        )
        return match.group(1) if match else ""

    @staticmethod
    def _is_external_news(url: str, is_external_url: bool = False) -> bool:
        # Steam's own announcement redirects are also marked external by the
        # News API. Keep those while continuing to exclude third-party feeds.
        if DataFetchMixin._official_announcement_gid(url):
            return False
        if is_external_url:
            return True
        path = urlparse(str(url or "")).path.lower().rstrip("/")
        return "/news/externalpost/" in f"{path}/"

    @staticmethod
    def _parse_feed_pub_ts(pub_date: str) -> int:
        if not pub_date:
            return 0
        try:
            dt = parsedate_to_datetime(pub_date)
            if dt is None:
                return 0
            return int(dt.timestamp())
        except Exception:
            return 0

    def _feed_image_candidates(self, item: ET.Element, description: str) -> tuple[str, ...]:
        candidates: list[str] = []
        markup = html.unescape(description or "")
        for match in re.finditer(
            r"(?is)<img\b[^>]*?\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
            markup,
        ):
            source = next((value for value in match.groups() if value), "")
            for url in self._extract_news_image_candidates(source):
                if url not in candidates:
                    candidates.append(url)
        for child in item.iter():
            if child.tag.rsplit("}", 1)[-1].lower() != "enclosure":
                continue
            for url in self._extract_news_image_candidates(child.attrib.get("url", "")):
                if url not in candidates:
                    candidates.append(url)
        return tuple(candidates)

    def _first_feed_image_url(self, item: ET.Element, description: str) -> str:
        candidates = self._feed_image_candidates(item, description)
        return candidates[0] if candidates else ""

    async def _fetch_news_feed(self, appid: str, count: int) -> list[NewsItem]:
        feed_url = STEAM_NEWS_FEED_API.format(appid=appid)
        params = {"l": self._steam_lang()}
        timeout = self._get_feed_timeout_sec()
        try:
            resp = await self._request_with_network_fallback("GET", feed_url, params=params, timeout=timeout)
            resp.raise_for_status()
            body = resp.text
        except Exception as exc:
            self._log_warn("fetch_feed", "request failed", appid=appid, error=self._exc_text(exc))
            raise

        try:
            root = ET.fromstring(body)
        except Exception as exc:
            self._log_warn("fetch_feed", "xml parse failed", appid=appid, error=exc)
            raise

        items = root.findall(".//item")
        max_count = max(1, count)
        results: list[NewsItem] = []
        skipped_external = 0
        for item in items:
            if len(results) >= max_count:
                break
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if self._is_external_news(link):
                skipped_external += 1
                continue
            pub_date = (item.findtext("pubDate") or "").strip()
            desc = (item.findtext("description") or "").strip()
            ts = self._parse_feed_pub_ts(pub_date)
            gid = self._gid_from_feed(link, title, ts)
            image_candidates = self._feed_image_candidates(item, desc)
            results.append(
                NewsItem(
                    gid=gid,
                    title=title,
                    url=link,
                    contents=self._feed_text_to_plain(desc),
                    date=ts,
                    appid=str(appid),
                    image_url=image_candidates[0] if image_candidates else "",
                    image_candidates=image_candidates,
                )
            )
        self._log_debug(
            "fetch_feed",
            "request ok",
            appid=appid,
            status=resp.status_code,
            item_count=len(results),
            skipped_external=skipped_external,
        )
        return results

    def _filter_today_items(self, items: list[NewsItem]) -> list[NewsItem]:
        if not items:
            return []
        now = datetime.now().astimezone()
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = int(start_of_day.timestamp())
        return [item for item in items if item.date >= start_ts]

    def _filter_recent_days(self, items: list[NewsItem], max_days: int) -> list[NewsItem]:
        if not items:
            return []
        max_days = max(1, max_days)
        tz = datetime.now().astimezone().tzinfo
        items_sorted = sorted(items, key=lambda x: x.date, reverse=True)
        day_keys: list[tuple[int, int, int]] = []
        keep_days: set[tuple[int, int, int]] = set()
        for item in items_sorted:
            dt = datetime.fromtimestamp(item.date, tz)
            key = (dt.year, dt.month, dt.day)
            if key not in keep_days:
                day_keys.append(key)
                keep_days.add(key)
                if len(day_keys) >= max_days:
                    break
        return [
            item
            for item in items_sorted
            if (datetime.fromtimestamp(item.date, tz).year,
                datetime.fromtimestamp(item.date, tz).month,
                datetime.fromtimestamp(item.date, tz).day) in keep_days
        ]

    def _normalize_appids(self, raw_list: Any) -> list[str]:
        appids: list[str] = []
        seen: set[str] = set()
        for item in raw_list or []:
            val = str(item).strip()
            if not val or val in seen:
                continue
            seen.add(val)
            appids.append(val)
        return appids

    async def _fetch_news_for_appids(
        self,
        appids: list[str],
        count: int,
        *,
        only_today: bool,
        trace: str = "",
    ) -> tuple[dict[str, list[NewsItem]], set[str]]:
        if not appids:
            return {}, set()

        semaphore = self._get_news_query_semaphore()

        async def fetch_one(appid: str) -> tuple[str, list[NewsItem]]:
            started = time.perf_counter()
            async with semaphore:
                items = await self._fetch_news(
                    appid,
                    count,
                    only_today=only_today,
                )
            self._log_debug(
                "fetch",
                "appid query finished",
                trace=trace,
                appid=appid,
                item_count=len(items),
                ms=int((time.perf_counter() - started) * 1000),
                only_today=only_today,
            )
            return appid, items

        results = await asyncio.gather(
            *(fetch_one(appid) for appid in appids),
            return_exceptions=True,
        )
        updates_by_app: dict[str, list[NewsItem]] = {}
        error_count = 0
        for appid, result in zip(appids, results):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                error_count += 1
                self._log_warn(
                    "fetch",
                    "appid query failed",
                    trace=trace,
                    appid=appid,
                    error_type=type(result).__name__,
                )
                continue
            result_appid, items = result
            updates_by_app[result_appid] = items
        self._log_debug(
            "fetch",
            "appid query batch finished",
            trace=trace,
            app_count=len(appids),
            concurrency=self._game_query_concurrency(),
            result_count=len(updates_by_app),
            error_count=error_count,
            only_today=only_today,
        )
        failed_appids = {
            appid
            for appid, result in zip(appids, results)
            if isinstance(result, BaseException)
        }
        return updates_by_app, failed_appids

    def _appid_map_path(self) -> Path:
        return self._data_dir / "appid_name_map.json"

    def _bundled_appid_map_path(self) -> Path:
        return Path(__file__).with_name("appid_map.json")

    def _load_manual_appid_name_map(self) -> dict[str, Any]:
        path = self._manual_appid_name_map_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self._debug(f"load manual appid map failed: {exc}")
            return {}
        return (
            {str(key): value for key, value in data.items()}
            if isinstance(data, dict)
            else {}
        )

    def _load_appid_name_map(self) -> dict[str, Any]:
        if self._appid_name_map is not None:
            return self._appid_name_map

        bundled_map: dict[str, Any] = {}
        bundled_path = self._bundled_appid_map_path()
        if bundled_path.exists():
            try:
                data = json.loads(bundled_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    bundled_map = {str(key): value for key, value in data.items()}
                else:
                    self._debug("load bundled appid map failed: root is not an object")
            except Exception as exc:
                self._debug(f"load bundled appid map failed: {exc}")

        cached_map: dict[str, Any] = {}
        cache_path = self._appid_map_path()
        if cache_path.exists():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cached_map = {str(key): value for key, value in data.items()}
                else:
                    self._debug("load appid name cache failed: root is not an object")
            except Exception as exc:
                self._debug(f"load appid name cache failed: {exc}")

        # Bundled/manual names take precedence; the data-dir file stores fetched names.
        merged_map = dict(cached_map)
        for appid, bundled_value in bundled_map.items():
            cached_value = cached_map.get(appid)
            if isinstance(bundled_value, dict) and isinstance(cached_value, dict):
                merged_map[appid] = {**cached_value, **bundled_value}
            else:
                merged_map[appid] = bundled_value
        self._auto_appid_name_map = deepcopy(merged_map)
        for appid, manual_value in self._load_manual_appid_name_map().items():
            automatic_value = merged_map.get(appid)
            if isinstance(manual_value, dict) and isinstance(automatic_value, dict):
                merged_map[appid] = {**automatic_value, **manual_value}
            else:
                merged_map[appid] = manual_value
        self._appid_name_map = merged_map
        return self._appid_name_map

    def _save_appid_name_map(self) -> None:
        if self._auto_appid_name_map is None:
            return
        try:
            path = self._appid_map_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(self._auto_appid_name_map, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self._debug(f"save appid map failed: {exc}")

    def _load_name_cache(self) -> dict[str, Any]:
        if self._name_cache is not None:
            return self._name_cache
        if self._name_cache_path.exists():
            try:
                data = json.loads(self._name_cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._name_cache = {str(k): v for k, v in data.items()}
                    return self._name_cache
            except Exception as exc:
                self._debug(f"load name cache failed: {exc}")
        self._name_cache = {}
        return self._name_cache

    def _get_name_cache_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_name_cache_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._name_cache_lock = lock
        return lock

    @staticmethod
    def _app_name_fallback(appid: str) -> str:
        return f"AppID {appid}"

    @staticmethod
    def _name_cache_value(value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            return str(value.get("value") or "").strip()
        return ""

    def _get_negative_name_cache_value(self, value: Any) -> str | None:
        if not isinstance(value, dict) or value.get("status") != "retry_exhausted":
            return None
        try:
            retry_after = float(value.get("retry_after", 0))
        except (TypeError, ValueError):
            return None
        if retry_after > time.time():
            return self._name_cache_value(value) or None
        return None

    def _appdetails_retry_attempts(self) -> int:
        try:
            value = int(self._cfg("appdetails_retry_attempts", 3))
        except Exception:
            value = 3
        return max(1, min(value, 5))

    @staticmethod
    def _is_retryable_appdetails_status(status_code: int) -> bool:
        return status_code == 429 or status_code >= 500

    @classmethod
    def _is_retryable_appdetails_exception(cls, exc: Exception) -> bool:
        if isinstance(exc, (httpx.RequestError, httpx.TimeoutException, ValueError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            response = exc.response
            return bool(response and cls._is_retryable_appdetails_status(response.status_code))
        return False

    async def _save_name_cache_value(self, cache_key: str, value: Any) -> None:
        cache = self._load_name_cache()
        async with self._get_name_cache_lock():
            cache[cache_key] = value
            self._save_name_cache()

    async def _query_app_name_by_lang(self, appid: str, lang: str) -> str:
        appid_map = self._load_appid_name_map()
        cache_key = f"{appid}:{lang}"
        attempts = self._appdetails_retry_attempts()
        fallback = self._app_name_fallback(appid)

        if not getattr(self, "_client", None):
            return fallback

        for attempt in range(1, attempts + 1):
            try:
                resp = await self._request_with_network_fallback(
                    "GET",
                    "https://store.steampowered.com/api/appdetails",
                    params={"appids": appid, "l": lang},
                    timeout=10,
                )
                if self._is_retryable_appdetails_status(resp.status_code):
                    resp.raise_for_status()
                if 400 <= resp.status_code < 500:
                    resp.raise_for_status()
                    return fallback
                resp.raise_for_status()
                data = resp.json()
                entry = data.get(str(appid)) or data.get(int(appid)) or {}
                if not isinstance(entry, dict):
                    raise ValueError("invalid appdetails entry")
                if entry.get("success") is False:
                    return fallback
                if not entry.get("success") or not isinstance(entry.get("data"), dict):
                    raise ValueError("incomplete appdetails response")
                name = str(entry["data"].get("name", "")).strip()
                if not name:
                    return fallback

                await self._save_name_cache_value(cache_key, name)
                async with self._get_name_cache_lock():
                    current = appid_map.get(str(appid))
                    if isinstance(current, dict):
                        current[str(lang)] = name
                    elif current:
                        current = {"default": str(current), str(lang): name}
                    else:
                        current = {str(lang): name}
                    appid_map[str(appid)] = current
                    if self._auto_appid_name_map is None:
                        self._auto_appid_name_map = {}
                    automatic = self._auto_appid_name_map.get(str(appid))
                    if isinstance(automatic, dict):
                        automatic[str(lang)] = name
                    elif automatic:
                        self._auto_appid_name_map[str(appid)] = {
                            "default": str(automatic),
                            str(lang): name,
                        }
                    else:
                        self._auto_appid_name_map[str(appid)] = {str(lang): name}
                    self._save_appid_name_map()
                return name
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._is_retryable_appdetails_exception(exc):
                    self._log_debug(
                        "appdetails",
                        "non-retryable name query failure",
                        appid=appid,
                        error_type=type(exc).__name__,
                    )
                    return fallback
                self._log_debug(
                    "appdetails",
                    "name query attempt failed",
                    appid=appid,
                    attempt=attempt,
                    attempts=attempts,
                    error_type=type(exc).__name__,
                )
                if attempt < attempts:
                    await asyncio.sleep(2)

        now = int(time.time())
        await self._save_name_cache_value(
            cache_key,
            {
                "value": fallback,
                "status": "retry_exhausted",
                "failed_at": now,
                "retry_after": now + 600,
            },
        )
        return fallback

    def _save_name_cache(self) -> None:
        if self._name_cache is None:
            return
        try:
            self._name_cache_path.write_text(
                json.dumps(self._name_cache, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self._debug(f"save name cache failed: {exc}")

    def _pick_name_from_map(self, value: Any, lang: str) -> str:
        if not value:
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            for key in (lang, lang.lower(), lang.upper()):
                if key in value:
                    return str(value[key]).strip()
            for key in ("default", "english", "en", "name"):
                if key in value:
                    return str(value[key]).strip()
        return ""

    async def _get_app_name_by_lang(self, appid: str, lang: str) -> str:
        lang = str(lang or "schinese").strip().lower() or "schinese"
        appid = str(appid or "").strip()
        fallback = self._app_name_fallback(appid)
        if not appid.isdigit():
            return fallback
        appid_map = self._load_appid_name_map()
        mapped = self._pick_name_from_map(appid_map.get(str(appid)), lang)
        if mapped:
            return mapped

        cache = self._load_name_cache()
        cache_key = f"{appid}:{lang}"
        if cache_key in cache:
            cached_name = self._name_cache_value(cache[cache_key])
            if isinstance(cache[cache_key], str) and cached_name:
                return cached_name
            negative_name = self._get_negative_name_cache_value(cache[cache_key])
            if negative_name:
                return negative_name

        inflight = getattr(self, "_app_name_inflight", None)
        if inflight is None:
            inflight = {}
            self._app_name_inflight = inflight
        existing = inflight.get(cache_key)
        if existing is not None and not existing.done():
            return await existing

        task = asyncio.create_task(self._query_app_name_by_lang(appid, lang))
        inflight[cache_key] = task
        try:
            return await task
        finally:
            if inflight.get(cache_key) is task:
                inflight.pop(cache_key, None)

    async def _get_app_name(self, appid: str) -> str:
        lang = str(self._cfg("steam_lang", "schinese")).strip().lower() or "schinese"
        return await self._get_app_name_by_lang(appid, lang)

    async def _get_free_game_official_name(self, appid: str) -> str:
        if not str(appid or "").strip().isdigit():
            return ""
        name = await self._get_app_name_by_lang(str(appid).strip(), "schinese")
        if name.startswith("AppID "):
            return ""
        return name

    async def _resolve_app_names(self, appids: list[str]) -> dict[str, str]:
        if not appids:
            return {}
        tasks = [self._get_app_name(appid) for appid in appids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        names: dict[str, str] = {}
        for appid, name in zip(appids, results):
            if isinstance(name, Exception):
                names[appid] = f"AppID {appid}"
            else:
                names[appid] = str(name)
        return names

    # --- session group name & workshop metadata cache ---
    def _load_session_meta_cache(self) -> dict[str, dict[str, Any]]:
        if self._session_meta_cache is not None:
            return self._session_meta_cache
        path = getattr(self, "_session_meta_path", None)
        data: dict[str, dict[str, Any]] = {}
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for key, val in raw.items():
                        if isinstance(val, dict):
                            data[str(key)] = val
            except Exception:
                pass
        self._session_meta_cache = data
        return data

    def _save_session_meta_cache(self) -> None:
        path = getattr(self, "_session_meta_path", None)
        cache = self._session_meta_cache
        if path is None or cache is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

    def _remember_session_group_name(self, umo: str, group_name: str) -> None:
        clean_umo = str(umo or "").strip()
        clean_name = str(group_name or "").strip()[:120]
        if not clean_umo or not clean_name:
            return
        cache = self._load_session_meta_cache()
        existing = cache.get(clean_umo)
        if existing and existing.get("group_name") == clean_name and time.time() - float(existing.get("updated_at") or 0) < 3600:
            return
        cache[clean_umo] = {"group_name": clean_name, "updated_at": int(time.time())}
        self._save_session_meta_cache()

    def _get_cached_group_name(self, umo: str) -> str:
        cache = self._load_session_meta_cache()
        entry = cache.get(str(umo or "").strip())
        if isinstance(entry, dict):
            return str(entry.get("group_name") or "").strip()
        return ""

    async def _resolve_group_name(self, umo: str, force: bool = False) -> str:
        clean_umo = str(umo or "").strip()
        parts = clean_umo.split(":", 2)
        if len(parts) != 3 or parts[1] != "GroupMessage":
            return ""
        platform_id, _, group_id = parts
        cache = self._load_session_meta_cache()
        cached = cache.get(clean_umo)
        if (
            not force
            and isinstance(cached, dict)
            and cached.get("group_name")
            and time.time() - float(cached.get("updated_at") or 0) < 86400
        ):
            return str(cached["group_name"]).strip()

        ctx = getattr(self, "context", None)
        pm = getattr(ctx, "platform_manager", None) if ctx is not None else None
        get_insts = getattr(pm, "get_insts", None) if pm is not None else None
        insts = get_insts() if callable(get_insts) else []
        candidates = []
        for inst in insts or []:
            meta_fn = getattr(inst, "meta", None)
            meta = meta_fn() if callable(meta_fn) else None
            inst_id = str(getattr(meta, "id", "") or "").strip()
            inst_name = str(getattr(meta, "name", "") or "").strip()
            if inst_id == platform_id or inst_name == platform_id:
                candidates.insert(0, inst)
            else:
                candidates.append(inst)

        resolved = ""
        for inst in candidates:
            get_client = getattr(inst, "get_client", None)
            client = get_client() if callable(get_client) else getattr(inst, "bot", None)
            if client is None:
                continue
            try:
                # OneBot / aiocqhttp
                get_group_info = getattr(client, "get_group_info", None)
                if callable(get_group_info) and group_id.isdigit():
                    info = await asyncio.wait_for(
                        get_group_info(group_id=int(group_id), no_cache=bool(force)),
                        timeout=3.5,
                    )
                    if isinstance(info, dict):
                        resolved = str(info.get("group_name") or "").strip()
                        if resolved:
                            break
                # Telegram
                get_chat = getattr(client, "get_chat", None)
                if callable(get_chat):
                    chat_id: Any = int(group_id) if group_id.lstrip("-").isdigit() else group_id
                    chat = await asyncio.wait_for(get_chat(chat_id), timeout=3.5)
                    resolved = str(getattr(chat, "title", "") or "").strip()
                    if resolved:
                        break
                # Discord
                get_channel = getattr(client, "get_channel", None)
                if callable(get_channel) and group_id.isdigit():
                    ch = get_channel(int(group_id))
                    if ch is None and callable(getattr(client, "fetch_channel", None)):
                        ch = await asyncio.wait_for(client.fetch_channel(int(group_id)), timeout=3.5)
                    resolved = str(getattr(ch, "name", "") or "").strip()
                    if resolved:
                        break
                # Satori
                guild_get = getattr(client, "guild_get", None)
                if callable(guild_get):
                    g = await asyncio.wait_for(guild_get(guild_id=group_id), timeout=3.5)
                    resolved = str(getattr(g, "name", "") or "").strip()
                    if resolved:
                        break
            except Exception:
                continue

        if resolved:
            self._remember_session_group_name(clean_umo, resolved)
            return resolved
        return self._get_cached_group_name(clean_umo)

    def _load_workshop_meta_cache(self) -> dict[str, dict[str, Any]]:
        if self._workshop_meta_cache is not None:
            return self._workshop_meta_cache
        path = getattr(self, "_workshop_meta_path", None)
        data: dict[str, dict[str, Any]] = {}
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for key, val in raw.items():
                        if isinstance(val, dict):
                            data[str(key)] = val
            except Exception:
                pass
        self._workshop_meta_cache = data
        return data

    def _save_workshop_meta_cache(self) -> None:
        path = getattr(self, "_workshop_meta_path", None)
        cache = self._workshop_meta_cache
        if path is None or cache is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

    def _remember_workshop_meta(
        self,
        item_id: str,
        title: str,
        consumer_app_id: str = "",
        preview_url: str = "",
    ) -> None:
        clean_id = str(item_id or "").strip()
        clean_title = str(title or "").strip()[:180]
        if not clean_id or not clean_title:
            return
        cache = self._load_workshop_meta_cache()
        existing = cache.get(clean_id) if isinstance(cache.get(clean_id), dict) else {}
        clean_preview = str(preview_url or "").strip() or str(existing.get("preview_url") or "").strip()
        cache[clean_id] = {
            "title": clean_title,
            "consumer_app_id": str(consumer_app_id or "").strip() or str(existing.get("consumer_app_id") or "").strip(),
            "preview_url": clean_preview,
            "updated_at": int(time.time()),
        }
        self._save_workshop_meta_cache()

    async def _download_workshop_cover(
        self,
        item_id: str,
        preview_url: str,
        force: bool = False,
    ) -> bool:
        clean_id = str(item_id or "").strip()
        clean_url = str(preview_url or "").strip()
        cover_dir = getattr(self, "_workshop_cover_dir", None)
        if not clean_id.isdigit() or cover_dir is None:
            return False
        cover_path = cover_dir / f"{clean_id}.jpg"
        if not force and cover_path.is_file() and cover_path.stat().st_size > 0:
            return True
        if not clean_url or not self._is_allowed_image_url(clean_url):
            return cover_path.is_file()
        try:
            await self._ensure_http_client()
            if self._client is None:
                return cover_path.is_file()
            target_url = self._rewrite_url(clean_url) if hasattr(self, "_rewrite_url") else clean_url
            resp = await self._client.get(target_url, timeout=8, follow_redirects=True)
            if resp.status_code != 200:
                return cover_path.is_file()
            raw = resp.content
            if not raw or len(raw) > MAX_NEWS_IMAGE_BYTES:
                return cover_path.is_file()
            cover_dir.mkdir(parents=True, exist_ok=True)
            tmp = cover_path.with_name(f".{clean_id}.{uuid.uuid4().hex}.tmp")
            try:
                with _pil_image().open(BytesIO(raw)) as img:
                    img.convert("RGB").save(tmp, format="JPEG", quality=86)
            except Exception:
                tmp.write_bytes(raw)
            os.replace(tmp, cover_path)
            return True
        except Exception:
            return cover_path.is_file()

    async def _resolve_workshop_names(
        self,
        item_ids: list[str],
        force: bool = False,
    ) -> dict[str, dict[str, Any]]:
        clean_ids = [str(v).strip() for v in item_ids if str(v).strip().isdigit()]
        if not clean_ids:
            return {}
        cache = self._load_workshop_meta_cache()
        cover_dir = getattr(self, "_workshop_cover_dir", None)
        missing = [
            wid
            for wid in clean_ids
            if force
            or not (isinstance(cache.get(wid), dict) and cache[wid].get("title"))
            or (
                cover_dir is not None
                and not (cover_dir / f"{wid}.jpg").is_file()
                and not (isinstance(cache.get(wid), dict) and cache[wid].get("preview_url"))
            )
        ]
        if missing:
            await self._ensure_http_client()
            resolved_ids: set[str] = set()
            try:
                details = await self._fetch_workshop_details(missing)
                for row in details or []:
                    if not isinstance(row, dict):
                        continue
                    wid = str(row.get("publishedfileid") or "").strip()
                    title = str(row.get("title") or "").strip()
                    app_id = str(row.get("consumer_app_id") or "").strip()
                    preview_url = str(row.get("preview_url") or "").strip()
                    if wid and title:
                        self._remember_workshop_meta(wid, title, app_id, preview_url)
                        resolved_ids.add(wid)
            except Exception:
                pass
            still_missing = [wid for wid in missing if wid not in resolved_ids]
            if still_missing:
                async def _fetch_one(wid: str) -> None:
                    try:
                        item = await self._fetch_workshop_detail_by_url(wid)
                        if item and item.title and not item.title.startswith("创意工坊 #"):
                            self._remember_workshop_meta(
                                wid,
                                item.title,
                                str(item.appid or ""),
                                str(item.image_url or ""),
                            )
                    except Exception:
                        pass

                await asyncio.gather(*(_fetch_one(wid) for wid in still_missing[:12]), return_exceptions=True)

        cache = self._load_workshop_meta_cache()
        if cover_dir is not None:
            cover_tasks = []
            for wid in clean_ids[:20]:
                meta = cache.get(wid)
                if not isinstance(meta, dict):
                    continue
                preview_url = str(meta.get("preview_url") or "").strip()
                if preview_url and (force or not (cover_dir / f"{wid}.jpg").is_file()):
                    cover_tasks.append(self._download_workshop_cover(wid, preview_url, force=force))
            if cover_tasks:
                await asyncio.gather(*cover_tasks, return_exceptions=True)

        result: dict[str, dict[str, Any]] = {}
        for wid in clean_ids:
            if wid in cache:
                entry = dict(cache[wid])
                entry["has_cover"] = bool(cover_dir is not None and (cover_dir / f"{wid}.jpg").is_file())
                result[wid] = entry
        return result

    async def _refresh_game_metadata(
        self,
        appids: list[str],
        refresh_covers: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        clean_ids = [str(v).strip() for v in appids if str(v).strip().isdigit()]
        if not clean_ids:
            return {"names": {}, "covers": {}}
        lang = self._steam_lang().lower()
        if force:
            cache = self._load_name_cache()
            changed = False
            for appid in clean_ids:
                for key in (f"{appid}:{lang}", f"{appid}:schinese", f"{appid}:english"):
                    if key in cache:
                        cache.pop(key, None)
                        changed = True
                self._clear_fail_cooldown(self._header_fail_until, appid)
                if refresh_covers:
                    cover_path = self._app_header_dir / f"{appid}.jpg"
                    try:
                        cover_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if changed:
                self._save_name_cache()

        await self._ensure_http_client()
        names = await self._resolve_app_names(clean_ids)
        covers: dict[str, bool] = {}
        if refresh_covers:
            async def _fetch_cover(appid: str) -> None:
                try:
                    img = await self._get_app_header_image(appid)
                    covers[appid] = img is not None or (self._app_header_dir / f"{appid}.jpg").is_file()
                except Exception:
                    covers[appid] = (self._app_header_dir / f"{appid}.jpg").is_file()

            await asyncio.gather(*(_fetch_cover(appid) for appid in clean_ids[:20]), return_exceptions=True)
        return {"names": names, "covers": covers}


