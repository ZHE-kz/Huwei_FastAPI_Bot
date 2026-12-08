# Huwei FastAPI Bot

探索護照的資料模型、後台操作、測試與部署方式見 [DISCOVERY_PASSPORT.md](DISCOVERY_PASSPORT.md)。

LINE Webhook 的 FastAPI 服務，整合 Gemini、中央氣象署、Firestore 與 Google Drive。專案已包含 Codex 指引與專案級 ponytail skill；clone 後直接用 Codex 開啟資料夾即可接續開發。

## 在新電腦開始

需求：Git、Python 3.12、Codex。

```bash
git clone https://github.com/ZHE-kz/Huwei_FastAPI_Bot.git
cd Huwei_FastAPI_Bot
python -m venv .venv
```

Windows PowerShell：

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

macOS / Linux：

```bash
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

填入 `.env`。本機如需 Firestore / Drive，將服務帳戶 JSON 放在 `credentials/service-account.json`，或使用 `gcloud auth application-default login`。密鑰與憑證目錄已被 Git 忽略。

啟動並檢查：

```bash
python -m uvicorn main:app --reload --port 8000
curl http://127.0.0.1:8000/health
```

成功回應：`{"status":"ok"}`。

## 用 Codex 接續開發

1. 在 Codex 選擇 clone 後的專案資料夾。
2. Codex 會讀取根目錄 `AGENTS.md`，並從 `.agents/skills` 載入專案級 ponytail。
3. 開始前先執行 `git pull --ff-only`；完成後檢查 `git diff`，再由你決定是否 commit / push。

任何電腦都只同步 Git 追蹤的檔案；`.env`、Google 憑證、尚未 commit 的修改不會自動帶過去。

## 非同步共編

每個人從最新 `main` 建立自己的分支，透過 Pull Request 合併；PR 會自動執行 Python 語法檢查，合併到 `main` 後才部署。

```bash
git switch main
git pull --ff-only
git switch -c codex/功能名稱
# 修改並測試
git add <本次檔案>
git commit -m "修改說明"
git push -u origin codex/功能名稱
```

到 GitHub 建立 Pull Request，測試通過並合併後，其他電腦執行 `git pull --ff-only` 取得更新。

每次 GitHub Actions 成功部署後，Cloud Run 會依 commit SHA 自動且不重複地寫入 Firestore `UpdateLogs`，並以這次 push 的 commit 訊息條列更新摘要。管理網站的「更新日誌」分頁仍可手動新增與修改版本、標題及內容。

從管理網站儲存 AI Prompt 時，也會以同一個 Firestore batch 自動建立更新日誌；內容未變更時不重複記錄。

## 主要檔案

- `main.py`：FastAPI 入口、LINE webhook、健康檢查。
- `config.py`：環境變數載入。
- `itinerary_processor.py`：行程與圖片處理流程。
- `puzzle_core.py`、`admin_tools.py`：解謎流程與管理 API。
- `firestore_client.py`、`drive_service.py`：Google Cloud 資料與檔案服務。
- `DEPLOY.md`：GitHub Actions、Cloud Run、Cloudflare 部署說明。

部署細節請看 [DEPLOY.md](DEPLOY.md)。

## 參與貢獻

任何人都可以 Fork 此專案、建立分支並提出 Pull Request。請先閱讀 [CONTRIBUTING.md](CONTRIBUTING.md)；所有變更需通過自動檢查與維護者審核後才會合併。
