import unittest
import sys
import types
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pydantic import ValidationError

sys.modules.setdefault("firestore_client", types.SimpleNamespace(get_db=lambda: None))
sys.modules.setdefault("account_links", types.SimpleNamespace(get_bot_identity=lambda _identity: object()))

from discovery_passport import (
    RoutePayload,
    StampRequest,
    _admin,
    _bound_identity,
    _owned_id,
    _route_version_id,
    admin_create_route,
    admin_publish_route,
    admin_route_versions,
    admin_update_route,
    collect_stamp,
    evaluate_completion,
    route_detail,
    start_route,
    validate_gps,
)
from liff_auth import LiffIdentity


def route_payload(**updates):
    data = {
        "id": "sugar-memory",
        "title": {"zh-TW": "糖都記憶"},
        "completion_rule": {"type": "free"},
        "stops": [
            {
                "place_id": "place-1",
                "verification": {
                    "methods": ["gps"],
                    "gps": {
                        "latitude": 23.709,
                        "longitude": 120.431,
                        "radius": 80,
                        "max_accuracy": 60,
                    },
                },
            }
        ],
    }
    data.update(updates)
    return data


class FakeSnapshot:
    def __init__(self, reference, value):
        self.reference = reference
        self.id = reference.id
        self._value = value
        self.exists = value is not None

    def to_dict(self):
        return dict(self._value or {})


class FakeDocument:
    def __init__(self, database, collection, document_id):
        self.database, self.collection, self.id = database, collection, document_id

    def get(self):
        return FakeSnapshot(self, self.database.rows.get(self.collection, {}).get(self.id))

    def set(self, value, merge=False):
        rows = self.database.rows.setdefault(self.collection, {})
        rows[self.id] = {**(rows.get(self.id, {}) if merge else {}), **value}

    def delete(self):
        self.database.rows.get(self.collection, {}).pop(self.id, None)


class FakeQuery:
    def __init__(self, database, collection, filters=None, maximum=None):
        self.database, self.collection = database, collection
        self.filters, self.maximum = filters or [], maximum

    def where(self, field, operator, value):
        if operator != "==":
            raise AssertionError("test fake only supports equality")
        return FakeQuery(self.database, self.collection, [*self.filters, (field, value)], self.maximum)

    def limit(self, maximum):
        return FakeQuery(self.database, self.collection, self.filters, maximum)

    def stream(self):
        rows = list(self.database.rows.get(self.collection, {}).items())
        for field, value in self.filters:
            rows = [(key, row) for key, row in rows if row.get(field) == value]
        if self.maximum is not None:
            rows = rows[: self.maximum]
        return [FakeSnapshot(FakeDocument(self.database, self.collection, key), row) for key, row in rows]


class FakeCollection(FakeQuery):
    def document(self, document_id):
        return FakeDocument(self.database, self.collection, document_id)


class FakeDatabase:
    def __init__(self):
        self.rows = {}

    def collection(self, name):
        return FakeCollection(self, name)


class DiscoveryPassportTests(unittest.TestCase):
    def test_route_requires_unique_stable_place_ids(self):
        duplicate = route_payload(stops=route_payload()["stops"] * 2)
        with self.assertRaises(ValidationError):
            RoutePayload(**duplicate)

    def test_completion_rules_are_server_evaluated(self):
        stops = [{"place_id": "a"}, {"place_id": "b"}, {"place_id": "c"}]
        self.assertFalse(evaluate_completion({"stops": stops, "completion_rule": {"type": "free"}}, {"a", "b"}))
        self.assertTrue(evaluate_completion({"stops": stops, "completion_rule": {"type": "sequential"}}, {"a", "b", "c"}))
        rule = {"type": "required_optional", "required_place_ids": ["a"], "optional_count": 1}
        self.assertTrue(evaluate_completion({"stops": stops, "completion_rule": rule}, {"a", "c"}))

    def test_gps_checks_freshness_accuracy_and_radius(self):
        stop = route_payload()["stops"][0]
        now = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        distance = validate_gps(stop, 23.7091, 120.4311, 20, now, now)
        self.assertLess(distance, 80)
        for latitude, accuracy, observed in [
            (23.7091, 100, now),
            (23.72, 20, now),
            (23.7091, 20, now - timedelta(minutes=3)),
        ]:
            with self.assertRaises(HTTPException):
                validate_gps(stop, latitude, 120.4311, accuracy, observed, now)

    def test_owner_documents_are_isolated_by_bot_account(self):
        first = _owned_id(LiffIdentity("default", "same-login"), "route-a")
        second = _owned_id(LiffIdentity("second", "same-login"), "route-a")
        self.assertNotEqual(first, second)

    def test_stamp_document_key_is_idempotent(self):
        identity = LiffIdentity("default", "login-user")
        self.assertEqual(_owned_id(identity, "place-a"), _owned_id(identity, "place-a"))

    def test_version_keys_are_immutable(self):
        self.assertEqual(_route_version_id("route-a", 3), "route-a-v3")

    def test_admin_secret_is_required(self):
        with patch.dict("os.environ", {"DISCOVERY_ADMIN_TOKEN": "test-secret"}, clear=False):
            _admin("test-secret")
            with self.assertRaises(HTTPException):
                _admin("wrong")

    def test_private_routes_require_bot_link(self):
        identity = LiffIdentity("default", "login-user")
        with patch("discovery_passport.get_bot_identity", return_value=None):
            with self.assertRaises(HTTPException) as context:
                _bound_identity(identity).send(None)
        self.assertEqual(context.exception.status_code, 403)

    def test_published_versions_remain_immutable(self):
        database = FakeDatabase()
        first = RoutePayload(**route_payload())
        with patch("discovery_passport.get_db", return_value=database):
            admin_create_route(first)
            version_one = admin_publish_route(first.id)
            changed = RoutePayload(**route_payload(title={"zh-TW": "新版糖都記憶"}))
            admin_update_route(first.id, changed)
            self.assertEqual(route_detail(first.id)["title"], "糖都記憶")
            version_two = admin_publish_route(first.id)
            versions = admin_route_versions(first.id)
        self.assertEqual(version_one["version"], 1)
        self.assertEqual(version_two["version"], 2)
        self.assertEqual([item["version"] for item in versions], [2, 1])

    def test_gps_stamp_is_idempotent_and_account_isolated(self):
        database = FakeDatabase()
        route = RoutePayload(**route_payload())
        first = LiffIdentity("default", "login-user")
        second = LiffIdentity("second", "login-user")
        request = StampRequest(
            place_id="place-1", method="gps", latitude=23.7091,
            longitude=120.4311, accuracy=20, observed_at=datetime.now(timezone.utc),
            idempotency_key="request-key-0001",
        )
        with patch("discovery_passport.get_db", return_value=database):
            admin_create_route(route)
            admin_publish_route(route.id)
            start_route(route.id, first)
            result = collect_stamp(route.id, request, first)
            repeated = collect_stamp(route.id, request, first)
            other_progress = start_route(route.id, second)
        self.assertEqual(result["progress"]["status"], "completed")
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(other_progress["stamped_place_ids"], [])


if __name__ == "__main__":
    unittest.main()
