import asyncio
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1 import Query
from openpyxl import load_workbook
from pydantic import BaseModel, Field

from beacon_core import BEACON_COLLECTION, normalize_beacon_config
from config import PUZZLE_ADMIN_SECRET
from firestore_client import get_db
from puzzle_core import PUZZLE_COLLECTION, force_clear_puzzle_cache, load_puzzle_config, normalize_stage
from prompt_store import list_prompts, save_prompt
from line_news import (
    create_news_card,
    delete_news_card,
    list_news_cards,
    update_news_card,
)

router = APIRouter(prefix="/admin/puzzles")
IMPORT_COLUMNS = [
    "stage_id",
    "agent_intro",
    "vision_target",
    "puzzle_hint",
    "puzzle_answer",
    "success_text",
    "next_stage_id",
    "requires_image",
]
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_NEWS_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMPORT_ROWS = 200
ACCESS_COOKIE = "puzzle_access"
ACCESS_SECONDS = 60 * 60 * 8
CHANGELOG_COLLECTION = "UpdateLogs"


def sign_access(data):
    if not PUZZLE_ADMIN_SECRET:
        raise HTTPException(503, "後台通行密鑰尚未設定")
    payload = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(PUZZLE_ADMIN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def verify_access(token):
    try:
        payload, signature = token.rsplit(".", 1)
        expected = hmac.new(PUZZLE_ADMIN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not PUZZLE_ADMIN_SECRET or not hmac.compare_digest(signature, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if data.get("exp", 0) > time.time() else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def require_access(request: Request):
    if not verify_access(request.cookies.get(ACCESS_COOKIE, "")):
        raise HTTPException(403, "請從數位典藏館管理後台進入")


class PuzzleSettings(BaseModel):
    start_command: str
    start_stage: str


class PuzzleStage(BaseModel):
    agent_intro: str
    vision_target: str = ""
    puzzle_hint: str
    puzzle_answer: str
    success_text: str
    next_stage_id: str = ""
    requires_image: bool = False


class PromptUpdate(BaseModel):
    content: str


class ChangelogEntry(BaseModel):
    title: str
    summary: str
    version: str = ""


class BeaconConfig(BaseModel):
    enabled: bool = True
    place_name: str = Field(min_length=1, max_length=100)
    message: str = Field(default="", max_length=2000)
    enter_message: str = Field(default="", max_length=2000)
    leave_message: str = Field(default="", max_length=2000)
    banner_message: str = Field(default="", max_length=2000)
    cooldown_seconds: int = Field(default=300, ge=0, le=86400)


class NewsCardInput(BaseModel):
    title: dict[str, str]
    summary: dict[str, str]
    button_text: dict[str, str]
    image_url: str
    publish_date: str
    button_url: str
    enabled: bool = True
    sort_order: int = 0


def detect_news_image(content):
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp", "image/webp"
    raise HTTPException(400, "封面僅支援 JPG、PNG 或 WebP 圖片")


def changelog_data(entry):
    data = {
        "title": entry.title.strip(),
        "summary": entry.summary.strip(),
        "version": entry.version.strip(),
    }
    if not data["title"] or not data["summary"]:
        raise HTTPException(400, "標題與更新內容不可空白")
    if len(data["title"]) > 100 or len(data["summary"]) > 5000 or len(data["version"]) > 30:
        raise HTTPException(400, "輸入內容過長")
    return data


def decode_deploy_text(name):
    try:
        return base64.b64decode(os.environ.get(name, "")).decode().strip()
    except (ValueError, UnicodeDecodeError):
        return ""


def record_deployment_changelog():
    commit_sha = os.environ.get("DEPLOY_COMMIT_SHA", "").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        return False
    title = decode_deploy_text("DEPLOY_COMMIT_TITLE_B64")
    summary = decode_deploy_text("DEPLOY_COMMIT_SUMMARY_B64")
    data = {
        "title": (title.splitlines()[0] if title else "自動部署")[:100],
        "summary": (summary or f"- 部署 commit {commit_sha[:7]}")[:5000],
        "version": commit_sha[:7],
        "source": "deployment",
        "created_at": datetime.now(timezone.utc),
    }
    try:
        get_db().collection(CHANGELOG_COLLECTION).document(f"deploy-{commit_sha}").create(data)
        return True
    except AlreadyExists:
        return False


def parse_bool(value):
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "是", "需要"}


def read_spreadsheet(filename, content):
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix == ".csv":
        reader = csv.reader(io.StringIO(content.decode("utf-8-sig")))
        rows = list(reader)
    elif suffix == ".xlsx":
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
    else:
        raise HTTPException(400, "僅支援 .csv 或 .xlsx")

    if not rows:
        raise HTTPException(400, "試算表是空的")

    headers = [str(value or "").strip() for value in rows[0]]
    nonempty_headers = [header for header in headers if header]
    if len(nonempty_headers) != len(set(nonempty_headers)):
        raise HTTPException(400, "欄位名稱不可重複")
    if "stage_id" not in headers or "puzzle_answer" not in headers:
        raise HTTPException(400, "缺少必要欄位：stage_id、puzzle_answer")

    return [
        {header: value for header, value in zip(headers, row) if header}
        for row in rows[1:]
        if any(value not in (None, "") for value in row)
    ]


def validate_import_rows(rows):
    if not rows:
        raise HTTPException(400, "沒有可匯入的題目")
    if len(rows) > MAX_IMPORT_ROWS:
        raise HTTPException(400, f"一次最多匯入 {MAX_IMPORT_ROWS} 題")

    stages = []
    errors = []
    for row_number, row in enumerate(rows, start=2):
        stage_id = str(row.get("stage_id") or "").strip()
        answer = str(row.get("puzzle_answer") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", stage_id):
            errors.append(f"第 {row_number} 列：stage_id 格式錯誤")
            continue
        if not answer:
            errors.append(f"第 {row_number} 列：puzzle_answer 不可空白")
            continue

        stages.append(
            normalize_stage(
                stage_id,
                {
                    "agent_intro": str(row.get("agent_intro") or "").strip(),
                    "vision_target": str(row.get("vision_target") or "").strip(),
                    "puzzle_hint": str(row.get("puzzle_hint") or "").strip(),
                    "puzzle_answer": answer,
                    "success_text": str(row.get("success_text") or "").strip(),
                    "next_stage_id": str(row.get("next_stage_id") or "").strip(),
                    "requires_image": parse_bool(row.get("requires_image")),
                },
            )
        )

    if errors:
        raise HTTPException(400, {"errors": errors[:20]})
    return stages


@router.get("/enter")
async def puzzle_admin_enter(token: str):
    if not verify_access(token):
        raise HTTPException(403, "通行連結無效或已過期")
    response = RedirectResponse("/admin/puzzles", 303)
    response.set_cookie(
        ACCESS_COOKIE,
        sign_access({"exp": int(time.time()) + ACCESS_SECONDS}),
        max_age=ACCESS_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/admin/puzzles",
    )
    return response


@router.get("", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def puzzle_admin_page():
    return HTMLResponse(ADMIN_HTML)


@router.get("/template.csv", dependencies=[Depends(require_access)])
async def puzzle_template():
    sample = [
        "STAGE_01",
        "第一關開始，請依提示完成任務。",
        "虎尾糖廠煙囪",
        "煙囪主要是什麼顏色？",
        "紅色",
        "答對了！",
        "STAGE_02",
        "true",
    ]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(IMPORT_COLUMNS)
    writer.writerow(sample)
    return PlainTextResponse(
        "\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="puzzle-template.csv"'},
    )


@router.get("/api", dependencies=[Depends(require_access)])
async def list_puzzles():
    return await load_puzzle_config()


@router.post("/api/import", dependencies=[Depends(require_access)])
async def import_puzzles(file: UploadFile = File(...)):
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "檔案不可超過 5 MB")

    try:
        stages = validate_import_rows(read_spreadsheet(file.filename or "", content))
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(400, f"無法讀取試算表：{error}") from error
    database = get_db()
    batch = database.batch()
    for stage in stages:
        batch.set(database.collection(PUZZLE_COLLECTION).document(stage["stage_id"]), stage)
    batch.commit()
    force_clear_puzzle_cache()
    return {"ok": True, "imported": len(stages)}


@router.put("/api/settings", dependencies=[Depends(require_access)])
async def update_settings(settings: PuzzleSettings):
    if not settings.start_command.strip() or not settings.start_stage.strip():
        raise HTTPException(400, "啟動指令與起始關卡不可空白")
    get_db().collection(PUZZLE_COLLECTION).document("_settings").set(settings.model_dump())
    force_clear_puzzle_cache()
    return {"ok": True}


@router.put("/api/stages/{stage_id}", dependencies=[Depends(require_access)])
async def update_stage(stage_id: str, stage: PuzzleStage):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", stage_id):
        raise HTTPException(400, "關卡 ID 只能使用英數、底線與連字號")
    data = normalize_stage(stage_id, stage.model_dump())
    get_db().collection(PUZZLE_COLLECTION).document(stage_id).set(data)
    force_clear_puzzle_cache()
    return {"ok": True, "stage": data}


@router.get("/api/beacons", dependencies=[Depends(require_access)])
async def list_beacons():
    items = []
    for document in get_db().collection(BEACON_COLLECTION).stream():
        items.append({"hwid": document.id, **normalize_beacon_config(document.to_dict())})
    return {"beacons": sorted(items, key=lambda item: item["hwid"])}


@router.put("/api/beacons/{hwid}", dependencies=[Depends(require_access)])
async def update_beacon(hwid: str, beacon: BeaconConfig):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", hwid):
        raise HTTPException(400, "hwid 只能使用英數、底線與連字號")
    data = normalize_beacon_config(beacon.model_dump())
    if not data["place_name"]:
        raise HTTPException(400, "地點名稱不可空白")
    get_db().collection(BEACON_COLLECTION).document(hwid).set(data)
    return {"ok": True, "beacon": {"hwid": hwid, **data}}


@router.delete("/api/beacons/{hwid}", dependencies=[Depends(require_access)])
async def delete_beacon(hwid: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", hwid):
        raise HTTPException(400, "hwid 格式錯誤")
    get_db().collection(BEACON_COLLECTION).document(hwid).delete()
    return {"ok": True}


@router.get("/api/prompts", dependencies=[Depends(require_access)])
async def get_prompts():
    return {"prompts": list_prompts()}


@router.put("/api/prompts/{prompt_id}", dependencies=[Depends(require_access)])
async def update_prompt(prompt_id: str, prompt: PromptUpdate):
    try:
        changed = save_prompt(
            prompt_id,
            prompt.content,
            changelog={
                "title": f"更新 AI Prompt：{prompt_id}",
                "summary": f"已修改網站後台的 {prompt_id} Prompt（{len(prompt.content)} 字）。",
                "version": "",
                "source": "prompt",
                "created_at": datetime.now(timezone.utc),
            },
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except Exception as error:
        raise HTTPException(503, f"無法儲存 Prompt：{error}") from error
    return {"ok": True, "changed": changed}


@router.get("/api/changelog", dependencies=[Depends(require_access)])
async def get_changelog():
    documents = (
        get_db()
        .collection(CHANGELOG_COLLECTION)
        .order_by("created_at", direction=Query.DESCENDING)
        .limit(50)
        .stream()
    )
    entries = []
    for document in documents:
        data = document.to_dict()
        entries.append({"id": document.id, **data, "created_at": data["created_at"].isoformat()})
    return {"entries": entries}


@router.post("/api/changelog", dependencies=[Depends(require_access)])
async def create_changelog(entry: ChangelogEntry):
    data = {**changelog_data(entry), "source": "manual", "created_at": datetime.now(timezone.utc)}
    document = get_db().collection(CHANGELOG_COLLECTION).document()
    document.set(data)
    return {"ok": True, "entry": {"id": document.id, **data, "created_at": data["created_at"].isoformat()}}


@router.put("/api/changelog/{entry_id}", dependencies=[Depends(require_access)])
async def update_changelog(entry_id: str, entry: ChangelogEntry):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", entry_id):
        raise HTTPException(400, "更新日誌 ID 格式錯誤")
    document = get_db().collection(CHANGELOG_COLLECTION).document(entry_id)
    if not document.get().exists:
        raise HTTPException(404, "找不到更新日誌")
    document.update({**changelog_data(entry), "updated_at": datetime.now(timezone.utc)})
    return {"ok": True}


@router.get("/api/news", dependencies=[Depends(require_access)])
async def get_news():
    return {"items": list_news_cards(use_cache=False)}


@router.post("/api/news-image", dependencies=[Depends(require_access)])
async def upload_news_image(request: Request, file: UploadFile = File(...)):
    content = await file.read(MAX_NEWS_IMAGE_BYTES + 1)
    if not content:
        raise HTTPException(400, "請選擇封面圖片")
    if len(content) > MAX_NEWS_IMAGE_BYTES:
        raise HTTPException(400, "封面圖片不可超過 4 MB")
    extension, content_type = detect_news_image(content)
    bucket_name = os.environ.get("TTS_AUDIO_BUCKET", "").strip()
    if not bucket_name:
        raise HTTPException(503, "媒體儲存空間尚未設定")

    from google.cloud import storage

    object_name = f"news/{uuid.uuid4().hex}.{extension}"
    blob = storage.Client().bucket(bucket_name).blob(object_name)
    blob.cache_control = "public, max-age=31536000, immutable"
    try:
        await asyncio.to_thread(blob.upload_from_string, content, content_type=content_type)
    except Exception as error:
        print(f"[LINE_NEWS] 封面上傳失敗: {type(error).__name__}")
        raise HTTPException(502, "封面圖片上傳失敗，請稍後再試") from error
    base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    return {"url": f"{base_url}/news-media/{object_name.removeprefix('news/')}"}


@router.post("/api/news", dependencies=[Depends(require_access)])
async def create_news(news: NewsCardInput):
    try:
        return {"ok": True, "item": create_news_card(news.model_dump())}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/api/news/{news_id}", dependencies=[Depends(require_access)])
async def update_news(news_id: str, news: NewsCardInput):
    try:
        return {"ok": True, "item": update_news_card(news_id, news.model_dump())}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.delete("/api/news/{news_id}", dependencies=[Depends(require_access)])
async def delete_news(news_id: str):
    try:
        delete_news_card(news_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return {"ok": True}


ADMIN_HTML = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>虎尾 Bot 管理後台</title><style>
body{font:16px system-ui;max-width:980px;margin:auto;padding:24px;background:#f5f7f5;color:#18311f}h1{margin-top:0}
section{background:white;padding:20px;margin:16px 0;border-radius:12px;box-shadow:0 2px 12px #0001}label{display:block;margin:10px 0 4px}
input,textarea{box-sizing:border-box;width:100%;padding:10px;border:1px solid #b8c7bb;border-radius:7px}textarea{min-height:76px}.prompt textarea{min-height:260px;font:14px ui-monospace,monospace}.prompt,.log{border-top:1px solid #ddd;padding:12px 0}.log p{white-space:pre-wrap}button,.button{display:inline-block;margin-top:14px;padding:10px 16px;border:0;border-radius:7px;background:#1d7a3b;color:white;cursor:pointer;text-decoration:none}button.danger{background:#a72c2c;margin-left:8px}.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0}.tabs button{margin:0;background:#dce7df;color:#18311f}.tabs button.active{background:#1d7a3b;color:white}.panel[hidden]{display:none}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.stage{border-top:1px solid #ddd;padding:12px 0}.muted{color:#607067}.status{margin-left:10px}.news-preview{max-width:320px;border:1px solid #ddd;border-radius:14px;overflow:hidden;background:#fff}.news-preview img{width:100%;aspect-ratio:20/13;object-fit:cover;background:#eee}.news-preview div{padding:16px}.news-preview h3{margin:0 0 8px}.news-preview p{white-space:pre-wrap}.news-preview a{display:block;padding:11px;text-align:center;background:#1d7a3b;color:white;border-radius:7px;text-decoration:none}@media(max-width:650px){.grid{grid-template-columns:1fr}}
</style></head><body><h1>虎尾 Bot 管理後台</h1><p class="muted">管理解謎題庫、AI Prompt 與更新日誌；修改會直接寫入 Firestore。</p>
<nav class="tabs"><button type="button" class="active" data-panel="puzzle-panel">解謎題庫</button><button type="button" data-panel="beacon-panel">LINE Beacon</button><button type="button" data-panel="news-panel">最新資訊</button><button type="button" data-panel="prompt-panel">AI Prompt</button><button type="button" data-panel="changelog-panel">更新日誌</button></nav>
<div id="puzzle-panel" class="panel"><section><h2>遊戲設定</h2><form id="settings"><div class="grid"><div><label>啟動指令</label><input name="start_command" required></div><div><label>起始關卡</label><input name="start_stage" required></div></div><button>儲存設定</button></form></section>
<section><h2>試算表匯入</h2><p class="muted">支援 CSV、XLSX，最多 5 MB／200 題。同 ID 關卡會覆寫，其他既有關卡不刪除。</p><form id="upload"><input type="file" name="file" accept=".csv,.xlsx" required><button>上傳並匯入</button><span id="upload-status" class="status"></span></form><a class="button" href="/admin/puzzles/template.csv">下載 CSV 範本</a></section>
<section><h2>新增／修改關卡</h2><form id="stage"><div class="grid"><div><label>關卡 ID</label><input name="stage_id" placeholder="STAGE_01" required></div><div><label>下一關 ID</label><input name="next_stage_id"></div></div><label>開場文字</label><textarea name="agent_intro" required></textarea><label>圖片辨識目標</label><textarea name="vision_target"></textarea><label><input style="width:auto" type="checkbox" name="requires_image"> 此關需要先上傳照片</label><label>題目／提示</label><textarea name="puzzle_hint" required></textarea><label>正確答案</label><input name="puzzle_answer" required><label>答對訊息</label><textarea name="success_text" required></textarea><button>儲存關卡</button></form></section>
<section><h2>目前關卡</h2><div id="list"></div></section></div>
<div id="beacon-panel" class="panel" hidden><section><h2>新增／修改 LINE Beacon</h2><p class="muted">每台 Beacon 使用唯一 hwid；重複 hwid 會更新原設定。</p><form id="beacon"><div class="grid"><div><label>Beacon hwid</label><input name="hwid" maxlength="64" pattern="[A-Za-z0-9_-]+" required></div><div><label>地點名稱</label><input name="place_name" maxlength="100" required></div></div><div class="grid"><div><label>冷卻秒數</label><input name="cooldown_seconds" type="number" min="0" max="86400" value="300" required></div><div><label><input style="width:auto" type="checkbox" name="enabled" checked> 啟用這台 Beacon</label></div></div><label>通用自訂訊息（選填）</label><textarea name="message" maxlength="2000"></textarea><label>進入訊息 enter（選填，優先於通用訊息）</label><textarea name="enter_message" maxlength="2000"></textarea><label>離開訊息 leave（選填）</label><textarea name="leave_message" maxlength="2000"></textarea><label>鄰近訊息 banner（選填）</label><textarea name="banner_message" maxlength="2000"></textarea><button>儲存 Beacon</button><button id="beacon-cancel" type="button">清空表單</button><span id="beacon-status" class="status"></span></form></section><section><h2>已設定的 Beacon</h2><div id="beacon-list"></div></section></div>
<div id="news-panel" class="panel" hidden><section><h2>新增／修改最新資訊</h2><form id="news-form"><div class="grid"><div><label>標題（繁中）</label><input name="title_zh" maxlength="100" required><label>摘要（繁中）</label><textarea name="summary_zh" maxlength="500" required></textarea><label>按鈕文字（繁中）</label><input name="button_zh" maxlength="40" value="查看詳情" required></div><div><label>即時預覽</label><article class="news-preview"><img id="news-preview-image" alt="封面預覽"><div><h3 id="news-preview-title">標題預覽</h3><p id="news-preview-summary">摘要預覽</p><small id="news-preview-date"></small><a id="news-preview-button">查看詳情</a></div></article></div></div><details><summary>英文與日文翻譯（留空時回退繁中）</summary><div class="grid"><div><label>Title (en-US)</label><input name="title_en" maxlength="100"><label>Summary (en-US)</label><textarea name="summary_en" maxlength="500"></textarea><label>Button (en-US)</label><input name="button_en" maxlength="40"></div><div><label>タイトル (ja-JP)</label><input name="title_ja" maxlength="100"><label>概要 (ja-JP)</label><textarea name="summary_ja" maxlength="500"></textarea><label>ボタン (ja-JP)</label><input name="button_ja" maxlength="40"></div></div></details><div class="grid"><div><label>封面圖片 URL（HTTPS）</label><input name="image_url" type="url" pattern="https://.*" required><label>上傳封面圖片</label><input id="news-image" type="file" accept="image/jpeg,image/png,image/webp"><small class="muted">選擇圖片後會上傳並自動填入 URL；支援 JPG、PNG、WebP，最大 4 MB。</small><label>按鈕連結（HTTPS）</label><input name="button_url" type="url" pattern="https://.*" required></div><div><label>發布日期</label><input name="publish_date" type="date" required><label>排序順序（小到大）</label><input name="sort_order" type="number" min="-10000" max="10000" value="0" required><label><input style="width:auto" type="checkbox" name="enabled" checked> 啟用</label></div></div><button id="news-submit">新增資訊</button><button id="news-cancel" type="button" hidden>取消修改</button><span id="news-status" class="status"></span></form></section><section><h2>資訊卡片</h2><div id="news-list"></div></section></div>
<div id="prompt-panel" class="panel" hidden><section><h2>AI Prompt 管理</h2><p class="muted">變數必須保留，格式為 <code>{{variable}}</code>。儲存後最多 5 分鐘內套用到所有 Cloud Run 實例。</p><div id="prompts"></div></section></div>
<div id="changelog-panel" class="panel" hidden><section><h2>建立／修改更新日誌</h2><p class="muted">部署成功時會自動建立；也可以在這裡手動新增或修改。</p><form id="changelog-form"><div class="grid"><div><label>版本（選填）</label><input name="version" maxlength="30" placeholder="v1.2.0"></div><div><label>標題</label><input name="title" maxlength="100" required></div></div><label>更新內容</label><textarea name="summary" maxlength="5000" required></textarea><button id="changelog-submit">建立日誌</button><button id="changelog-cancel" type="button" hidden>取消修改</button><span id="changelog-status" class="status"></span></form></section><section><h2>最近更新</h2><div id="changelog-list"></div></section></div>
<script>const settings=document.querySelector('#settings'),stage=document.querySelector('#stage'),upload=document.querySelector('#upload'),list=document.querySelector('#list'),beaconForm=document.querySelector('#beacon'),beaconList=document.querySelector('#beacon-list'),beaconCancel=document.querySelector('#beacon-cancel'),beaconStatus=document.querySelector('#beacon-status'),newsForm=document.querySelector('#news-form'),newsImage=document.querySelector('#news-image'),newsList=document.querySelector('#news-list'),newsSubmit=document.querySelector('#news-submit'),newsCancel=document.querySelector('#news-cancel'),newsStatus=document.querySelector('#news-status'),prompts=document.querySelector('#prompts'),changelogForm=document.querySelector('#changelog-form'),changelogList=document.querySelector('#changelog-list'),changelogSubmit=document.querySelector('#changelog-submit'),changelogCancel=document.querySelector('#changelog-cancel'),changelogStatus=document.querySelector('#changelog-status'),uploadStatus=document.querySelector('#upload-status');
document.querySelectorAll('.tabs button').forEach(button=>button.onclick=()=>{document.querySelectorAll('.tabs button').forEach(item=>item.classList.toggle('active',item===button));document.querySelectorAll('.panel').forEach(panel=>panel.hidden=panel.id!==button.dataset.panel)});
async function api(path='',options={}){const headers=options.body instanceof FormData?{}:{'Content-Type':'application/json'};const r=await fetch('/admin/puzzles/api'+path,{...options,headers:{...headers,...options.headers}});if(!r.ok)throw new Error(await r.text());return r.json()}
function renderPrompts(items){prompts.replaceChildren(...items.map(p=>{const form=document.createElement('form');form.className='prompt';const title=document.createElement('h3');title.textContent=p.title;const variables=document.createElement('p');variables.className='muted';variables.textContent='必要變數：'+p.variables.map(name=>'{{'+name+'}}').join('、');const textarea=document.createElement('textarea');textarea.value=p.content;textarea.required=true;textarea.maxLength=20000;const button=document.createElement('button');button.textContent='儲存 Prompt';const status=document.createElement('span');status.className='status';form.append(title,variables,textarea,button,status);form.onsubmit=async e=>{e.preventDefault();status.textContent='儲存中…';try{const result=await api('/prompts/'+encodeURIComponent(p.id),{method:'PUT',body:JSON.stringify({content:textarea.value})});status.textContent=result.changed?'已儲存並記錄更新日誌':'內容未變更';if(result.changed){const current=await api('/changelog');renderChangelog(current.entries)}}catch(error){status.textContent='儲存失敗：'+error.message}};return form}))}
function resetChangelog(){changelogForm.reset();delete changelogForm.dataset.id;changelogSubmit.textContent='建立日誌';changelogCancel.hidden=true}
function editChangelog(item){changelogForm.elements.namedItem('version').value=item.version||'';changelogForm.elements.namedItem('title').value=item.title;changelogForm.elements.namedItem('summary').value=item.summary;changelogForm.dataset.id=item.id;changelogSubmit.textContent='儲存修改';changelogCancel.hidden=false;changelogForm.scrollIntoView({behavior:'smooth'})}
function renderChangelog(items){changelogList.replaceChildren(...items.map(item=>{const row=document.createElement('article');row.className='log';const title=document.createElement('h3');title.textContent=(item.source==='deployment'?'自動｜':'')+(item.version?item.version+' — ':'')+item.title;const timestamp=document.createElement('time');timestamp.className='muted';timestamp.textContent=new Date(item.created_at).toLocaleString('zh-TW');const summary=document.createElement('p');summary.textContent=item.summary;const edit=document.createElement('button');edit.type='button';edit.textContent='修改';edit.onclick=()=>editChangelog(item);row.append(title,timestamp,summary,edit);return row}))}
function resetBeacon(){beaconForm.reset();beaconForm.enabled.checked=true;beaconForm.cooldown_seconds.value=300;beaconForm.hwid.readOnly=false;beaconStatus.textContent=''}
function fillBeacon(item){resetBeacon();for(const [key,value] of Object.entries(item)){if(beaconForm[key])beaconForm[key].type==='checkbox'?beaconForm[key].checked=value:beaconForm[key].value=value??''}beaconForm.hwid.readOnly=true;beaconForm.scrollIntoView({behavior:'smooth'})}
function renderBeacons(items){beaconList.replaceChildren(...items.map(item=>{const row=document.createElement('article');row.className='stage';const title=document.createElement('strong');title.textContent=item.hwid+' — '+item.place_name+(item.enabled?'':'（停用）');const detail=document.createElement('p');detail.className='muted';detail.textContent='冷卻 '+item.cooldown_seconds+' 秒';const edit=document.createElement('button');edit.type='button';edit.textContent='編輯';edit.onclick=()=>fillBeacon(item);const remove=document.createElement('button');remove.type='button';remove.className='danger';remove.textContent='刪除';remove.onclick=async()=>{if(!confirm('確定刪除 Beacon '+item.hwid+'？'))return;await api('/beacons/'+encodeURIComponent(item.hwid),{method:'DELETE'});await load()};row.append(title,detail,edit,remove);return row}))}
function previewNews(){document.querySelector('#news-preview-title').textContent=newsForm.title_zh.value||'標題預覽';document.querySelector('#news-preview-summary').textContent=newsForm.summary_zh.value||'摘要預覽';document.querySelector('#news-preview-date').textContent=newsForm.publish_date.value||'';document.querySelector('#news-preview-button').textContent=newsForm.button_zh.value||'查看詳情';const image=document.querySelector('#news-preview-image');if(newsForm.image_url.value.startsWith('https://'))image.src=newsForm.image_url.value;else image.removeAttribute('src')}
function resetNews(){newsForm.reset();newsForm.button_zh.value='查看詳情';newsForm.sort_order.value=0;newsForm.enabled.checked=true;delete newsForm.dataset.id;newsSubmit.textContent='新增資訊';newsCancel.hidden=true;newsStatus.textContent='';previewNews()}
function fillNews(item){resetNews();newsForm.dataset.id=item.id;const fields=[['title','title'],['summary','summary'],['button','button_text']];for(const [name,key] of fields){newsForm[name+'_zh'].value=item[key]['zh-TW']||'';newsForm[name+'_en'].value=item[key]['en-US']||'';newsForm[name+'_ja'].value=item[key]['ja-JP']||''}for(const key of ['image_url','publish_date','button_url','sort_order'])newsForm[key].value=item[key]??'';newsForm.enabled.checked=item.enabled;newsSubmit.textContent='儲存修改';newsCancel.hidden=false;previewNews();newsForm.scrollIntoView({behavior:'smooth'})}
function renderNews(items){newsList.replaceChildren(...items.map(item=>{const row=document.createElement('article');row.className='stage';const title=document.createElement('strong');title.textContent=item.sort_order+' — '+item.title['zh-TW']+(item.enabled?'':'（停用）');const detail=document.createElement('p');detail.className='muted';detail.textContent=item.publish_date;const edit=document.createElement('button');edit.type='button';edit.textContent='編輯';edit.onclick=()=>fillNews(item);const remove=document.createElement('button');remove.type='button';remove.className='danger';remove.textContent='刪除';remove.onclick=async()=>{if(!confirm('確定刪除此資訊？'))return;await api('/news/'+encodeURIComponent(item.id),{method:'DELETE'});await load()};row.append(title,detail,edit,remove);return row}))}
async function load(){const [data,beaconData,newsData,promptData,changelogData]=await Promise.all([api(),api('/beacons'),api('/news'),api('/prompts'),api('/changelog')]);settings.start_command.value=data.settings.start_command;settings.start_stage.value=data.settings.start_stage;renderBeacons(beaconData.beacons);renderNews(newsData.items);renderPrompts(promptData.prompts);renderChangelog(changelogData.entries);list.replaceChildren(...Object.entries(data.stages).sort().map(([id,s])=>{const row=document.createElement('div');row.className='stage';const title=document.createElement('strong');title.textContent=id+' — '+s.puzzle_hint;const edit=document.createElement('button');edit.textContent='編輯';edit.onclick=()=>fill(id,s);row.append(title,document.createElement('br'),edit);return row}))}
function fill(id,s){stage.stage_id.value=id;for(const [key,value] of Object.entries(s)){if(stage[key])stage[key].type==='checkbox'?stage[key].checked=value:stage[key].value=value??''}stage.scrollIntoView({behavior:'smooth'})}
settings.onsubmit=async e=>{e.preventDefault();await api('/settings',{method:'PUT',body:JSON.stringify(Object.fromEntries(new FormData(settings)))});alert('設定已儲存')};
upload.onsubmit=async e=>{e.preventDefault();uploadStatus.textContent='匯入中…';try{const result=await api('/import',{method:'POST',body:new FormData(upload)});uploadStatus.textContent='已匯入 '+result.imported+' 題';upload.reset();await load()}catch(error){uploadStatus.textContent='匯入失敗：'+error.message}};
stage.onsubmit=async e=>{e.preventDefault();const data=Object.fromEntries(new FormData(stage));const id=data.stage_id;delete data.stage_id;data.requires_image=stage.requires_image.checked;await api('/stages/'+encodeURIComponent(id),{method:'PUT',body:JSON.stringify(data)});alert('關卡已儲存');await load()};
beaconCancel.onclick=resetBeacon;
beaconForm.onsubmit=async e=>{e.preventDefault();beaconStatus.textContent='儲存中…';try{const data=Object.fromEntries(new FormData(beaconForm));const hwid=data.hwid;delete data.hwid;data.enabled=beaconForm.enabled.checked;data.cooldown_seconds=Number(data.cooldown_seconds);await api('/beacons/'+encodeURIComponent(hwid),{method:'PUT',body:JSON.stringify(data)});resetBeacon();beaconStatus.textContent='已儲存';await load()}catch(error){beaconStatus.textContent='儲存失敗：'+error.message}};
newsForm.addEventListener('input',previewNews);newsCancel.onclick=resetNews;
newsImage.onchange=async()=>{const file=newsImage.files[0];if(!file)return;if(!['image/jpeg','image/png','image/webp'].includes(file.type)||file.size>4*1024*1024){newsStatus.textContent='封面僅支援 JPG、PNG、WebP，且不可超過 4 MB';newsImage.value='';return}const data=new FormData();data.append('file',file);newsImage.disabled=true;newsStatus.textContent='封面上傳中…';try{const result=await api('/news-image',{method:'POST',body:data});newsForm.image_url.value=result.url;previewNews();newsStatus.textContent='封面已上傳並填入 URL'}catch(error){newsStatus.textContent='封面上傳失敗：'+error.message}finally{newsImage.disabled=false}};
newsForm.onsubmit=async e=>{e.preventDefault();newsStatus.textContent='儲存中…';const id=newsForm.dataset.id;const data={title:{'zh-TW':newsForm.title_zh.value,'en-US':newsForm.title_en.value,'ja-JP':newsForm.title_ja.value},summary:{'zh-TW':newsForm.summary_zh.value,'en-US':newsForm.summary_en.value,'ja-JP':newsForm.summary_ja.value},button_text:{'zh-TW':newsForm.button_zh.value,'en-US':newsForm.button_en.value,'ja-JP':newsForm.button_ja.value},image_url:newsForm.image_url.value,publish_date:newsForm.publish_date.value,button_url:newsForm.button_url.value,enabled:newsForm.enabled.checked,sort_order:Number(newsForm.sort_order.value)};try{await api('/news'+(id?'/'+encodeURIComponent(id):''),{method:id?'PUT':'POST',body:JSON.stringify(data)});resetNews();newsStatus.textContent=id?'已修改':'已新增';await load()}catch(error){newsStatus.textContent='儲存失敗：'+error.message}};
changelogCancel.onclick=()=>{resetChangelog();changelogStatus.textContent=''};
changelogForm.onsubmit=async e=>{e.preventDefault();const id=changelogForm.dataset.id;changelogStatus.textContent=id?'儲存中…':'建立中…';try{const data=Object.fromEntries(new FormData(changelogForm));await api('/changelog'+(id?'/'+encodeURIComponent(id):''),{method:id?'PUT':'POST',body:JSON.stringify(data)});resetChangelog();changelogStatus.textContent=id?'已修改':'已建立';const current=await api('/changelog');renderChangelog(current.entries)}catch(error){changelogStatus.textContent='操作失敗：'+error.message}};
load();
</script></body></html>"""
