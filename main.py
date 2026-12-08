import base64
import asyncio
import hashlib
import hmac
import json
import os
import re
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, BackgroundTasks, HTTPException
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from datetime import datetime
from admin_tools import record_deployment_changelog, router as puzzle_admin_router
from beacon_core import process_beacon_event
from config import (
    CWA_API_KEY,
    GEMINI_API_KEY,
    LINE_ACCESS_TOKEN,
    LINE_CHANNEL_SECRET,
    PROFILE_PUBLIC_BASE_URL,
    get_line_account_credentials,
)
from itinerary_processor import process_image_identification, process_itinerary
from puzzle_core import process_puzzle_event, send_line_reply, should_route_to_puzzle
from account_links import create_link_token, get_login_identity, unlink_bot
from firestore_client import get_db
from flex_builder import create_news_carousel
from line_news import list_news_cards
from maps import build_itinerary_google_map_url
from voice_service import close_http_client
from liff_api import router as liff_router
from discovery_passport import router as discovery_router
from liff_security import protect_profile_headers
from line_messaging import fit_line_reply_payload
from bot_i18n import text as i18n_text
from user_profiles import get_profile, normalize_preferences

@asynccontextmanager
async def lifespan(_app):
    try:
        record_deployment_changelog()
    except Exception as error:
        print(f"[CHANGELOG] 自動建立部署日誌失敗: {error}")
    try:
        yield
    finally:
        await close_http_client()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def protect_profile_responses(request: Request, call_next):
    response = await call_next(request)
    protect_profile_headers(request.url.path, response.headers)
    return response


app.include_router(puzzle_admin_router)
app.include_router(liff_router)
app.include_router(discovery_router)

liff_dist = os.path.join(os.path.dirname(__file__), "liff-app", "dist")
if os.path.isdir(liff_dist):
    app.mount("/profile", StaticFiles(directory=liff_dist, html=True), name="profile")

missing_env = [
    name
    for name, value in {
        "LINE_ACCESS_TOKEN": LINE_ACCESS_TOKEN,
        "LINE_CHANNEL_SECRET": LINE_CHANNEL_SECRET,
        "GEMINI_API_KEY": GEMINI_API_KEY,
    }.items()
    if not value
]
if missing_env:
    raise RuntimeError(f"缺少必要環境變數: {', '.join(missing_env)}")
async def send_loading_animation(user_id: str, line_token: str, seconds: int = 60):
    """觸發 LINE 官方的聊天室載入動畫"""
    url = "https://api.line.me/v2/bot/chat/loading/start"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {line_token}"
    }
    payload = {
        "chatId": user_id,       
        "loadingSeconds": seconds 
    }
    async with httpx.AsyncClient() as client:
        try:
            await client.post(url, headers=headers, json=payload, timeout=5.0)
        except Exception as e:
            print(f"觸發 Loading 動畫失敗: {e}")


async def send_latest_news(reply_token, user_id, line_token, account_id):
    language = "zh-TW"
    try:
        identity = await asyncio.to_thread(get_login_identity, account_id, user_id)
        if identity:
            profile = await asyncio.to_thread(get_profile, identity)
            language = normalize_preferences(profile.get("preferences"))["language"]
        cards = await asyncio.to_thread(list_news_cards, True)
    except Exception as error:
        print(f"[LINE_NEWS] 讀取失敗: {error}")
        await send_line_reply(line_token, reply_token, i18n_text(language, "news_error"))
        return
    if not cards:
        await send_line_reply(line_token, reply_token, i18n_text(language, "news_empty"))
        return
    payload = {
        "replyToken": reply_token,
        "messages": [{
            "type": "flex",
            "altText": i18n_text(language, "news_alt")[:400],
            "contents": create_news_carousel(cards, language),
        }],
    }
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            "https://api.line.me/v2/bot/message/reply",
            headers={"Authorization": f"Bearer {line_token}"},
            json=payload,
        )
    if response.status_code != 200:
        print(f"[LINE_NEWS] LINE 回覆失敗: {response.status_code} - {response.text}")

