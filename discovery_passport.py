import hashlib
import hmac
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator, model_validator

from account_links import get_bot_identity
from firestore_client import get_db
from liff_auth import LiffIdentity, owner_key, require_liff_identity


router = APIRouter(prefix="/api")
ROUTES = "DiscoveryRoutes"
VERSIONS = "DiscoveryRouteVersions"
STAMPS = "UserStamps"
PROGRESS = "UserRouteProgress"
ACHIEVEMENTS = "DiscoveryAchievements"
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
LANGUAGES = ("zh-TW", "en-US", "ja-JP")
_routes_cache: dict[str, tuple[float, list[dict]]] = {}
CACHE_SECONDS = 30


def _now():
    return datetime.now(timezone.utc)


def _clear_route_cache():
    _routes_cache.clear()


def _localized(value, language="zh-TW") -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    return str(value.get(language) or value.get("zh-TW") or "")


def _public_route(data: dict, language="zh-TW") -> dict:
    result = dict(data)
    result["title"] = _localized(data.get("title"), language)
    result["description"] = _localized(data.get("description"), language)
    result.pop("updated_by", None)
    return result


def _route_version_id(route_id: str, version: int) -> str:
    return f"{route_id}-v{version}"


def _owner(identity: LiffIdentity) -> str:
    return owner_key(identity.account_id, identity.user_id)


def _owned_id(identity: LiffIdentity, value: str) -> str:
    return hashlib.sha256(f"{_owner(identity)}\0{value}".encode()).hexdigest()


def _active(data: dict, now=None) -> bool:
    now = now or _now()
    if data.get("status") != "published" or not data.get("enabled", True):
        return False
    start, end = data.get("publish_from"), data.get("publish_until")
    return (not start or start <= now) and (not end or end >= now)


def _haversine_meters(lat1, lng1, lat2, lng2) -> float:
    radius = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    value = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(value))


def validate_gps(stop: dict, latitude: float, longitude: float, accuracy: float, observed_at: datetime, now=None) -> float:
    now = now or _now()
    gps = (stop.get("verification") or {}).get("gps") or {}
    radius = float(gps.get("radius", 0))
    max_accuracy = min(float(gps.get("max_accuracy", 80)), radius or 80)
    if not 20 <= radius <= 500:
        raise HTTPException(409, "此景點尚未設定有效 GPS 範圍")
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    age = (now - observed_at.astimezone(timezone.utc)).total_seconds()
    if age < -30 or age > 120:
        raise HTTPException(400, "定位資料已過期，請重新定位")
    if not 0 < accuracy <= max_accuracy:
        raise HTTPException(422, "定位精度不足，請移至開闊處重試")
    distance = _haversine_meters(latitude, longitude, float(gps["latitude"]), float(gps["longitude"]))
    if distance > radius:
        raise HTTPException(422, f"尚未進入集章範圍，距離約 {round(distance)} 公尺")
    return distance


def evaluate_completion(route: dict, stamped: set[str]) -> bool:
    place_ids = [str(stop.get("place_id", "")) for stop in route.get("stops") or []]
    rule = route.get("completion_rule") or {"type": "free"}
    if rule.get("type", "free") in {"free", "sequential"}:
        return bool(place_ids) and all(place_id in stamped for place_id in place_ids)
    required = set(rule.get("required_place_ids") or [])
    optional = set(place_ids) - required
    return required.issubset(stamped) and len(optional & stamped) >= max(0, int(rule.get("optional_count", 0)))


