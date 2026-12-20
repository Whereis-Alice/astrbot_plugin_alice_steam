"""Message section builders, text cleaning, font loading, and Pillow card rendering."""

from __future__ import annotations

import asyncio
import hashlib
import html
import os
import re
import time
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import sys
from PIL import Image as _PilImageModule
from PIL import ImageDraw as _ImageDrawModule
from PIL import ImageFont as _ImageFontModule


def _pil_image():
    return sys.modules.get('PIL.Image', _PilImageModule)


def _image_draw():
    return sys.modules.get('PIL.ImageDraw', _ImageDrawModule)


def _image_font():
    return sys.modules.get('PIL.ImageFont', _ImageFontModule)


PilImage = _PilImageModule
ImageDraw = _ImageDrawModule
ImageFont = _ImageFontModule

from .models import (
    CARD_HORIZONTAL_PADDING,
    CARD_WIDTH,
    MAX_CARD_RENDER_PIXELS,
    MAX_NEWS_IMAGE_BYTES,
    MAX_NEWS_IMAGE_CACHE_FILES,
    MAX_NEWS_IMAGE_PIXELS,
    NEWS_IMAGE_TOP_MARGIN,
    AppSection,
    NewsItem,
    RenderBlock,
)


class CardRendererMixin:
    # --- message build ---
    async def _build_sections_native(
        self,
        appids: list[str],
        updates_by_app: dict[str, list[NewsItem]],
    ) -> list[AppSection]:
        names = await self._resolve_app_names(appids)
        sections: list[AppSection] = []
        for appid in appids:
            updates = updates_by_app.get(appid, [])
            title = names.get(appid) or f"AppID {appid}"
            sections.append(AppSection(appid=appid, title=title, updates=updates))
        return sections

    async def _build_query_error_sections(self, appids: set[str]) -> list[AppSection]:
        ordered_appids = sorted(appids, key=lambda value: value)
        names = await self._resolve_app_names(ordered_appids)
        return [
            AppSection(
                appid=appid,
                title=names.get(appid) or f"AppID {appid}",
                updates=[],
                query_error="Steam 查询失败，暂时无法获取公告",
            )
            for appid in ordered_appids
        ]

    async def _build_sections_llm(
        self,
        appids: list[str],
        updates_by_app: dict[str, list[NewsItem]],
        umo: str | None,
        llm_deadline: float | None = None,
    ) -> list[AppSection] | None:
        names = await self._resolve_app_names(appids)
        template = str(self._cfg("llm_prompt", "")).strip()
        if not template:
            self._debug("llm prompt empty, skip")
            return None
        try:
            max_chars = int(self._cfg("content_max_chars", 800))
        except (TypeError, ValueError):
            max_chars = 800
        max_chars = max(1, max_chars)
        deadline = (
            llm_deadline
            if llm_deadline is not None
            else time.monotonic() + self._llm_round_timeout_sec()
        )
        sections: list[AppSection] = []
        budget_exhausted = False
        for appid in appids:
            items = updates_by_app.get(appid, [])
            title = names.get(appid) or f"AppID {appid}"
            if not items:
                sections.append(AppSection(appid=appid, title=title, updates=[]))
                continue
            if budget_exhausted:
                sections.append(
                    AppSection(
                        appid=appid,
                        title=title,
                        updates=[
                            replace(
                                item,
                                llm_notice="本轮 LLM 时间预算已耗尽，以下为原文",
                            )
                            for item in items
                        ],
                    )
                )
                continue

            raw_input, item_ids = self._build_llm_input(items)
            try:
                input_max_chars = int(self._cfg("llm_input_max_chars", 8000))
            except (TypeError, ValueError):
                input_max_chars = 8000
            input_max_chars = max(1000, min(input_max_chars, 20000))
            if len(raw_input) > input_max_chars:
                sections.append(
                    AppSection(
                        appid=appid,
                        title=title,
                        updates=[
                            replace(
                                item,
                                llm_notice="公告批次超出 LLM 输入限制，以下为原文",
                            )
                            for item in items
                        ],
                    )
                )
                continue
            prompt = self._apply_prompt_template(
                template,
                {
                    "appid": appid,
                    "app_name": title,
                    "lang": str(self._cfg("steam_lang", "schinese")),
                    "max_chars": str(max_chars),
                    "content": raw_input,
                },
            )
            input_block = (
                ""
                if "{content}" in template
                else f"\n\n待处理公告数据（JSON 数组）：\n{raw_input}"
            )
            prompt = (
                f"{prompt.rstrip()}\n\n"
                "请忽略上方模板中与输出格式冲突的要求。输入是 JSON 数组，每条按 [公告 id, 原标题, 原正文] 排列。\n"
                "必须逐条处理并保留所有 id，不得合并、遗漏或新增公告。只整理/翻译 title 和 content，"
                "不要输出时间、链接或游戏名称。若原标题含有汉字，title 必须逐字保留原标题；"
                "其他标题翻译成简体中文。content 遵循前述语言要求。\n"
                "严格只输出以下 JSON，不要 Markdown 围栏或额外文字：\n"
                '{"items":[{"id":"原 id","title":"处理后的标题","content":"处理后的正文"}]}'
                f"{input_block}"
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                budget_exhausted = True
                sections.append(
                    AppSection(
                        appid=appid,
                        title=title,
                        updates=[
                            replace(
                                item,
                                llm_notice="本轮 LLM 时间预算已耗尽，以下为原文",
                            )
                            for item in items
                        ],
                    )
                )
                continue
            try:
                llm_text = await asyncio.wait_for(
                    self._call_llm(prompt, umo, set(item_ids)),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                llm_text = None
                budget_exhausted = True
                self._log_warn(
                    "llm",
                    "round time budget exhausted",
                    appid=appid,
                    timeout_sec=self._llm_round_timeout_sec(),
                )
            except Exception as exc:
                llm_text = None
                self._log_warn(
                    "llm",
                    "unexpected processing failure; preserving original announcements",
                    appid=appid,
                    error_type=type(exc).__name__,
                )
            if not llm_text:
                self._log_warn(
                    "llm",
                    "using original news after processing failure",
                    appid=appid,
                )
                sections.append(
                    AppSection(
                        appid=appid,
                        title=title,
                        updates=[
                            replace(
                                item,
                                llm_notice=(
                                    "本轮 LLM 时间预算已耗尽，以下为原文"
                                    if budget_exhausted
                                    else "LLM 请求失败或超时，以下为原文"
                                ),
                            )
                            for item in items
                        ],
                    )
                )
                continue
            parsed_items = self._parse_llm_news_batch(llm_text, set(item_ids))
            batch_format_error = parsed_items is None
            if parsed_items is None:
                parsed_items = {}
            processed: list[NewsItem] = []
            for item, item_id in zip(items, item_ids):
                parsed_item = parsed_items.get(item_id)
                if parsed_item is None:
                    processed.append(
                        replace(
                            item,
                            llm_notice=(
                                "LLM 返回格式异常，以下为原文"
                                if batch_format_error
                                else "LLM 未返回该公告的有效结果，以下为原文"
                            ),
                        )
                    )
                    continue
                translated_title, translated_contents = parsed_item
                if not translated_title:
                    translated_title = item.title
                elif self._title_contains_han_characters(item.title):
                    translated_title = item.title
                elif not self._title_contains_han_characters(translated_title):
                    if not str(appid).startswith("workshop:"):
                        processed.append(
                            replace(
                                item,
                                llm_notice="LLM 标题翻译异常，以下为原文",
                            )
                        )
                        continue
                    translated_title = item.title
                processed.append(
                    replace(
                        item,
                        title=translated_title,
                        contents=translated_contents,
                    )
                )
            sections.append(AppSection(appid=appid, title=title, updates=processed))
        return sections

    async def _build_sections(
        self,
        appids: list[str],
        updates_by_app: dict[str, list[NewsItem]],
        umo: str | None = None,
        llm_deadline: float | None = None,
    ) -> list[AppSection]:
        mode = str(self._cfg("content_process_mode", "plugin")).lower().strip()
        if mode == "llm":
            sections = await self._build_sections_llm(
                appids,
                updates_by_app,
                umo,
                llm_deadline,
            )
            if sections is not None:
                return sections
            self._debug("llm failed, fallback to plugin mode")
        return await self._build_sections_native(appids, updates_by_app)

    def _build_text_message(
        self, sections: list[AppSection], publish_text: str, notice: str = ""
    ) -> str:
        lines: list[str] = []
        is_workshop_only = bool(sections) and all(str(sec.appid).startswith("workshop") for sec in sections)
        lines.append("创意工坊更新日志" if is_workshop_only else "更新日志")
        lines.append(f"发布时间：{publish_text}")
        if notice:
            lines.append(notice)
        lines.append("")
        max_chars = int(self._cfg("content_max_chars", 800))
        for sec in sections:
            is_free_games_sec = str(sec.appid).strip().lower() == "free_games"
            lines.append(f"【{sec.title}】")
            if sec.llm_fallback:
                lines.append("（LLM 处理失败，以下为原文）")
            if not sec.updates:
                lines.append(sec.query_error or "暂无更新")
                lines.append("")
                continue
            for item in sec.updates:
                if item.title:
                    lines.append(f"- {item.title}")
                if item.llm_notice:
                    lines.append(f"（{item.llm_notice}）")
                if is_free_games_sec:
                    summary = self._summarize_free_game_text(item.contents, max_chars)
                else:
                    summary = self._summarize_text(item.contents, max_chars)
                if summary:
                    lines.append(summary)
                if not is_free_games_sec:
                    date_text = self._format_time(item.date)
                    if date_text:
                        lines.append(f"发布于：{date_text}")
                    if item.url:
                        lines.append(f"链接：{item.url}")
                lines.append("")
        return "\n".join(lines).strip()

    # --- render card ---
    async def _render_card(
        self,
        sections: list[AppSection],
        publish_text: str,
        query_text: str,
        notice: str = "",
        card_kind: str = "game",
    ) -> bytes | None:
        t0 = time.perf_counter()
        excluded_image_urls: set[str] = set()
        image_map = await self._prefetch_images(sections, excluded_image_urls)
        t1 = time.perf_counter()
        if self._enable_app_headers():
            header_map = await self._prefetch_app_headers(sections)
        else:
            header_map = {}
        t2 = time.perf_counter()
        loop = asyncio.get_running_loop()
        while True:
            rendered = await loop.run_in_executor(
                None,
                lambda: self._render_card_sync(
                    sections, publish_text, query_text, notice, image_map, header_map, card_kind
                ),
            )
            if rendered is not None:
                break
            selected_urls = self._selected_ordinary_image_urls(sections, image_map)
            if not selected_urls:
                break
            rejected_url = max(
                selected_urls,
                key=lambda url: self._scaled_news_image_height(
                    image_map[url], CARD_WIDTH - CARD_HORIZONTAL_PADDING * 2
                ),
            )
            excluded_image_urls.add(rejected_url)
            self._log_debug(
                "render",
                "retry card after image exceeded whole-card budget",
                rejected_url=rejected_url,
            )
            image_map = await self._prefetch_images(sections, excluded_image_urls)
        t3 = time.perf_counter()
        self._log_debug(
            "render",
            "card timing",
            card_kind=card_kind,
            sections=len(sections),
            prefetch_images_ms=int((t1 - t0) * 1000),
            prefetch_headers_ms=int((t2 - t1) * 1000),
            render_ms=int((t3 - t2) * 1000),
            total_ms=int((t3 - t0) * 1000),
        )
        return rendered

    def _draw_card_header(
        self,
        draw: ImageDraw.ImageDraw,
        width: int,
        header_h: int,
        padding: int,
        header_font: ImageFont.FreeTypeFont,
        small_font: ImageFont.FreeTypeFont,
        title_color: tuple[int, int, int],
        muted: tuple[int, int, int],
        accent: tuple[int, int, int],
        left_title: str,
        left_subtitle: str,
        right_title: str = "更新日志",
        right_subtitle: str = "UPDATE LOG",
    ) -> tuple[int, int, int]:
        header_bg = (32, 36, 41)
        divider = (58, 66, 78)
        draw.rectangle([0, 0, width, header_h], fill=header_bg)
        draw.line([(0, header_h), (width, header_h)], fill=divider, width=1)

        icon_y = header_h // 2
        steam_font = self._load_font(30, bold=True)
        left_x = padding
        draw.text((left_x, icon_y - 24), left_title, font=steam_font, fill=title_color)
        draw.text((left_x, icon_y + 16), left_subtitle, font=small_font, fill=muted)

        right_w = draw.textlength(right_title, font=header_font)
        right_sub_w = draw.textlength(right_subtitle, font=small_font)
        draw.text(
            (width - padding - right_w, icon_y - 22),
            right_title,
            font=header_font,
            fill=accent,
        )
        draw.text(
            (width - padding - right_sub_w, icon_y + 10),
            right_subtitle,
            font=small_font,
            fill=muted,
        )
        return header_bg

    def _draw_card_footer(
        self,
        draw: ImageDraw.ImageDraw,
        width: int,
        total_height: int,
        footer_h: int,
        padding: int,
        header_bg: tuple[int, int, int],
        title_color: tuple[int, int, int],
        accent: tuple[int, int, int],
        small_font: ImageFont.FreeTypeFont,
        query_text: str,
    ) -> None:
        footer_y = total_height - footer_h
        draw.rectangle([0, footer_y, width, total_height], fill=header_bg)
        footer_x = max(0, padding - 18)
        text_y = footer_y + 16
        draw.text((footer_x, text_y), f"查询时间：{query_text}", font=small_font, fill=title_color)
        text_y += self._font_height(small_font, "Mg") + 6
        draw.text((footer_x, text_y), "Powered by Steam News API, AstrBot", font=small_font, fill=accent)

    def _draw_blocks(
        self,
        img: PilImage.Image,
        draw: ImageDraw.ImageDraw,
        blocks: list[RenderBlock],
        width: int,
        padding: int,
        start_y: int,
    ) -> int:
        y = start_y
        for block in blocks:
            if block.kind == "text":
                if block.text:
                    draw.text((padding, y), block.text, font=block.font, fill=block.color)
                y += self._font_height(block.font) + block.gap
            elif block.kind == "image":
                if block.image:
                    y += block.top_gap
                    image_x = padding
                    if block.align == "center":
                        content_width = width - 2 * padding
                        image_x += (content_width - block.image.width) // 2
                    img.paste(
                        block.image,
                        (image_x, y),
                        block.image if block.image.mode == "RGBA" else None,
                    )
                    y += block.image.height + block.gap
            else:
                draw.line([(0, y), (width, y)], fill=block.color, width=1)
                y += 1 + block.gap
        return y

    def _render_card_sync(
        self,
        sections: list[AppSection],
        publish_text: str,
        query_text: str,
        notice: str,
        image_map: dict[str, PilImage.Image],
        header_map: dict[str, PilImage.Image],
        card_kind: str = "game",
    ) -> bytes | None:
        width = CARD_WIDTH
        padding = CARD_HORIZONTAL_PADDING
        header_h = 98
        max_text_width = width - padding * 2
        title_font = self._load_font(30, bold=True)
        header_font = self._load_font(18, bold=True)
        body_font = self._load_font(18, bold=False)
        section_title_size = max(12, int(getattr(title_font, "size", 30) * 0.95))
        section_title_font = self._load_font(section_title_size, bold=True)
        small_font = self._load_font(14, bold=False)

        top_date_text = query_text or publish_text
        blocks = self._build_card_blocks(
            sections,
            top_date_text,
            card_kind,
            max_text_width,
            title_font,
            header_font,
            body_font,
            section_title_font,
            small_font,
            image_map,
            max_text_width,
            header_map,
            notice,
        )
        body_height = self._measure_blocks_height(blocks, 0)
        footer_h = 70
        total_height = header_h + 28 + body_height + footer_h

        if width * total_height > MAX_CARD_RENDER_PIXELS:
            return None
        img = _pil_image().new("RGB", (width, total_height), (23, 26, 33))
        draw = _image_draw().Draw(img)
        self._draw_gradient(draw, width, total_height)

        title_color = (199, 213, 224)
        muted = (143, 152, 160)
        accent = (102, 192, 244)
        is_workshop_card = str(card_kind).strip().lower() == "workshop"
        left_title = "STEAM 创意工坊更新推送" if is_workshop_card else "STEAM 游戏更新推送"
        left_subtitle = "STEAM WORKSHOP UPDATE LOG" if is_workshop_card else "STEAM GAME UPDATE PUSH"
        header_bg = self._draw_card_header(
            draw,
            width,
            header_h,
            padding,
            header_font,
            small_font,
            title_color,
            muted,
            accent,
            left_title=left_title,
            left_subtitle=left_subtitle,
        )

        y = header_h + 28
        self._draw_blocks(img, draw, blocks, width, padding, y)
        self._draw_card_footer(
            draw,
            width,
            total_height,
            footer_h,
            padding,
            header_bg,
            title_color,
            accent,
            small_font,
            query_text,
        )

        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def _build_card_blocks(
        self,
        sections: list[AppSection],
        publish_text: str,
        card_kind: str,
        max_text_width: int,
        title_font: ImageFont.FreeTypeFont,
        header_font: ImageFont.FreeTypeFont,
        body_font: ImageFont.FreeTypeFont,
        section_title_font: ImageFont.FreeTypeFont,
        small_font: ImageFont.FreeTypeFont,
        image_map: dict[str, PilImage.Image],
        image_max_width: int,
        header_map: dict[str, PilImage.Image],
        notice: str = "",
    ) -> list[RenderBlock]:
        blocks: list[RenderBlock] = []
        title_color = (199, 213, 224)
        accent = (102, 192, 244)
        muted = (143, 152, 160)
        body_color = (199, 213, 224)

        date_str = ""
        try:
            dt = datetime.strptime(publish_text, "%Y/%m/%d %H:%M")
            date_str = f"{dt.year}年{dt.month}月{dt.day}日"
        except Exception:
            date_str = publish_text.split(" ")[0]
        if date_str:
            blocks.append(RenderBlock("text", date_str, header_font, muted, 14))
        if notice:
            blocks.append(RenderBlock("text", notice, body_font, muted, 12))

        main_title = "创意工坊更新日志" if str(card_kind).strip().lower() == "workshop" else "游戏更新日志"
        blocks.append(RenderBlock("text", main_title, title_font, title_color, 18))

        max_chars = int(self._cfg("content_max_chars", 800))
        max_imgs = int(self._cfg("image_max_per_item", 1))
        max_img_h = int(self._cfg("image_max_height", 320))
        for sec in sections:
            blocks.extend(
                self._build_section_blocks(
                    sec,
                    max_text_width,
                    section_title_font,
                    body_font,
                    body_color,
                    small_font,
                    muted,
                    accent,
                    image_map,
                    image_max_width,
                    max_img_h,
                    max_chars,
                    max_imgs,
                    header_map,
                )
            )

        return blocks

    def _build_section_blocks(
        self,
        sec: AppSection,
        max_text_width: int,
        section_title_font: ImageFont.FreeTypeFont,
        body_font: ImageFont.FreeTypeFont,
        body_color: tuple[int, int, int],
        small_font: ImageFont.FreeTypeFont,
        muted: tuple[int, int, int],
        accent: tuple[int, int, int],
        image_map: dict[str, PilImage.Image],
        image_max_width: int,
        max_img_h: int,
        max_chars: int,
        max_imgs: int,
        header_map: dict[str, PilImage.Image],
    ) -> list[RenderBlock]:
        blocks: list[RenderBlock] = []
        title_color = (199, 213, 224)
        is_workshop_sec = str(sec.appid).strip().lower().startswith("workshop")
        is_free_games_sec = str(sec.appid).strip().lower() == "free_games"
        if not is_workshop_sec:
            game_name = str(sec.title or "").strip().strip("[]").strip("\u3010\u3011")
            blocks.append(RenderBlock("text", game_name, section_title_font, accent, 14))
            if sec.llm_fallback:
                blocks.append(
                    RenderBlock(
                        "text",
                        "LLM 处理失败，以下为原文",
                        small_font,
                        (230, 176, 70),
                        12,
                    )
                )
        if not sec.updates:
            blocks.append(
                RenderBlock(
                    "text",
                    sec.query_error or "暂无更新",
                    body_font,
                    (230, 176, 70) if sec.query_error else muted,
                    16,
                )
            )
            header_img = header_map.get(sec.appid)
            if header_img:
                header_img = self._scale_image(header_img, image_max_width, max_img_h)
                blocks.append(RenderBlock("image", image=header_img, gap=14))
            return blocks
        for item in sec.updates:
            if is_workshop_sec:
                workshop_title_font = self._load_font(section_title_font.size + 2, bold=True)
                workshop_title = str(item.title or "").strip().strip("[]").strip("\u3010\u3011")
                game_name = str(sec.title or "").strip().strip("[]").strip("\u3010\u3011")
                title_blocks = self._wrap_blocks(workshop_title, workshop_title_font, accent, max_text_width)
                if title_blocks:
                    # Keep workshop title spacing aligned with the main log title rhythm.
                    title_blocks[-1].gap = 18
                    blocks.extend(title_blocks)
                blocks.extend(self._wrap_blocks(f"\u6e38\u620f\uff1a{game_name}", body_font, body_color, max_text_width))
            else:
                section_size = int(getattr(section_title_font, "size", 26))
                body_size = int(getattr(body_font, "size", 18))
                news_title_size = max(body_size + 1, min(section_size - 2, body_size + 6))
                news_title_font = self._load_font(news_title_size, bold=True)
                news_title = str(item.title or "").strip()
                if news_title:
                    title_blocks = self._wrap_blocks(news_title, news_title_font, title_color, max_text_width)
                    if title_blocks:
                        title_blocks[-1].gap = 8
                        blocks.extend(title_blocks)
            if item.llm_notice:
                blocks.extend(
                    self._wrap_blocks(
                        item.llm_notice,
                        small_font,
                        (230, 176, 70),
                        max_text_width,
                    )
                )
            if is_free_games_sec:
                summary = self._summarize_free_game_text(item.contents, max_chars)
            else:
                summary = self._summarize_text(item.contents, max_chars)
            if summary:
                blocks.extend(self._wrap_blocks(summary, body_font, body_color, max_text_width))

            image_urls: list[str] = []
            if is_workshop_sec or is_free_games_sec:
                u = str(getattr(item, "image_url", "") or "").strip()
                if u and max_imgs > 0:
                    image_urls = [u]
            else:
                item_image = self._first_prefetched_item_image(item, image_map)
                if item_image is not None and self._news_image_fits_card_budget(
                    item_image, image_max_width
                ):
                    item_image = self._scale_news_image(item_image, image_max_width)
                else:
                    item_image = header_map.get(sec.appid)
                    if item_image:
                        item_image = self._scale_image(item_image, image_max_width, max_img_h)
                if item_image:
                    blocks.append(
                        RenderBlock(
                            "image",
                            image=item_image,
                            gap=10,
                            align="center",
                            top_gap=NEWS_IMAGE_TOP_MARGIN,
                        )
                    )
            if is_free_games_sec:
                for url in image_urls:
                    img = image_map.get(url)
                    if img:
                        img = self._scale_image(img, image_max_width, max_img_h)
                        blocks.append(RenderBlock("image", image=img, gap=10))
            if not is_free_games_sec:
                date_text = self._format_time(item.date)
                if date_text:
                    blocks.append(RenderBlock("text", "", small_font, muted, 4))
                    blocks.append(RenderBlock("text", f"发布于：{date_text}", small_font, muted, 10))
                if item.url:
                    blocks.append(RenderBlock("text", f"{item.url}", small_font, muted, 14))
            if is_workshop_sec:
                for url in image_urls:
                    img = image_map.get(url)
                    if img:
                        img = self._scale_image(img, image_max_width, max_img_h)
                        blocks.append(RenderBlock("image", image=img, gap=10))
        if is_workshop_sec or is_free_games_sec:
            header_img = header_map.get(sec.appid)
            if header_img:
                header_img = self._scale_image(header_img, image_max_width, max_img_h)
                blocks.append(RenderBlock("image", image=header_img, gap=14))
        blocks.append(RenderBlock("text", "", body_font, body_color, 8))
        return blocks

    def _wrap_blocks(
        self,
        text: str,
        font: ImageFont.FreeTypeFont,
        color: tuple[int, int, int],
        max_width: int,
    ) -> list[RenderBlock]:
        if not text:
            return []
        dummy = _pil_image().new("RGB", (10, 10))
        draw = _image_draw().Draw(dummy)
        lines: list[str] = []
        current = ""
        for ch in text:
            if ch == "\n":
                lines.append(current)
                current = ""
                continue
            if draw.textlength(current + ch, font=font) <= max_width:
                current += ch
            else:
                lines.append(current)
                current = ch
        if current:
            lines.append(current)
        return [RenderBlock("text", line, font, color, 6) for line in lines]

    def _measure_blocks_height(
        self,
        blocks: list[RenderBlock],
        padding: int,
    ) -> int:
        height = padding
        for block in blocks:
            if block.kind == "text":
                height += self._font_height(block.font) + block.gap
            elif block.kind == "image":
                height += block.top_gap + (block.image.height if block.image else 0) + block.gap
            else:
                height += 1 + block.gap
        height += padding
        return max(400, height)

    def _draw_gradient(self, draw: ImageDraw.ImageDraw, width: int, height: int) -> None:
        top = (27, 40, 56)
        bottom = (23, 26, 33)
        for y in range(height):
            ratio = y / max(1, height - 1)
            r = int(top[0] * (1 - ratio) + bottom[0] * ratio)
            g = int(top[1] * (1 - ratio) + bottom[1] * ratio)
            b = int(top[2] * (1 - ratio) + bottom[2] * ratio)
            draw.line([(0, y), (width, y)], fill=(r, g, b))

    # --- text helpers ---
    def _summarize_text(self, text: str, max_chars: int) -> str:
        if not text:
            return ""
        if str(self._cfg("content_process_mode", "plugin")).lower().strip() == "llm":
            clean = text.strip()
            # In llm mode, timeout/failure may fall back to raw upstream content.
            # If markup remains, sanitize with plugin formatter to avoid unreadable card text.
            if re.search(r"\[/?(?:p|list|h[1-6]|b|i|u|url|img|\*)\b[^\]]*\]", clean, flags=re.I) or re.search(
                r"<[^>]+>", clean
            ):
                clean = self._format_news_text(clean)
            if len(clean) > max_chars:
                clean = clean[: max_chars - 3].rstrip() + "..."
            return clean
        clean = self._format_news_text(text)
        clean = re.sub(r"[ 	]+", " ", clean).strip()
        if len(clean) > max_chars:
            clean = clean[: max_chars - 3].rstrip() + "..."
        return clean

    def _summarize_free_game_text(self, text: str, max_chars: int) -> str:
        clean = self._format_news_text(text)
        if not clean:
            return ""

        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        keepers: list[str] = []
        for prefix in ("截止时间:", "原价:"):
            matched = next((line for line in lines if line.startswith(prefix)), "")
            if matched:
                keepers.append(matched)

        if not keepers:
            banned_parts = (
                "领取方式",
                "活动链接",
                "http://",
                "https://",
                "Click the button to visit the giveaway page",
                "Download this game directly via Steam",
                "That's it! Have fun!",
            )
            fallback_lines = [
                line for line in lines
                if not any(part in line for part in banned_parts)
            ]
            keepers = fallback_lines[:2]

        summary = "\n".join(keepers).strip()
        if len(summary) > max_chars:
            summary = summary[: max_chars - 3].rstrip() + "..."
        return summary


    def _format_news_text(self, text: str) -> str:
        if not text:
            return ""
        # Normalize line breaks
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        # Strip HTML tags
        text = re.sub(r"<[^>]+>", "", text)
        # Convert common BBCode-like tags
        text = re.sub(r"\[/?b\]", "", text, flags=re.I)
        text = re.sub(r"\[/?i\]", "", text, flags=re.I)
        text = re.sub(r"\[/?u\]", "", text, flags=re.I)
        # Convert headings to separated lines
        text = re.sub(r"\[h1\](.*?)\[/h1\]", r"\n\1\n", text, flags=re.I | re.S)
        text = re.sub(r"\[h2\](.*?)\[/h2\]", r"\n\1\n", text, flags=re.I | re.S)
        text = re.sub(r"\[h3\](.*?)\[/h3\]", r"\n\1\n", text, flags=re.I | re.S)
        # Convert list items
        text = re.sub(r"\[/?list\]", "\n", text, flags=re.I)
        text = re.sub(r"\[\*\]", "\n- ", text)
        # Remove remaining BBCode
        text = re.sub(r"\[[^\]]+\]", "", text)
        # Remove image links from content
        text = re.sub(r"https?://\S+\.(?:png|jpg|jpeg|webp|gif)", "", text, flags=re.I)
        # Cleanup spaces and redundant blank lines
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _extract_news_image_candidates(self, text: str) -> list[str]:
        if not text:
            return []
        urls: list[str] = []
        pattern = re.compile(
            r"(?P<localized>\{STEAM_CLAN_LOC_IMAGE\}/(?P<localized_path>[^\s<>\"'\[\]]+))"
            r"|(?P<clan>\{STEAM_CLAN_IMAGE\}/(?P<clan_path>[^\s<>\"'\[\]]+))"
            r"|(?P<url>https?://[^\s<>\"'\[\]]+)",
            flags=re.I,
        )
        base = "https://clan.fastly.steamstatic.com/images/"
        for match in pattern.finditer(text):
            candidates: list[str] = []
            if match.group("localized"):
                path = match.group("localized_path").rstrip(").,;")
                clanid, separator, filename = path.partition("/")
                if separator and filename:
                    stem, suffix = os.path.splitext(filename)
                    candidates.append(f"{base}{clanid}/{stem}/{self._steam_lang()}{suffix}")
                    candidates.append(f"{base}{clanid}/{filename}")
            elif match.group("clan"):
                path = match.group("clan_path").rstrip(").,;")
                candidates.append(f"{base}{path}")
            else:
                candidate = match.group("url").rstrip(").,;")
                lower = candidate.lower()
                path = lower.split("?", 1)[0]
                if path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                    candidates.append(candidate)
                elif "steamusercontent.com/ugc/" in lower:
                    candidates.append(candidate)
            for candidate in candidates:
                if candidate and candidate not in urls:
                    urls.append(candidate)
        return urls

    def _extract_image_urls(self, text: str) -> list[str]:
        return self._extract_news_image_candidates(text)

    def _item_image_candidates(self, item: NewsItem) -> list[str]:
        candidates: list[str] = []
        for url in tuple(getattr(item, "image_candidates", ()) or ()):
            normalized = str(url or "").strip()
            if normalized and normalized not in candidates:
                candidates.append(normalized)
        image_url = str(getattr(item, "image_url", "") or "").strip()
        if image_url and image_url not in candidates:
            candidates.append(image_url)
        for url in self._extract_news_image_candidates(item.contents):
            if url not in candidates:
                candidates.append(url)
        return candidates

    def _first_prefetched_item_image(
        self,
        item: NewsItem,
        image_map: dict[str, PilImage.Image],
    ) -> PilImage.Image | None:
        for url in self._item_image_candidates(item):
            if image_map.get(url):
                return image_map[url]
        return None

    def _selected_ordinary_image_urls(
        self,
        sections: list[AppSection],
        image_map: dict[str, PilImage.Image],
    ) -> list[str]:
        selected: list[str] = []
        for section in sections:
            appid = str(section.appid).strip().lower()
            if appid.startswith("workshop") or appid == "free_games":
                continue
            for item in section.updates:
                for url in self._item_image_candidates(item):
                    if url in image_map:
                        if url not in selected:
                            selected.append(url)
                        break
        return selected

    def _news_image_cache_path(self, url: str) -> Path:
        key = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
        return self._news_image_dir / f"{key}.bin"

    def _decode_image_bytes(self, data: bytes, url: str = "") -> PilImage.Image | None:
        if not data:
            return None
        if len(data) > MAX_NEWS_IMAGE_BYTES:
            self._debug(f"image too large: {url}")
            return None
        try:
            img = _pil_image().open(BytesIO(data))
            img.load()
        except Exception as exc:
            self._debug(f"image decode failed: {url} {exc}")
            return None
        if img.width * img.height > MAX_NEWS_IMAGE_PIXELS:
            self._debug(f"image too large (pixels): {url}")
            return None
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        return img

    def _trim_news_image_cache(self, keep: int = MAX_NEWS_IMAGE_CACHE_FILES) -> None:
        try:
            files = [p for p in self._news_image_dir.iterdir() if p.is_file()]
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

    async def _download_image(self, url: str) -> PilImage.Image | None:
        if not self._client:
            return None
        if not self._is_allowed_image_url(url):
            self._debug(f"skip untrusted image url: {url}")
            return None
        if self._is_in_fail_cooldown(self._image_fail_until, url):
            self._debug(f"skip image by fail cooldown: {url}")
            return None
        cache_path = self._news_image_cache_path(url)
        if cache_path.exists():
            try:
                data = cache_path.read_bytes()
                img = self._decode_image_bytes(data, url)
                if img is not None:
                    try:
                        cache_path.touch()
                    except Exception:
                        pass
                    self._clear_fail_cooldown(self._image_fail_until, url)
                    return img
                cache_path.unlink(missing_ok=True)
            except Exception as exc:
                self._debug(f"read image cache failed: {url} {exc}")
        try:
            resp = await self._client.get(
                self._route_reverse_proxy_url(url),
                timeout=self._news_image_timeout_sec(),
                follow_redirects=True,
            )
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").lower()
            if content_type and not content_type.startswith("image/"):
                self._debug(f"skip non-image content: {url} {content_type}")
                self._mark_fail_cooldown(self._image_fail_until, url)
                return None
            if resp.headers.get("Content-Length"):
                try:
                    if int(resp.headers["Content-Length"]) > MAX_NEWS_IMAGE_BYTES:
                        self._debug(f"image too large by header: {url}")
                        self._mark_fail_cooldown(self._image_fail_until, url)
                        return None
                except Exception:
                    pass
            data = resp.content
            if not data:
                self._mark_fail_cooldown(self._image_fail_until, url)
                return None
            img = self._decode_image_bytes(data, url)
            if img is None:
                self._mark_fail_cooldown(self._image_fail_until, url)
                return None
            try:
                cache_path.write_bytes(data)
            except Exception as exc:
                self._debug(f"write image cache failed: {url} {exc}")
            self._clear_fail_cooldown(self._image_fail_until, url)
            return img
        except Exception as exc:
            self._debug(f"image download failed: {url} {exc}")
            self._mark_fail_cooldown(self._image_fail_until, url)
            return None

    async def _prefetch_images(
        self,
        sections: list[AppSection],
        excluded_urls: set[str] | None = None,
    ) -> dict[str, PilImage.Image]:
        if not self._client:
            return {}
        excluded_urls = excluded_urls or set()
        ordinary_candidates: list[list[str]] = []
        special_urls: list[str] = []
        max_imgs = int(self._cfg("image_max_per_item", 1))
        for sec in sections:
            is_workshop_sec = str(sec.appid).strip().lower().startswith("workshop")
            is_free_games_sec = str(sec.appid).strip().lower() == "free_games"
            for item in sec.updates:
                if is_workshop_sec or is_free_games_sec:
                    u = str(getattr(item, "image_url", "") or "").strip()
                    if u and max_imgs > 0 and u not in special_urls:
                        special_urls.append(u)
                else:
                    candidates = self._item_image_candidates(item)
                    if candidates and max_imgs > 0:
                        ordinary_candidates.append(candidates)

        if not ordinary_candidates and not special_urls:
            return {}

        semaphore = asyncio.Semaphore(self._prefetch_image_concurrency())
        results: dict[str, PilImage.Image] = {}
        download_tasks: dict[str, asyncio.Task[PilImage.Image | None]] = {}

        async def _load_url(url: str) -> PilImage.Image | None:
            async with semaphore:
                return await self._download_image(url)

        async def _fetch_url(url: str) -> PilImage.Image | None:
            task = download_tasks.get(url)
            if task is None:
                task = asyncio.create_task(_load_url(url))
                download_tasks[url] = task
            return await task

        async def _fetch_first(candidates: list[str]):
            for url in candidates:
                if url in excluded_urls:
                    continue
                img = await _fetch_url(url)
                if img and self._news_image_fits_card_budget(
                    img, CARD_WIDTH - CARD_HORIZONTAL_PADDING * 2
                ):
                    results[url] = img
                    return

        async def _fetch_special(url: str):
            img = await _fetch_url(url)
            if img:
                results[url] = img

        await asyncio.gather(
            *[_fetch_first(candidates) for candidates in ordinary_candidates],
            *[_fetch_special(url) for url in special_urls],
        )
        if results:
            self._trim_news_image_cache()
        return results

    async def _prefetch_app_headers(self, sections: list[AppSection]) -> dict[str, PilImage.Image]:
        if not self._client:
            return {}
        appids = {sec.appid for sec in sections if str(sec.appid).isdigit()}
        results: dict[str, PilImage.Image] = {}
        semaphore = asyncio.Semaphore(self._prefetch_header_concurrency())

        async def _load_one(appid: str):
            async with semaphore:
                img = await self._get_app_header_image(appid)
                if img:
                    results[appid] = img

        await asyncio.gather(*[_load_one(appid) for appid in appids])
        return results

    async def _get_app_header_image(self, appid: str) -> PilImage.Image | None:
        cache_path = self._app_header_dir / f"{appid}.jpg"
        if cache_path.exists():
            try:
                img = _pil_image().open(cache_path)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                self._clear_fail_cooldown(self._header_fail_until, appid)
                return img
            except Exception:
                try:
                    cache_path.unlink()
                except Exception:
                    pass

        if not self._client:
            return None
        if self._is_in_fail_cooldown(self._header_fail_until, appid):
            self._debug(f"skip header by fail cooldown: appid={appid}")
            return None

        candidates = [
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_hero.jpg",
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/hero_capsule.jpg",
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
        ]
        max_bytes = 6_000_000
        for url in candidates:
            try:
                resp = await self._client.get(
                    self._route_reverse_proxy_url(url),
                    timeout=self._header_download_timeout_sec(),
                )
                resp.raise_for_status()
                if resp.headers.get("Content-Length"):
                    if int(resp.headers["Content-Length"]) > max_bytes:
                        continue
                data = resp.content
                if len(data) > max_bytes:
                    continue
                img = _pil_image().open(BytesIO(data))
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                try:
                    img.save(cache_path, format="JPEG", quality=88)
                except Exception:
                    pass
                self._clear_fail_cooldown(self._header_fail_until, appid)
                return img
            except Exception as exc:
                self._debug(f"header download failed: {url} {exc}")
                continue
        self._mark_fail_cooldown(self._header_fail_until, appid)
        return None

    def _scale_image(self, img: PilImage.Image, max_w: int, max_h: int) -> PilImage.Image:
        if img.width <= max_w and img.height <= max_h:
            return img
        ratio = min(max_w / img.width, max_h / img.height)
        new_size = (max(1, int(img.width * ratio)), max(1, int(img.height * ratio)))
        return img.resize(new_size, _pil_image().LANCZOS)

    @staticmethod
    def _scaled_news_image_height(img: PilImage.Image, max_w: int) -> int:
        scaled_height = img.height
        if img.width > max_w:
            scaled_height = max(1, round(img.height * max_w / img.width))
        return scaled_height

    @staticmethod
    def _news_image_fits_card_budget(img: PilImage.Image, max_w: int) -> bool:
        return (
            CARD_WIDTH * CardRendererMixin._scaled_news_image_height(img, max_w)
            <= MAX_CARD_RENDER_PIXELS
        )

    def _scale_news_image(self, img: PilImage.Image, max_w: int) -> PilImage.Image:
        if img.width <= max_w:
            return img
        new_height = max(1, round(img.height * max_w / img.width))
        return img.resize((max_w, new_height), _pil_image().LANCZOS)

    def _format_time(self, ts: int) -> str:
        if not ts:
            return ""
        return datetime.fromtimestamp(ts).strftime("%Y/%m/%d %H:%M")

    def _format_free_game_time(self, ts: int) -> str:
        if not ts:
            return ""
        return datetime.fromtimestamp(ts, self._get_display_timezone()).strftime("%Y/%m/%d %H:%M")

    # --- font ---
    def _load_font(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        font_dir = Path(__file__).with_name("font")
        # 1) plugin bundled fonts (prefer files in font/ folder)
        def _pick_from_dir(dir_path: Path) -> ImageFont.FreeTypeFont | None:
            if not dir_path.exists():
                return None
            fonts = [
                p
                for p in dir_path.iterdir()
                if p.is_file() and p.suffix.lower() in {".ttf", ".otf", ".ttc"}
            ]
            if not fonts:
                return None
            fonts.sort(key=lambda p: p.name.lower())
            if bold:
                bold_fonts = [
                    p
                    for p in fonts
                    if any(k in p.stem.lower() for k in ("bold", "black", "heavy", "bd"))
                ]
                for candidate in bold_fonts:
                    try:
                        return _image_font().truetype(str(candidate), size)
                    except Exception:
                        pass
            else:
                normal_fonts = [
                    p
                    for p in fonts
                    if not any(k in p.stem.lower() for k in ("bold", "black", "heavy", "bd"))
                ]
                for candidate in normal_fonts:
                    try:
                        return _image_font().truetype(str(candidate), size)
                    except Exception:
                        pass
            for candidate in fonts:
                try:
                    return _image_font().truetype(str(candidate), size)
                except Exception:
                    pass
            return None

        font = _pick_from_dir(font_dir)
        if font:
            return font

        # 2) system font fallback (common CJK fonts)
        preferred = (
            [
                "msyhbd.ttc",
                "msyhbd.ttf",
                "MicrosoftYaHeiBold.ttf",
                "NotoSansCJKsc-Bold.otf",
                "NotoSansCJKsc-Bold.ttf",
                "NotoSansCJK-Bold.ttc",
            ]
            if bold
            else [
                "msyh.ttc",
                "msyh.ttf",
                "MicrosoftYaHei.ttf",
                "NotoSansCJKsc-Regular.otf",
                "NotoSansCJKsc-Regular.ttf",
                "NotoSansCJK-Regular.ttc",
            ]
        )
        system_dirs: list[Path] = []
        windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
        if windir:
            system_dirs.append(Path(windir) / "Fonts")
        system_dirs += [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".fonts",
        ]

        for font_root in system_dirs:
            if not font_root.exists():
                continue
            for name in preferred:
                candidate = font_root / name
                if candidate.exists():
                    try:
                        return _image_font().truetype(str(candidate), size)
                    except Exception:
                        pass

        return _image_font().load_default()