async def background_task_router(payload: dict, line_token: str, account_id: str = "default"):
    """背景分發中心：處理所有耗時的 AI 任務"""
    print("🔥 [DEBUG 0] 成功進入 background_task_router 函式！")
    try:
        events = payload.get("events", [])
        if not events:
            return

        for idx, event in enumerate(events):
            reply_token = event.get("replyToken")
            source = event.get("source", {})
            user_id = source.get("userId")
            
            message = event.get("message", {})
            message_type = message.get("type")
            
            raw_text = message.get("text") if message_type == "text" else None
            user_text = raw_text.strip() if raw_text else ""

            if not reply_token or not user_id:
                continue

            if event.get("type") == "beacon":
                await process_beacon_event(event, line_token, account_id)
                continue

            if message_type == "text" and user_text == "綁定帳號":
                if not PROFILE_PUBLIC_BASE_URL.startswith("https://"):
                    await send_line_reply(line_token, reply_token, "個人中心尚未完成設定，請稍後再試。")
                    continue
                token = await asyncio.to_thread(create_link_token, account_id, user_id)
                link_url = (
                    f"{PROFILE_PUBLIC_BASE_URL}/profile/?account={account_id}"
                    f"#link_token={token}"
                )
                await send_line_reply(
                    line_token,
                    reply_token,
                    f"請於 5 分鐘內開啟連結完成綁定：\n{link_url}",
                )
                continue

            if message_type == "text" and user_text == "解除綁定":
                removed = await asyncio.to_thread(unlink_bot, account_id, user_id)
                message_text = "帳號綁定已解除。" if removed else "目前沒有已綁定帳號。"
                await send_line_reply(line_token, reply_token, message_text)
                continue

            if message_type == "text" and user_text.casefold() in {"最新資訊", "latest news", "最新情報"}:
                await send_latest_news(reply_token, user_id, line_token, account_id)
                continue

            if message_type == "text" and user_text.casefold() in {"探索護照", "discovery passport", "探索パスポート"}:
                if PROFILE_PUBLIC_BASE_URL.startswith("https://"):
                    await send_line_reply(line_token, reply_token, f"{PROFILE_PUBLIC_BASE_URL}/profile/?account={account_id}&tab=discovery")
                else:
                    await send_line_reply(line_token, reply_token, "探索護照尚未完成設定，請稍後再試。")
                continue

            await send_loading_animation(user_id, line_token, seconds=60)

            route_to_puzzle = await should_route_to_puzzle(user_id, user_text, account_id)
            puzzle_image = None
            if route_to_puzzle and message_type == "image" and message.get("id"):
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.get(
                        f"https://api-data.line.me/v2/bot/message/{message['id']}/content",
                        headers={"Authorization": f"Bearer {line_token}"},
                    )
                    response.raise_for_status()
                    puzzle_image = base64.b64encode(response.content).decode()

            if route_to_puzzle and await process_puzzle_event(
                reply_token=reply_token,
                user_id=user_id,
                user_text=user_text,
                message_id=message.get("id"),
                image_base64=puzzle_image,
                line_token=line_token,
                gemini_key=GEMINI_API_KEY,
                account_id=account_id,
            ):
                continue
            
            # 1. 處理圖片辨識
            if message_type == "image":
                message_id = message.get("id")
                if message_id:
                    try:
                        print(f"🖼️ 收到圖片訊息，正在向 LINE 下載圖片，Message ID: {message_id}")
                        # 使用系統 CA 驗證 LINE API HTTPS 憑證
                        async with httpx.AsyncClient() as client:
                            content_url = f"https://api-data.line.me/v2/bot/message/{message_id}/content"
                            headers = {"Authorization": f"Bearer {line_token}"}
                            img_res = await client.get(content_url, headers=headers)
                            
                            if img_res.status_code == 200:
                                image_bytes = img_res.content
                                print(f"✅ 成功下載圖片，大小: {len(image_bytes)} bytes，準備進行辨識...")
                                
                                # 呼叫圖片辨識核心
                                result = await process_image_identification(
                                    image_bytes=image_bytes,
                                    user_id=user_id,
                                    account_id=account_id,
                                )
                                
                                # 取得辨識後的文字並回傳給 LINE
                                ai_response_text = result.get("aiResponse", "辨識完成，但沒有回傳內容。")
                                
                                # 🌟【修復這裡】確實將圖片辨識結果存入歷史紀錄，讓語音抓得到！
                                try:
                                    db = get_db()
                                    hist_ref = db.collection("ItineraryHistory").document()
                                    hist_ref.set({
                                        "user_id": user_id,
                                        "account_id": account_id,
                                        "query": "圖片辨識",
                                        "history_type": "image_recognition",
                                        "location_name": result.get("locationName", ""),
                                        "raw_ai_response": ai_response_text,
                                        "status": "READY",
                                        "created_at": datetime.utcnow(),
                                    })
                                except Exception as e:
                                    print(f"存入圖片辨識歷史紀錄失敗: {e}")
                                
                                line_url = "https://api.line.me/v2/bot/message/reply"
                                line_headers = {"Content-Type": "application/json", "Authorization": f"Bearer {line_token}"}
                                reply_payload = {
                                    "replyToken": reply_token,
                                    "messages": [
                                        {
                                            "type": "text",
                                            "text": ai_response_text,
                                            "quickReply": {
                                                "items": [
                                                    {
                                                        "type": "action",
                                                        "action": {
                                                            "type": "message",
                                                            "label": "🔊 播放語音訊息",
                                                            "text": "播放語音"
                                                        }
                                                    }
                                                ]
                                            }
                                        }
                                    ]
                                }
                                video_url = result.get("videoUrl")
                                video_preview_url = result.get("videoPreviewUrl")
                                if video_url and video_preview_url:
                                    reply_payload["messages"].append({
                                        "type": "video",
                                        "originalContentUrl": video_url,
                                        "previewImageUrl": video_preview_url,
                                    })
                                res = await client.post(
                                    line_url,
                                    headers=line_headers,
                                    json=fit_line_reply_payload(reply_payload),
                                )
                                print(f"🚀 圖片辨識結果回傳 LINE: {res.status_code} - {res.text}")
                            else:
                                print(f"🚨 下載 LINE 圖片失敗: {img_res.status_code} - {img_res.text}")
                    except Exception as e:
                        import traceback
                        print(f"🚨 圖片處理過程發生錯誤:\n{traceback.format_exc()}")
                continue

            # 2. 交給行程與一般導覽大腦
            await process_itinerary(
                reply_token,
                user_id,
                user_text,
                line_token,
                GEMINI_API_KEY,
                CWA_API_KEY,
                account_id,
            )

    except Exception as e:
        import traceback
        print(f"🚨 [DEBUG 崩潰] 抓到例外:\n{traceback.format_exc()}")

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/tts/{profile}/{cache_key}.mp3")
async def tts_audio(profile: str, cache_key: str):
    if not re.fullmatch(r"[\w.-]{1,96}", profile) or not re.fullmatch(
        r"[0-9a-f]{64}", cache_key
    ):
        raise HTTPException(status_code=404, detail="Audio not found")

    bucket_name = os.environ.get("TTS_AUDIO_BUCKET", "").strip()
    if not bucket_name:
        raise HTTPException(status_code=503, detail="Audio storage unavailable")

    from google.cloud import storage

    blob = storage.Client().bucket(bucket_name).blob(f"tts/{profile}/{cache_key}.mp3")
    try:
        audio_bytes = await asyncio.to_thread(blob.download_as_bytes)
    except Exception:
        raise HTTPException(status_code=404, detail="Audio not found")
    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/news-media/{filename}")
