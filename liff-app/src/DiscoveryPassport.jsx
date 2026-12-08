import React, { useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";

const text = {
  "zh-TW": { title: "探索任務", intro: "用數位印章走讀虎尾，把每次到訪收進文化護照。", routes: "主題路線", active: "進行中", completed: "已完成", empty: "目前沒有已發布路線", start: "開始探索", back: "返回路線", stamp: "取得 GPS 印章", locating: "正在確認位置…", denied: "無法取得定位。請允許位置權限，或使用景點提供的替代驗證。", inaccurate: "定位精度不足，請移至開闊處再試。", linked: "請先綁定 LINE Bot 帳號，才能保存探索進度。", stops: "個景點", minutes: "分鐘", easy: "輕鬆", medium: "適中", hard: "挑戰", locked: "尚未解鎖", collected: "已取得", passport: "我的成就護照", share: "分享 Tour Card", shared: "路線完成", list: "列表", map: "地圖" },
  "en-US": { title: "Discovery missions", intro: "Walk through Huwei, collect digital stamps, and keep each visit in your cultural passport.", routes: "Theme routes", active: "In progress", completed: "Completed", empty: "No published routes yet", start: "Start route", back: "Back to routes", stamp: "Get GPS stamp", locating: "Checking location…", denied: "Location is unavailable. Allow location access or use an alternative offered on site.", inaccurate: "Location accuracy is too low. Move outdoors and try again.", linked: "Link your LINE Bot account to save progress.", stops: "stops", minutes: "min", easy: "Easy", medium: "Moderate", hard: "Challenge", locked: "Locked", collected: "Collected", passport: "My achievement passport", share: "Share Tour Card", shared: "Route completed", list: "List", map: "Map" },
  "ja-JP": { title: "探索ミッション", intro: "虎尾を歩き、デジタルスタンプを集めて文化パスポートに残します。", routes: "テーマルート", active: "進行中", completed: "完了", empty: "公開中のルートはありません", start: "探索を始める", back: "ルートへ戻る", stamp: "GPSスタンプを取得", locating: "位置を確認中…", denied: "位置情報を取得できません。許可するか、現地の別の認証方法を利用してください。", inaccurate: "位置精度が不足しています。開けた場所で再試行してください。", linked: "進捗を保存するには LINE Bot アカウントを連携してください。", stops: "スポット", minutes: "分", easy: "やさしい", medium: "普通", hard: "挑戦", locked: "未解放", collected: "取得済み", passport: "実績パスポート", share: "Tour Cardを共有", shared: "ルート完了", list: "一覧", map: "地図" },
};

function label(language, key) { return text[language]?.[key] || text["zh-TW"][key] || key; }
function local(value, language) { return typeof value === "string" ? value : value?.[language] || value?.["zh-TW"] || ""; }

export default function DiscoveryPassport({ language, linked }) {
  const [routes, setRoutes] = useState([]);
  const [passport, setPassport] = useState({ progress: [], stamps: [], achievements: [] });
  const [selected, setSelected] = useState(null);
  const [mode, setMode] = useState("list");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState("");

  async function load() {
    setRoutes(await api(`/api/discovery/routes?language=${encodeURIComponent(language)}`));
    if (linked) setPassport(await api("/api/me/discovery"));
  }
  useEffect(() => { load().catch(() => setMessage(label(language, "empty"))); }, [language, linked]);
  const progressByRoute = useMemo(() => new Map(passport.progress.map((row) => [row.route_id, row])), [passport]);

  async function start(route) {
    if (!linked) { setMessage(label(language, "linked")); return; }
    setBusy(route.id);
    try { await api(`/api/me/discovery/routes/${route.id}/start`, { method: "POST" }); await load(); setSelected(route); }
    finally { setBusy(""); }
  }

  function stamp(route, stop) {
    if (!navigator.geolocation) { setMessage(label(language, "denied")); return; }
    setBusy(stop.place_id); setMessage(label(language, "locating"));
    navigator.geolocation.getCurrentPosition(async (position) => {
      try {
        await api(`/api/me/discovery/routes/${route.id}/stamps`, { method: "POST", body: JSON.stringify({ place_id: stop.place_id, method: "gps", latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy: position.coords.accuracy, observed_at: new Date(position.timestamp).toISOString(), idempotency_key: crypto.randomUUID() }) });
        setMessage(label(language, "collected")); await load();
      } catch (error) { setMessage(error.status === 422 ? error.message : label(language, "denied")); }
      finally { setBusy(""); }
    }, () => { setBusy(""); setMessage(label(language, "denied")); }, { enableHighAccuracy: true, timeout: 12000, maximumAge: 0 });
  }

  async function shareCard(route) {
    const summary = `${route.title}\n${route.stops.length} ${label(language, "stops")}\n${label(language, "shared")}`;
    if (navigator.share) await navigator.share({ title: route.title, text: summary, url: location.href });
    else await navigator.clipboard.writeText(summary);
  }

  if (selected) {
    const progress = progressByRoute.get(selected.id);
    const stamped = new Set(progress?.stamped_place_ids || []);
    return <div className="passport-page"><button className="text-button passport-back" onClick={() => setSelected(null)}>{label(language, "back")}</button><section className="passport-detail-head"><div><p className="section-kicker">{label(language, "title")}</p><h2>{selected.title}</h2><p>{selected.description}</p></div>{selected.cover_url && <img src={selected.cover_url} alt="" />}</section><DiscoveryMap stops={selected.stops} />{message && <p className="save-message" role="status">{message}</p>}<ol className="passport-stops">{selected.stops.map((stop, index) => { const done = stamped.has(stop.place_id); const gps = (stop.verification?.methods || []).includes("gps"); return <li key={stop.place_id}><span className={`stamp-mark ${done ? "done" : ""}`} aria-hidden="true">{String(index + 1).padStart(2, "0")}</span><div><h3>{local(stop.title, language) || stop.place_id}</h3><p>{local(stop.summary, language)}</p><small>{done ? label(language, "collected") : label(language, "locked")}</small></div><div className="passport-stop-actions">{stop.navigation_url && <a className="button" href={stop.navigation_url}>{label(language, "map")}</a>}{progress && gps && !done && <button className="primary" disabled={busy === stop.place_id} onClick={() => stamp(selected, stop)}>{busy === stop.place_id ? label(language, "locating") : label(language, "stamp")}</button>}</div></li>; })}</ol>{progress?.status === "completed" && <section className="tour-card"><p>{label(language, "passport")}</p><h3>{selected.title}</h3><strong>{stamped.size}/{selected.stops.length}</strong><button className="primary" onClick={() => shareCard(selected)}>{label(language, "share")}</button></section>}</div>;
  }

  return <div className="passport-page"><section className="page-intro"><div><p className="section-kicker">Huwei Discovery Passport</p><h2>{label(language, "title")}</h2><p>{label(language, "intro")}</p></div><div className="passport-view-switch"><button className={mode === "list" ? "active" : ""} onClick={() => setMode("list")}>{label(language, "list")}</button><button className={mode === "map" ? "active" : ""} onClick={() => setMode("map")}>{label(language, "map")}</button></div></section>{message && <p className="save-message" role="status">{message}</p>}{mode === "map" && <DiscoveryMap stops={routes.flatMap((route) => route.stops || [])} />}<section className="passport-route-list" aria-label={label(language, "routes")}>{routes.length ? routes.map((route) => { const progress = progressByRoute.get(route.id); const count = progress?.stamped_place_ids?.length || 0; return <article className="passport-route" key={route.id}>{route.cover_url && <img src={route.cover_url} alt="" />}<div><p className="section-kicker">{route.category}</p><h3>{route.title}</h3><p>{route.description}</p><div className="route-meta"><span>{route.stops.length} {label(language, "stops")}</span><span>{route.estimated_minutes} {label(language, "minutes")}</span><span>{label(language, route.difficulty)}</span></div><progress value={count} max={route.stops.length}>{count}/{route.stops.length}</progress><div className="actions"><button className="primary" disabled={busy === route.id} onClick={() => progress ? setSelected(route) : start(route)}>{progress ? label(language, progress.status === "completed" ? "completed" : "active") : label(language, "start")}</button><button onClick={() => setSelected(route)}>{label(language, "routes")}</button></div></div></article>; }) : <div className="empty-state page-empty"><h3>{label(language, "empty")}</h3></div>}</section></div>;
}

function DiscoveryMap({ stops }) {
  const element = useRef(null);
  useEffect(() => {
    if (!element.current) return undefined;
    let disposed = false, map;
    import("leaflet").then(({ default: L }) => {
      if (disposed || !element.current) return;
      map = L.map(element.current, { scrollWheelZoom: false }).setView([23.709, 120.431], 13);
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>', maxZoom: 19 }).addTo(map);
      const points = stops.map((stop) => ({ stop, gps: stop.verification?.gps })).filter(({ gps }) => Number.isFinite(Number(gps?.latitude)) && Number.isFinite(Number(gps?.longitude)));
      points.forEach(({ stop, gps }) => L.circleMarker([gps.latitude, gps.longitude], { radius: 8 }).bindTooltip(local(stop.title, "zh-TW") || stop.place_id).addTo(map));
      if (points.length) map.fitBounds(points.map(({ gps }) => [gps.latitude, gps.longitude]), { padding: [24, 24], maxZoom: 16 });
    });
    return () => { disposed = true; map?.remove(); };
  }, [stops]);
  return <div className="passport-map" ref={element} aria-label="Discovery route map" />;
}