class StopPayload(BaseModel):
    place_id: str = Field(min_length=1, max_length=120)
    title: dict[str, str] = Field(default_factory=dict)
    summary: dict[str, str] = Field(default_factory=dict)
    image_url: str = Field(default="", max_length=2048)
    navigation_url: str = Field(default="", max_length=2048)
    verification: dict = Field(default_factory=dict)

    @field_validator("image_url", "navigation_url")
    @classmethod
    def validate_urls(cls, value):
        if value and not value.startswith(("https://", "http://localhost:")):
            raise ValueError("網址必須使用 HTTPS")
        return value

    @model_validator(mode="after")
    def validate_verification(self):
        if set(self.title) - set(LANGUAGES) or set(self.summary) - set(LANGUAGES):
            raise ValueError("不支援的語言欄位")
        methods = set(self.verification.get("methods") or [])
        if methods - {"gps", "qr", "image", "beacon"}:
            raise ValueError("不支援的驗證方式")
        gps = self.verification.get("gps") or {}
        if "gps" in methods:
            try:
                latitude, longitude = float(gps["latitude"]), float(gps["longitude"])
                radius = float(gps.get("radius", 0))
            except (KeyError, TypeError, ValueError):
                raise ValueError("GPS 設定不完整")
            if not -90 <= latitude <= 90 or not -180 <= longitude <= 180 or not 20 <= radius <= 500:
                raise ValueError("GPS 座標或半徑不正確")
        return self


