"""Shared data models and constants for Alice Steam Monitor."""

from __future__ import annotations

from dataclasses import dataclass, field
from PIL import Image as PilImage
from PIL import ImageFont

PLUGIN_ID = "astrbot_plugin_alice_steam"
STEAM_NEWS_API = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
STEAM_NEWS_FEED_API = "https://store.steampowered.com/feeds/news/app/{appid}/"
FREE_GAMES_API = "https://www.gamerpower.com/api/giveaways?platform=steam&type=game"
EPIC_FREE_GAMES_API = "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions?locale=zh-CN&country=CN&allowCountries=CN"
STEAM_WORKSHOP_DETAILS_API = "/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
STEAM_IMAGE_DOMAINS = {
    "steamcommunity.com",
    "steampowered.com",
    "steamstatic.com",
    "steamusercontent.com",
    "akamaihd.net",
    "steamgriddb.com",
    "epicgames.com",
    "unrealengine.com",
}
MAX_NEWS_IMAGE_BYTES = 4_000_000
MAX_NEWS_IMAGE_PIXELS = 3_500_000
MAX_NEWS_IMAGE_CACHE_FILES = 400
MAX_CARD_RENDER_PIXELS = 20_000_000
NEWS_IMAGE_TOP_MARGIN = 16
CARD_WIDTH = 900
CARD_HORIZONTAL_PADDING = 52


@dataclass
class NewsItem:
    gid: str
    title: str
    url: str
    contents: str
    date: int
    appid: str = ""
    image_url: str = ""
    image_candidates: tuple[str, ...] = ()
    llm_notice: str = ""


@dataclass
class AppSection:
    appid: str
    title: str
    updates: list[NewsItem]
    llm_fallback: bool = False
    query_error: str = ""


@dataclass
class RenderBlock:
    kind: str  # "text" | "image" | "divider"
    text: str = ""
    font: ImageFont.FreeTypeFont | None = None
    color: tuple[int, int, int] = (255, 255, 255)
    gap: int = 0
    image: PilImage.Image | None = None
    align: str = "left"
    top_gap: int = 0


@dataclass(frozen=True)
class NotifyTarget:
    umo: str
    platform_id: str
    legacy_group_id: str = ""


@dataclass
class PushResult:
    succeeded: list[NotifyTarget]
    failed: list[NotifyTarget]
    uncertain: list[NotifyTarget] = field(default_factory=list)

