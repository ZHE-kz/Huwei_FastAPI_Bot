# 虎尾文化探索護照

## 架構

- 數位典藏後台只管理路線；它先驗證典藏館管理員，再以伺服器端 Secret 呼叫 Bot 管理 API。
- FastAPI 負責發布版本、身分、集章、完成判定及徽章。前端送出的完成狀態與距離一律忽略。
- Firestore 使用 `DiscoveryRoutes`、`DiscoveryRouteVersions`、`UserStamps`、`UserRouteProgress`、`DiscoveryAchievements`。
- 使用者資料 ID 包含 `account_id` 與 LINE Login ID 的雜湊；不同 Bot 帳號不共用私人資料。

## 後台操作

1. 在典藏館後台開啟「典藏內容 → 探索路線」。
2. 建立路線 ID；發布後不可更改。填寫繁中內容，英日文可留空並回退繁中。
3. 從既有典藏地點加入景點。拖曳排序，設定 GPS 半徑 20～500 公尺與最大精度。
4. 選擇自由蒐集、依序探索或必經點＋任選 N 點。
5. 儲存草稿並檢查即時預覽。按「發布新版本」後才會出現在 LIFF。
6. 修改已發布路線只更新草稿；使用者仍使用開始探索時的發布版本。封存不會刪除既有進度。

## 使用者流程

使用者需完成 LINE Login 與 Bot 帳號綁定。GPS 只在按下「取得 GPS 印章」時請求。後端檢查時間不超過 120 秒、未來偏差不超過 30 秒、精度、半徑、路線版本、順序及帳號所有權。只保存驗證距離，不保存原始座標。

## 部署設定

Cloud Run 與 Cloudflare Pages 分別建立同值的 `DISCOVERY_ADMIN_TOKEN` Secret。Cloudflare 設定：

```text
DISCOVERY_API_BASE_URL=https://linebot.zheforge.com
```

部署順序：Bot 零流量修訂 → `/health`、公開路線與 LIFF 測試 → 數位典藏預覽部署 → 後台建立模擬草稿 → 再切正式流量。不得將 Secret 放進前端或 Git。

## 驗收與回復

```powershell
python -X utf8 -m compileall -q .
python -X utf8 -m unittest discover -p "test_*.py"
cd liff-app
npm.cmd test -- --run
npm.cmd run build
```

若新版異常，將 Cloud Run 流量切回前一修訂並回復 Cloudflare Pages 前一部署。Firestore 發布版本不可刪除；封存錯誤路線即可。

## 已知限制

GPS 是目前唯一可核章方式。QR、圖片辨識與 Beacon 可在路線設定中選取，但後端會拒絕核章，直到各自提供可信的 `place_id` 驗證事件。Tour Card 目前為 LIFF 內文化卡片及 Web Share 文字，不產生公開圖片。
