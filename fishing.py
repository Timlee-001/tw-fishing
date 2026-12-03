"""
台灣釣況資料抓取（由 GitHub Actions 定時執行）

- 潮汐：中央氣象署「潮汐預報－未來 1 個月」(F-A0021-001)，需要環境變數 CWA_KEY
        取得每個鄉鎮的滿潮、乾潮時間與潮高，再用餘弦曲線補成逐時潮位。
        若沒有金鑰或抓取失敗，改用 Open-Meteo 海洋模型的海平面高度（較不準，頁面會標示）。
- 天氣、風、浪：Open-Meteo（免金鑰）
- 輸出：docs/data.json（網頁讀這個檔案）
"""
import json, math, os, sys, time, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone

TW = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
SPOTS = json.load(open(os.path.join(ROOT, "docs", "spots.json"), encoding="utf-8"))
DAYS = 30          # 日期欄顯示天數（潮汐：氣象署約 1 個月）
WX_DAYS = 16       # 天氣、浪：Open-Meteo 最多 16 天


LOG = []


def log(msg):
    line = datetime.now(TW).strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    LOG.append(line)


def get_json(url, tries=2, timeout=25):
    name = url.split("?")[0]
    for i in range(tries):
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "tw-fishing/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            log(f"成功 {name}（{time.time()-t0:.1f} 秒）")
            return data
        except Exception as e:
            body = ""
            if hasattr(e, "read"):
                try:
                    body = e.read().decode("utf-8", "ignore")[:300]
                except Exception:
                    pass
            log(f"失敗 {name} 第 {i+1} 次（{time.time()-t0:.1f} 秒）：{e} {body}")
            if i < tries - 1:
                time.sleep(15 * (i + 1))
    return None


def norm(s):
    return str(s or "").replace("台", "臺").replace(" ", "")


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_time(s):
    s = str(s).strip().replace("/", "-")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            t = datetime.strptime(s.replace("+08:00", "+0800"), fmt)
            return t if t.tzinfo else t.replace(tzinfo=TW)
        except ValueError:
            pass
    return None


# ---------- 氣象署潮汐 ----------
def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def height_cm(ev):
    """從一筆滿／乾潮資料取出潮高（公分），優先用臺灣高程基準 TWVD（和氣象署網頁圖相同）。"""
    hs = ev.get("TideHeights") or ev.get("TideHeight") or {}
    if not isinstance(hs, dict):
        hs = {"x": hs}
    for key in ("AboveTWVD", "AboveLocalMSL", "AboveChartDatum"):
        if key in hs and num(hs[key]) is not None:
            return num(hs[key]), key
    for k, v in list(hs.items()) + list(ev.items()):
        if "Above" in k and num(v) is not None:
            return num(v), k
    return None, None


def cwa_locations(raw):
    """整理成 {鄉鎮名: {lat, lon, events:[(時間, 滿/乾, 潮高)]}}"""
    locs = {}
    for d in walk(raw):
        name = d.get("LocationName")
        if not name:
            continue
        evs = []
        for e in walk(d):
            if "DateTime" in e and "Tide" in e:
                t = parse_time(e["DateTime"])
                h, _ = height_cm(e)
                if t and h is not None and ("滿" in str(e["Tide"]) or "乾" in str(e["Tide"])):
                    evs.append((t, "滿潮" if "滿" in str(e["Tide"]) else "乾潮", h))
        if evs:
            locs[norm(name)] = {"lat": num(d.get("Latitude")), "lon": num(d.get("Longitude")), "events": evs}
    # 判斷單位：潮高若最大值小於 10，視為公尺，換成公分
    allh = [abs(e[2]) for L in locs.values() for e in L["events"]]
    if allh and max(allh) < 10:
        for L in locs.values():
            L["events"] = [(t, k, h * 100) for t, k, h in L["events"]]
    for L in locs.values():
        L["events"] = sorted(set(L["events"]))
    return locs


def match_location(spot, locs):
    want = norm(spot["cwa"])
    if want in locs:
        return want
    for k in locs:
        if want in k or k in want:
            return k
    best, bd = None, 1e9
    for k, L in locs.items():
        if L["lat"] and L["lon"]:
            dd = (L["lat"] - spot["lat"]) ** 2 + (L["lon"] - spot["lon"]) ** 2
            if dd < bd:
                best, bd = k, dd
    return best if bd < 0.3 ** 2 else None  # 超過約 30 公里就不硬配


