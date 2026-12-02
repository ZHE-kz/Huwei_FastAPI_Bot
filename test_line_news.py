import unittest
from unittest.mock import patch

from fastapi import HTTPException

import line_news
from admin_tools import ADMIN_HTML, detect_news_image, require_access, router
from bot_i18n import text as i18n_text
from flex_builder import create_news_carousel
from line_news import (
    create_news_card,
    delete_news_card,
    force_clear_news_cache,
    list_news_cards,
    localize_news_card,
    normalize_news_card,
    update_news_card,
)


def card(**changes):
    data = {
        "title": {"zh-TW": "虎尾新展覽", "en-US": "", "ja-JP": ""},
        "summary": {"zh-TW": "展覽摘要", "en-US": "", "ja-JP": ""},
        "button_text": {"zh-TW": "查看詳情", "en-US": "", "ja-JP": ""},
        "image_url": "https://example.com/cover.jpg",
        "publish_date": "2026-11-30",
        "button_url": "https://example.com/news",
        "enabled": True,
        "sort_order": 10,
    }
    data.update(changes)
    return data


class Snapshot:
    def __init__(self, document):
        self.id = document.id
        self._document = document
        self.exists = document.id in document.collection.values

    def to_dict(self):
        return dict(self._document.collection.values.get(self.id, {}))


class Document:
    def __init__(self, collection, document_id):
        self.collection = collection
        self.id = document_id

    def set(self, data, merge=False):
        current = self.collection.values.get(self.id, {}) if merge else {}
        self.collection.values[self.id] = {**current, **data}

    def get(self):
        return Snapshot(self)

    def delete(self):
        self.collection.values.pop(self.id, None)


class Collection:
    def __init__(self):
        self.values = {}
        self.counter = 0

    def document(self, document_id=None):
        if document_id is None:
            self.counter += 1
            document_id = f"news-{self.counter}"
        return Document(self, document_id)

    def stream(self):
        return [Snapshot(Document(self, document_id)) for document_id in self.values]


class Database:
    def __init__(self):
        self.news = Collection()

    def collection(self, name):
        self.assert_collection = name
        return self.news


class LineNewsTests(unittest.TestCase):
    def setUp(self):
        force_clear_news_cache()

    def test_validation_and_safe_urls(self):
        self.assertEqual(normalize_news_card(card())["publish_date"], "2026-11-30")
        with self.assertRaises(ValueError):
            normalize_news_card(card(image_url="javascript:alert(1)"))
        with self.assertRaises(ValueError):
            normalize_news_card(card(title={"zh-TW": "<b>危險</b>"}))

    def test_multilingual_fallback(self):
        item = {"id": "1", **normalize_news_card(card())}
        self.assertEqual(localize_news_card(item, "en-US")["title"], "虎尾新展覽")

    def test_crud_sorting_enable_and_empty_data(self):
        database = Database()
        with patch.object(line_news, "get_db", return_value=database):
            self.assertEqual(list_news_cards(active_only=True, use_cache=False), [])
            self.assertEqual(i18n_text("zh-TW", "news_empty"), "目前沒有最新資訊。")
            first = create_news_card(card(sort_order=20))
            second = create_news_card(card(sort_order=5, enabled=False))
            self.assertEqual([item["id"] for item in list_news_cards(use_cache=False)], [second["id"], first["id"]])
            self.assertEqual([item["id"] for item in list_news_cards(active_only=True)], [first["id"]])
            update_news_card(second["id"], card(sort_order=1, enabled=True))
            self.assertEqual(list_news_cards(active_only=True, use_cache=False)[0]["id"], second["id"])
            delete_news_card(first["id"])
            self.assertEqual(len(list_news_cards(use_cache=False)), 1)

    def test_flex_carousel_limits_and_fallback(self):
        items = [{"id": str(index), **normalize_news_card(card(sort_order=index))} for index in range(7)]
        carousel = create_news_carousel(items, "en-US")
        self.assertEqual(carousel["type"], "carousel")
        self.assertEqual(len(carousel["contents"]), 5)
        bubble = carousel["contents"][0]
        self.assertEqual(bubble["body"]["contents"][0]["text"], "虎尾新展覽")
        self.assertEqual(bubble["footer"]["contents"][0]["action"]["type"], "uri")

    def test_admin_news_routes_require_access_and_ui_exists(self):
        news_routes = [route for route in router.routes if "/api/news" in route.path]
        self.assertEqual(len(news_routes), 5)
        self.assertTrue(all(any(dependency.call is require_access for dependency in route.dependant.dependencies) for route in news_routes))
        self.assertIn('data-panel="news-panel"', ADMIN_HTML)
        self.assertIn('id="news-preview-title"', ADMIN_HTML)
        self.assertIn('id="news-image"', ADMIN_HTML)

    def test_news_image_content_detection(self):
        self.assertEqual(detect_news_image(b"\xff\xd8\xffpayload"), ("jpg", "image/jpeg"))
        self.assertEqual(detect_news_image(b"\x89PNG\r\n\x1a\npayload"), ("png", "image/png"))
        self.assertEqual(detect_news_image(b"RIFF\x00\x00\x00\x00WEBPpayload"), ("webp", "image/webp"))
        with self.assertRaises(HTTPException):
            detect_news_image(b"not-an-image")


if __name__ == "__main__":
    unittest.main()
