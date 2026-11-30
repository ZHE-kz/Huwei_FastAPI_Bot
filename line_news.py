import re
import time
from datetime import date, datetime, timezone
from urllib.parse import urlparse

from firestore_client import get_db


NEWS_COLLECTION = "LineNews"
NEWS_CACHE_SECONDS = 30
LANGUAGES = ("zh-TW", "en-US", "ja-JP")
_cache = None
_cache_until = 0.0


def _localized(value, field, limit, required=True):
    source = value if isinstance(value, dict) else {}
    result = {}
    for language in LANGUAGES:
        text = str(source.get(language, "")).strip()
        if "<" in text or ">" in text:
            raise ValueError(f"{field} 不允許 HTML")
        if len(text) > limit:
            raise ValueError(f"{field} 不可超過 {limit} 字")
        result[language] = text
    if required and not result["zh-TW"]:
        raise ValueError(f"{field}繁體中文不可空白")
    return result


def _https_url(value, field):
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"{field}必須是有效 HTTPS 網址")
    return url


def normalize_news_card(data):
    try:
        publish_date = date.fromisoformat(str(data.get("publish_date", "")))
        sort_order = int(data.get("sort_order", 0))
    except (TypeError, ValueError) as error:
        raise ValueError("發布日期或排序格式錯誤") from error
    if not -10000 <= sort_order <= 10000:
        raise ValueError("排序順序必須介於 -10000 到 10000")
    return {
        "title": _localized(data.get("title"), "標題", 100),
        "summary": _localized(data.get("summary"), "摘要", 500),
        "button_text": _localized(data.get("button_text"), "按鈕文字", 40),
        "image_url": _https_url(data.get("image_url"), "封面圖片 URL"),
        "publish_date": publish_date.isoformat(),
        "button_url": _https_url(data.get("button_url"), "按鈕連結"),
        "enabled": bool(data.get("enabled", True)),
        "sort_order": sort_order,
    }


def localize_news_card(card, language):
    language = language if language in LANGUAGES else "zh-TW"
    result = {key: card.get(key) for key in ("id", "image_url", "publish_date", "button_url", "enabled", "sort_order")}
    for field in ("title", "summary", "button_text"):
        values = card.get(field) if isinstance(card.get(field), dict) else {}
        result[field] = values.get(language) or values.get("zh-TW") or ""
    return result


def force_clear_news_cache():
    global _cache, _cache_until
    _cache = None
    _cache_until = 0.0


def list_news_cards(active_only=False, use_cache=True):
    global _cache, _cache_until
    now = time.monotonic()
    if not use_cache or _cache is None or now >= _cache_until:
        items = []
        for document in get_db().collection(NEWS_COLLECTION).stream():
            try:
                items.append({"id": document.id, **normalize_news_card(document.to_dict() or {})})
            except ValueError as error:
                print(f"[LINE_NEWS] 忽略無效資料 {document.id}: {error}")
        _cache = sorted(items, key=lambda item: (item["sort_order"], item["publish_date"], item["id"]))
        _cache_until = now + NEWS_CACHE_SECONDS
    items = list(_cache)
    return [item for item in items if item["enabled"]][:5] if active_only else items


def create_news_card(data):
    normalized = normalize_news_card(data)
    now = datetime.now(timezone.utc)
    document = get_db().collection(NEWS_COLLECTION).document()
    document.set({**normalized, "created_at": now, "updated_at": now})
    force_clear_news_cache()
    return {"id": document.id, **normalized}


def update_news_card(news_id, data):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", news_id):
        raise ValueError("最新資訊 ID 格式錯誤")
    document = get_db().collection(NEWS_COLLECTION).document(news_id)
    if not document.get().exists:
        raise LookupError("找不到最新資訊")
    normalized = normalize_news_card(data)
    document.set({**normalized, "updated_at": datetime.now(timezone.utc)}, merge=True)
    force_clear_news_cache()
    return {"id": news_id, **normalized}


def delete_news_card(news_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", news_id):
        raise ValueError("最新資訊 ID 格式錯誤")
    get_db().collection(NEWS_COLLECTION).document(news_id).delete()
    force_clear_news_cache()