def hourly_from_events(events, hours):
    """滿乾潮之間用半個餘弦曲線連接，算出每個整點的潮高。"""
    if len(events) >= 2:  # 頭尾各補一個推估的滿／乾潮，讓第一個潮之前、最後一個潮之後也有曲線
        (a1, k1, h1), (a2, k2, h2) = events[0], events[1]
        (b1, l1, g1), (b2, l2, g2) = events[-2], events[-1]
        events = [(a1 - (a2 - a1), k2, h2)] + list(events) + [(b2 + (b2 - b1), l1, g1)]
    out = []
    for t in hours:
        v = None
        for (t1, _, h1), (t2, _, h2) in zip(events, events[1:]):
            if t1 <= t <= t2:
                f = (t - t1).total_seconds() / max(1, (t2 - t1).total_seconds())
                v = h1 + (h2 - h1) * (1 - math.cos(math.pi * f)) / 2
                break
        out.append(round(v, 1) if v is not None else None)
    return out


# ---------- 主程式 ----------
def main():
    now = datetime.now(TW)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hours = [start + timedelta(hours=i) for i in range(DAYS * 24)]

    locs, cwa_ok = {}, False
    key = os.environ.get("CWA_KEY", "").strip()
    if key:
        url = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/F-A0021-001?" + urllib.parse.urlencode({"Authorization": key, "format": "JSON"})
        raw = get_json(url)
        if raw:
            # 留一小段原始資料，格式若有變可以對照
            sample = json.dumps(raw, ensure_ascii=False)[:4000]
            open(os.path.join(ROOT, "debug", "cwa_sample.txt"), "w", encoding="utf-8").write(sample)
            locs = cwa_locations(raw)
            cwa_ok = bool(locs)
            open(os.path.join(ROOT, "debug", "cwa_locations.txt"), "w", encoding="utf-8").write(
                "\n".join(f"{k}\t{v['lat']}\t{v['lon']}" for k, v in sorted(locs.items())) + "\n")
            log(f"氣象署潮汐：取得 {len(locs)} 個地點：{'、'.join(list(locs)[:8])}…")
    else:
        log("沒有設定 CWA_KEY，潮汐改用模型資料")

    # 多個釣點合成一次查詢，每批 25 點（約 120 點分 5 批）
    def multi(base, lats, lons, extra, size=25):
        res = []
        for i in range(0, len(lats), size):
            la, lo = lats[i:i + size], lons[i:i + size]
            q = dict(extra, latitude=",".join(str(x) for x in la), longitude=",".join(str(x) for x in lo))
            r = get_json(base + "?" + urllib.parse.urlencode(q), tries=4, timeout=60)
            if isinstance(r, dict):
                r = [r]
            res += r if isinstance(r, list) and len(r) == len(la) else [None] * len(la)
            time.sleep(2)
        return res

    W = multi("https://api.open-meteo.com/v1/forecast", [s["lat"] for s in SPOTS], [s["lon"] for s in SPOTS], {
        "hourly": "temperature_2m,precipitation,weather_code,wind_speed_10m,wind_direction_10m,is_day",
        "daily": "sunrise,sunset", "wind_speed_unit": "ms", "timezone": "Asia/Taipei", "forecast_days": WX_DAYS})
    M = multi("https://marine-api.open-meteo.com/v1/marine", [s["sea_lat"] for s in SPOTS], [s["sea_lon"] for s in SPOTS], {
        "hourly": "wave_height,sea_level_height_msl", "timezone": "Asia/Taipei", "forecast_days": WX_DAYS})

    # 上一次的資料：天氣這次抓不到時沿用
    old = {}
    DD = os.path.join(ROOT, "docs", "data")
    os.makedirs(DD, exist_ok=True)
    for s in SPOTS:
        sid = s["id"]
        try:
            sp = json.load(open(os.path.join(DD, sid + ".json"), encoding="utf-8"))
        except Exception:
            continue
        if True:
            for D in sp.get("days", []):
                for hh, x in enumerate(D["h"]):
                    if x.get("temp") is not None:
                        old[(sid, D["date"], hh)] = x
                if D.get("sunrise"):
                    old[(sid, D["date"], "sun")] = (D["sunrise"], D["sunset"])
    result = {"updated": now.strftime("%Y-%m-%d %H:%M"), "spots": {}, "weather_ok": all(W)}
    for s, w, m in zip(SPOTS, W, M):
        if not w or "hourly" not in w:
            log(f"{s['name']}：這次沒有天氣資料，只放潮汐")
            w = {"hourly": {"time": []}, "daily": {}}
        H = w["hourly"]
        wi = {t: i for i, t in enumerate(H.get("time", []))}          # 天氣：時間 → 位置
        col = lambda k, i: None if i is None else (H.get(k) or [])[i] if i < len(H.get(k) or []) else None
        mh = (m or {}).get("hourly", {})
        mi = {t: i for i, t in enumerate(mh.get("time", []))}         # 浪、模型潮位：時間 → 位置
        mcol = lambda k, i: None if i is None else (mh.get(k) or [])[i] if i < len(mh.get(k) or []) else None
        dl = w.get("daily") or {}
        sun = {d: (dl.get("sunrise", [None] * 99)[k], dl.get("sunset", [None] * 99)[k]) for k, d in enumerate(dl.get("time", []))}

        src, extremes, station = "model", [], None
        keys = [t.strftime("%Y-%m-%dT%H:%M") for t in hours]
        tide = [None if mcol("sea_level_height_msl", mi.get(k)) is None else round(mcol("sea_level_height_msl", mi.get(k)) * 100, 1) for k in keys]
        if cwa_ok:
            station = match_location(s, locs)
            if station:
                ev = locs[station]["events"]
                tide = hourly_from_events(ev, hours)
                src = "cwa"
                extremes = [{"time": t.strftime("%Y-%m-%d %H:%M"), "kind": k, "cm": round(h)} for t, k, h in ev
                            if start <= t < start + timedelta(days=DAYS)]

        days = []
        for i, key in enumerate(keys):
            d = key[:10]
            if not days or days[-1]["date"] != d:
                sr, ss = sun.get(d, (None, None))
                days.append({"date": d, "sunrise": sr, "sunset": ss, "h": []})
            a, b = wi.get(key), mi.get(key)
            days[-1]["h"].append({
                "temp": col("temperature_2m", a), "rain": col("precipitation", a), "code": col("weather_code", a),
                "ws": col("wind_speed_10m", a), "wd": col("wind_direction_10m", a), "day": col("is_day", a),
                "wave": mcol("wave_height", b), "tide": tide[i]})
        # 潮汐預報沒涵蓋到的最後幾天就不顯示
        while days and all(x["tide"] is None for x in days[-1]["h"]) and all(x["temp"] is None for x in days[-1]["h"]):
            days.pop()
        reused = 0
        for D in days:
            if not D.get("sunrise") and (s["id"], D["date"], "sun") in old:
                D["sunrise"], D["sunset"] = old[(s["id"], D["date"], "sun")]
            for hh, x in enumerate(D["h"]):
                o = old.get((s["id"], D["date"], hh))
                if x["temp"] is None and o:
                    for k in ("temp", "rain", "code", "ws", "wd", "day", "wave"):
                        x[k] = o.get(k)
                    reused += 1
                elif x["wave"] is None and o:
                    x["wave"] = o.get("wave")
        if reused:
            log(f"{s['name']}：沿用上一次的天氣 {reused} 小時")
        for D in days:  # 去掉空欄位、潮高取整數，讓檔案小一點
            D["h"] = [{k: (round(v) if k == "tide" else v) for k, v in x.items() if v is not None} for x in D["h"]]
        result["spots"][s["id"]] = {"tide_source": src, "station": station, "extremes": extremes, "days": days}

        log(f"{s['name']}：潮汐來源 {src}{'（'+station+'）' if station else ''}")

    # 每個釣點一個檔案（手機只下載選到的那一點），另存一份總覽
    for sid, sp in result["spots"].items():
        json.dump(dict(sp, updated=result["updated"]), open(os.path.join(DD, sid + ".json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    if result["spots"]:
        json.dump({"updated": result["updated"], "weather_ok": result["weather_ok"], "count": len(result["spots"])},
                  open(os.path.join(DD, "index.json"), "w", encoding="utf-8"), ensure_ascii=False)
        old_all = os.path.join(ROOT, "docs", "data.json")
        if os.path.exists(old_all):
            os.remove(old_all)
    log(f"完成：{len(result['spots'])} 個釣點")


if __name__ == "__main__":
    os.makedirs(os.path.join(ROOT, "debug"), exist_ok=True)
    try:
        main()
    except Exception as e:
        import traceback
        log("程式錯誤：" + traceback.format_exc())
        raise
    finally:
        open(os.path.join(ROOT, "debug", "last_run.txt"), "w", encoding="utf-8").write("\n".join(LOG) + "\n")