async def news_media(filename: str):
    match = re.fullmatch(r"([0-9a-f]{32})\.(jpg|png|webp)", filename)
    if not match:
        raise HTTPException(status_code=404, detail="Image not found")
    bucket_name = os.environ.get("TTS_AUDIO_BUCKET", "").strip()
    if not bucket_name:
        raise HTTPException(status_code=503, detail="Image storage unavailable")

    from google.cloud import storage

    blob = storage.Client().bucket(bucket_name).blob(f"news/{filename}")
    try:
        image_bytes = await asyncio.to_thread(blob.download_as_bytes)
    except Exception:
        raise HTTPException(status_code=404, detail="Image not found")
    media_type = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[match.group(2)]
    return Response(
        content=image_bytes,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/maps/route/{itinerary_id}")
async def itinerary_maps_route(itinerary_id: str):
    if len(itinerary_id) != 20 or not itinerary_id.isalnum():
        raise HTTPException(status_code=404, detail="Itinerary not found")

    document = get_db().collection("ItineraryHistory").document(itinerary_id).get()
    if not document.exists:
        raise HTTPException(status_code=404, detail="Itinerary not found")

    stops = (document.to_dict().get("full_itinerary") or {}).get("stops") or []
    if not stops:
        raise HTTPException(status_code=404, detail="Itinerary has no stops")

    return RedirectResponse(build_itinerary_google_map_url(stops))


async def _handle_line_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    channel_secret: str,
    access_token: str,
    account_id: str = "default",
):
    try:
        body = await request.body()
        signature = request.headers.get("x-line-signature", "")
        expected_signature = base64.b64encode(
            hmac.new(channel_secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        if not signature or not hmac.compare_digest(signature, expected_signature):
            raise HTTPException(status_code=401, detail="Invalid signature")

        payload = json.loads(body)
        if not payload:
            raise HTTPException(status_code=400, detail="Invalid Request")

        background_tasks.add_task(
            background_task_router,
            payload,
            access_token,
            account_id,
        )
        return {"status": "Processing in background"}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")


@app.post("/")
async def generate_itinerary_endpoint(request: Request, background_tasks: BackgroundTasks):
    """既有主要 LINE 帳號 Webhook。"""
    return await _handle_line_webhook(
        request,
        background_tasks,
        LINE_CHANNEL_SECRET,
        LINE_ACCESS_TOKEN,
    )


@app.post("/line/{account_id}")
async def line_account_webhook(
    account_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """額外 LINE 帳號 Webhook。"""
    credentials = get_line_account_credentials(account_id)
    if credentials is None:
        raise HTTPException(status_code=404, detail="LINE account not configured")
    channel_secret, access_token = credentials
    return await _handle_line_webhook(
        request,
        background_tasks,
        channel_secret,
        access_token,
        account_id,
    )