class RoutePayload(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")
    title: dict[str, str]
    description: dict[str, str] = Field(default_factory=dict)
    cover_url: str = Field(default="", max_length=2048)
    category: str = Field(default="culture", max_length=40)
    estimated_minutes: int = Field(default=60, ge=10, le=1440)
    difficulty: Literal["easy", "medium", "hard"] = "easy"
    sort_order: int = Field(default=100, ge=0, le=10000)
    enabled: bool = True
    publish_from: datetime | None = None
    publish_until: datetime | None = None
    completion_rule: dict = Field(default_factory=lambda: {"type": "free"})
    stops: list[StopPayload] = Field(min_length=1, max_length=50)
    badge: dict = Field(default_factory=dict)
    reward: dict = Field(default_factory=dict)

    @field_validator("cover_url")
    @classmethod
    def validate_cover_url(cls, value):
        if value and not value.startswith(("https://", "http://localhost:")):
            raise ValueError("封面網址必須使用 HTTPS")
        return value

    @model_validator(mode="after")
    def validate_route(self):
        if not self.title.get("zh-TW", "").strip():
            raise ValueError("繁中路線名稱為必填")
        if set(self.title) - set(LANGUAGES) or set(self.description) - set(LANGUAGES):
            raise ValueError("不支援的語言欄位")
        if any(len(str(value)) > 120 for value in self.title.values()) or any(len(str(value)) > 1200 for value in self.description.values()):
            raise ValueError("多語言內容過長")
        ids = [stop.place_id for stop in self.stops]
        if len(ids) != len(set(ids)):
            raise ValueError("同一路線不可重複加入景點")
        if self.completion_rule.get("type", "free") not in {"free", "sequential", "required_optional"}:
            raise ValueError("不支援的完成規則")
        required = set(self.completion_rule.get("required_place_ids") or [])
        if not required.issubset(set(ids)):
            raise ValueError("必經點必須屬於此路線")
        if int(self.completion_rule.get("optional_count", 0)) > len(set(ids) - required):
            raise ValueError("任選景點數量超過可選景點")
        if self.publish_from and self.publish_until and self.publish_from >= self.publish_until:
            raise ValueError("發布結束時間必須晚於開始時間")
        return self


class StampRequest(BaseModel):
    place_id: str = Field(min_length=1, max_length=120)
    method: Literal["gps", "qr", "image", "beacon"]
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    accuracy: float | None = Field(default=None, gt=0, le=1000)
    observed_at: datetime | None = None
    proof: str = Field(default="", max_length=2048)
    idempotency_key: str = Field(min_length=12, max_length=128)


def _admin(x_discovery_admin_token: str = Header(default="")):
    expected = os.environ.get("DISCOVERY_ADMIN_TOKEN", "")
    if not expected or not hmac.compare_digest(x_discovery_admin_token, expected):
        raise HTTPException(403, "管理權限不足")


async def _bound_identity(identity: LiffIdentity = Depends(require_liff_identity)):
    if not get_bot_identity(identity):
        raise HTTPException(403, "請先綁定 LINE Bot 帳號")
    return identity


def _published_route(route_id: str) -> dict:
    root = get_db().collection(ROUTES).document(route_id).get()
    if not root.exists:
        raise HTTPException(404, "找不到探索路線")
    root_data = root.to_dict() or {}
    version = int(root_data.get("published_version") or 0)
    if not version or root_data.get("status") == "archived":
        raise HTTPException(404, "找不到已發布探索路線")
    snapshot = get_db().collection(VERSIONS).document(_route_version_id(route_id, version)).get()
    if not snapshot.exists:
        raise HTTPException(409, "路線發布版本不存在")
    snapshot_data = snapshot.to_dict() or {}
    if not _active(snapshot_data):
        raise HTTPException(404, "找不到已發布探索路線")
    return snapshot_data


def clear_discovery_data(identity: LiffIdentity) -> int:
    owner = _owner(identity)
    deleted = 0
    for collection, limit in ((PROGRESS, 100), (STAMPS, 500), (ACHIEVEMENTS, 100)):
        for document in get_db().collection(collection).where("owner_key", "==", owner).limit(limit).stream():
            document.reference.delete()
            deleted += 1
    return deleted


@router.get("/discovery/routes")
def list_routes(language: str = "zh-TW"):
    language = language if language in LANGUAGES else "zh-TW"
    cached = _routes_cache.get(language)
    if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return [dict(item) for item in cached[1]]
    result = []
    for document in get_db().collection(ROUTES).limit(100).stream():
        data = document.to_dict() or {}
        if int(data.get("published_version") or 0) and data.get("status") != "archived":
            try:
                result.append(_public_route(_published_route(document.id), language))
            except HTTPException:
                continue
    result = sorted(result, key=lambda item: (item.get("sort_order", 999), item.get("title", "")))
    _routes_cache[language] = (time.monotonic(), result)
    return [dict(item) for item in result]


@router.get("/discovery/routes/{route_id}")
def route_detail(route_id: str, language: str = "zh-TW"):
    if not ID_PATTERN.fullmatch(route_id):
        raise HTTPException(404, "找不到探索路線")
    return _public_route(_published_route(route_id), language if language in LANGUAGES else "zh-TW")


@router.get("/me/discovery")
def my_discovery(identity: LiffIdentity = Depends(_bound_identity)):
    owner = _owner(identity)
    progress = [doc.to_dict() or {} for doc in get_db().collection(PROGRESS).where("owner_key", "==", owner).limit(100).stream()]
    stamps = [doc.to_dict() or {} for doc in get_db().collection(STAMPS).where("owner_key", "==", owner).limit(500).stream()]
    achievements = [doc.to_dict() or {} for doc in get_db().collection(ACHIEVEMENTS).where("owner_key", "==", owner).limit(100).stream()]
    return {"progress": progress, "stamps": stamps, "achievements": achievements}


@router.post("/me/discovery/routes/{route_id}/start", status_code=201)
def start_route(route_id: str, identity: LiffIdentity = Depends(_bound_identity)):
    route = _published_route(route_id)
    ref = get_db().collection(PROGRESS).document(_owned_id(identity, route_id))
    existing = ref.get()
    if existing.exists:
        return existing.to_dict()
    now = _now()
    reusable = {
        stop.get("place_id") for stop in route.get("stops", [])
        if get_db().collection(STAMPS).document(_owned_id(identity, stop.get("place_id", ""))).get().exists
    }
    completed = evaluate_completion(route, reusable)
    data = {"owner_key": _owner(identity), "account_id": identity.account_id, "route_id": route_id, "route_version": route["version"], "status": "completed" if completed else "active", "stamped_place_ids": sorted(reusable), "started_at": now, "updated_at": now}
    if completed:
        data["completed_at"] = now
        badge = route.get("badge") or {}
        if badge:
            get_db().collection(ACHIEVEMENTS).document(_owned_id(identity, f"route:{route_id}")).set({"owner_key": _owner(identity), "account_id": identity.account_id, "route_id": route_id, "route_version": route["version"], "badge": badge, "unlocked_at": now})
    ref.set(data)
    return data


@router.post("/me/discovery/routes/{route_id}/stamps", status_code=201)
def collect_stamp(route_id: str, body: StampRequest, identity: LiffIdentity = Depends(_bound_identity)):
    db = get_db()
    progress_ref = db.collection(PROGRESS).document(_owned_id(identity, route_id))
    progress_snapshot = progress_ref.get()
    if not progress_snapshot.exists:
        raise HTTPException(409, "請先開始探索路線")
    progress = progress_snapshot.to_dict() or {}
    version = int(progress.get("route_version") or 0)
    route_snapshot = db.collection(VERSIONS).document(_route_version_id(route_id, version)).get()
    if not route_snapshot.exists:
        raise HTTPException(409, "探索中的路線版本不存在")
    route = route_snapshot.to_dict() or {}
    stop = next((item for item in route.get("stops", []) if item.get("place_id") == body.place_id), None)
    if not stop:
        raise HTTPException(404, "此景點不屬於探索路線")
    methods = set((stop.get("verification") or {}).get("methods") or [])
    if body.method not in methods:
        raise HTTPException(409, "此景點不支援所選驗證方式")
    stamped = set(progress.get("stamped_place_ids") or [])
    reusable_stamp = db.collection(STAMPS).document(_owned_id(identity, body.place_id)).get()
    if reusable_stamp.exists:
        stamped.add(body.place_id)
        completed = evaluate_completion(route, stamped)
        progress.update({"stamped_place_ids": sorted(stamped), "status": "completed" if completed else "active", "updated_at": _now()})
        if completed and not progress.get("completed_at"):
            progress["completed_at"] = _now()
        progress_ref.set(progress, merge=True)
        return {"stamp": reusable_stamp.to_dict(), "progress": progress, "idempotent": True, "reused": True}
    if body.place_id in stamped:
        stamp = db.collection(STAMPS).document(_owned_id(identity, body.place_id)).get()
        return {"stamp": stamp.to_dict() if stamp.exists else {}, "progress": progress, "idempotent": True}
    if route.get("completion_rule", {}).get("type") == "sequential":
        ordered = [item.get("place_id") for item in route.get("stops", [])]
        expected = next((place_id for place_id in ordered if place_id not in stamped), None)
        if expected != body.place_id:
            raise HTTPException(409, "請依路線順序取得印章")
    if body.method != "gps":
        raise HTTPException(501, "此驗證方式尚未接上既有驗證流程")
    if None in {body.latitude, body.longitude, body.accuracy, body.observed_at}:
        raise HTTPException(400, "GPS 驗證資料不完整")
    distance = validate_gps(stop, body.latitude, body.longitude, body.accuracy, body.observed_at)
    now = _now()
    stamp_data = {"owner_key": _owner(identity), "account_id": identity.account_id, "place_id": body.place_id, "method": body.method, "verified_at": now, "route_id": route_id, "route_version": version, "distance_meters": round(distance, 1)}
    db.collection(STAMPS).document(_owned_id(identity, body.place_id)).set(stamp_data, merge=True)
    stamped.add(body.place_id)
    completed = evaluate_completion(route, stamped)
    progress.update({"stamped_place_ids": sorted(stamped), "status": "completed" if completed else "active", "updated_at": now})
    if completed and not progress.get("completed_at"):
        progress["completed_at"] = now
        badge = route.get("badge") or {}
        if badge:
            db.collection(ACHIEVEMENTS).document(_owned_id(identity, f"route:{route_id}")).set({"owner_key": _owner(identity), "account_id": identity.account_id, "route_id": route_id, "route_version": version, "badge": badge, "unlocked_at": now})
    progress_ref.set(progress, merge=True)
    return {"stamp": stamp_data, "progress": progress, "idempotent": False}


@router.get("/admin/discovery/routes", dependencies=[Depends(_admin)])
def admin_list_routes():
    return [dict(document.to_dict() or {}, id=document.id) for document in get_db().collection(ROUTES).limit(250).stream()]


@router.post("/admin/discovery/routes", status_code=201, dependencies=[Depends(_admin)])
def admin_create_route(body: RoutePayload):
    ref = get_db().collection(ROUTES).document(body.id)
    if ref.get().exists:
        raise HTTPException(409, "路線 ID 已存在")
    data = body.model_dump()
    data.update({"status": "draft", "draft_version": 1, "published_version": 0, "created_at": _now(), "updated_at": _now()})
    ref.set(data)
    return data


@router.put("/admin/discovery/routes/{route_id}", dependencies=[Depends(_admin)])
def admin_update_route(route_id: str, body: RoutePayload):
    if route_id != body.id:
        raise HTTPException(400, "路線 ID 不可變更")
    ref = get_db().collection(ROUTES).document(route_id)
    current = ref.get()
    if not current.exists:
        raise HTTPException(404, "找不到路線")
    existing = current.to_dict() or {}
    data = body.model_dump()
    published_version = int(existing.get("published_version", 0))
    data.update({"status": "published" if published_version else "draft", "has_unpublished_changes": bool(published_version), "draft_version": int(existing.get("draft_version", 0)) + 1, "published_version": published_version, "created_at": existing.get("created_at") or _now(), "updated_at": _now()})
    ref.set(data)
    return data


@router.post("/admin/discovery/routes/{route_id}/publish", dependencies=[Depends(_admin)])
def admin_publish_route(route_id: str):
    ref = get_db().collection(ROUTES).document(route_id)
    current = ref.get()
    if not current.exists:
        raise HTTPException(404, "找不到路線")
    data = current.to_dict() or {}
    version = int(data.get("published_version", 0)) + 1
    snapshot = dict(data, id=route_id, version=version, status="published", published_at=_now())
    get_db().collection(VERSIONS).document(_route_version_id(route_id, version)).set(snapshot)
    ref.set({"status": "published", "published_version": version, "has_unpublished_changes": False, "published_at": snapshot["published_at"], "updated_at": _now()}, merge=True)
    _clear_route_cache()
    return snapshot


@router.get("/admin/discovery/routes/{route_id}/versions", dependencies=[Depends(_admin)])
def admin_route_versions(route_id: str):
    documents = get_db().collection(VERSIONS).where("id", "==", route_id).limit(100).stream()
    return sorted((document.to_dict() or {} for document in documents), key=lambda item: int(item.get("version", 0)), reverse=True)


@router.post("/admin/discovery/routes/{route_id}/copy", status_code=201, dependencies=[Depends(_admin)])
def admin_copy_route(route_id: str):
    source = get_db().collection(ROUTES).document(route_id).get()
    if not source.exists:
        raise HTTPException(404, "找不到路線")
    new_id = f"{route_id[:50]}-{secrets.token_hex(3)}"
    data = source.to_dict() or {}
    data.update({"id": new_id, "status": "draft", "draft_version": 1, "published_version": 0, "created_at": _now(), "updated_at": _now()})
    get_db().collection(ROUTES).document(new_id).set(data)
    return data


@router.delete("/admin/discovery/routes/{route_id}", status_code=204, dependencies=[Depends(_admin)])
def admin_archive_route(route_id: str):
    ref = get_db().collection(ROUTES).document(route_id)
    if not ref.get().exists:
        raise HTTPException(404, "找不到路線")
    ref.set({"status": "archived", "enabled": False, "updated_at": _now()}, merge=True)
    _clear_route_cache()
    return Response(status_code=204)
