# 台灣釣況潮汐

手機隨時打開看的釣況網頁：選釣點，看 7 天的潮汐曲線、逐時適釣星星、天氣、風、浪與月齡，以及當月可釣魚種。

- 網頁：`docs/index.html`（GitHub Pages 從 `main` 的 `/docs` 發布）
- 釣點與魚種：`docs/spots.json`（可直接修改，`cwa` 欄位是對應的氣象署潮汐預報鄉鎮）
- 資料：GitHub Actions 每 3 小時執行 `fishing.py`，產生 `docs/data.json`
  - 潮汐：中央氣象署潮汐預報 F-A0021-001（需在 Settings → Secrets → Actions 設定 `CWA_KEY`）
  - 天氣、風、浪：Open-Meteo
- 手動更新：Actions →「更新釣況資料」→ Run workflow

適釣星星依潮水流動快慢、日出日落前後、風速與浪高計算，僅供參考。出發前請注意浪況與禁止垂釣區。
