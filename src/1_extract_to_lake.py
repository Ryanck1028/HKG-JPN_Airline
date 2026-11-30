from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import re
import time
from urllib.parse import urlencode
from playwright.sync_api import sync_playwright

# ==============================================================================
# 1. 路徑與專案參數設定區 (Paths & Configuration)
# ==============================================================================
PROJECT_ROOT = Path(__file__).resolve().parent.parent
LAKE_DIR = PROJECT_ROOT / "data" / "lake"

ORIGIN = "HKG"
DESTINATIONS = ["NRT", "HND", "KIX", "CTS", "FUK"]
LEAD_DAYS = sorted(
    list(range(3, 15)) + list(range(15, 45, 3)) + list(range(45, 91, 5))
)
TRIP_DURATIONS =  [4,6]# 4 = 5日4夜, 6 = 7日6夜
CURRENCY = "HKD"
MAX_RETRIES = 5  # 總嘗試次數設為 5 次（首次查詢 + 最多 4 次重試）

HKT = timezone(timedelta(hours=8))
now_hkt = datetime.now(HKT)
scrape_date = now_hkt.strftime("%Y-%m-%d")

BASE_FLIGHTS_URL = "https://google.com" + "/travel/flights"


# ==============================================================================
# 2. 強化版 Playwright 頁面解析器（5次漸進重試 + 自動重刷 + 防 Cookie 遮擋）
# ==============================================================================
def handle_consent_banner(page):
  """自動處理 Google 隱私權／Cookie 同意視窗，避免遮擋航班列表"""
  try:
    for btn_text in ["Accept all", "Reject all", "全部接受", "全部拒絕"]:
      btn = page.get_by_role("button", name=btn_text).first
      if btn.is_visible(timeout=1000):
        btn.click()
        time.sleep(1.5)
        break
  except Exception:
    pass


def scrape_google_flights_page(page, url: str, max_retries: int = MAX_RETRIES):
  """
    強化版抓取器：
    - 最多嘗試 5 次，每次重試都會漸進拉長冷卻時間 (5s -> 8s -> 12s -> 16s) 並執行重新載入。
    - 同時支援 li.pIav2d 與通用 role='listitem' 選擇器，確保抓齊綠色最低價與一般航班。
    """
  for attempt in range(1, max_retries + 1):
    try:
      if attempt == 1:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
      else:
        # 重試時先重新導向並強制重新整理頁面，清除卡住的前端狀態
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.reload(wait_until="domcontentloaded", timeout=45000)

      handle_consent_banner(page)

      # 漸進增加頁面渲染等待時間（首次等 3.5 秒，重試時逐次加長）
      render_wait = 3.0 + (attempt * 1.0)
      time.sleep(render_wait)

      # 分兩段向下捲動，確保懶載入 (Lazy-load) 的航班卡片全部渲染出來
      page.mouse.wheel(0, 800)
      time.sleep(1.0)
      page.mouse.wheel(0, 1200)
      time.sleep(1.0)

      # 優先抓取 li.pIav2d，若無則退回抓取包含 HK$ 的列表項目
      cards = page.locator("li.pIav2d").all()
      if not cards:
        cards = [
            c
            for c in page.locator("div[role='listitem'], li").all()
            if "HK$" in c.inner_text()
        ]

      flights_data = []
      for card in cards:
        text = card.inner_text()
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if not lines:
          continue

        price_match = re.search(r"HK\$\s?([\d,]+)", text)
        if not price_match:
          continue
        price_val = float(price_match.group(1).replace(",", ""))

        dur_match = re.search(r"(\d+)\s?hr(?:\s?(\d+)\s?min)?", text)
        if dur_match:
          hrs = int(dur_match.group(1))
          mins = int(dur_match.group(2)) if dur_match.group(2) else 0
          duration_mins = hrs * 60 + mins
        else:
          duration_mins = 0

        if "Nonstop" in text:
          stops = 0
        else:
          stop_match = re.search(r"(\d+)\s?stop", text)
          stops = int(stop_match.group(1)) if stop_match else 0

        flights_data.append({
            "price": price_val,
            "duration_mins": duration_mins,
            "stops": stops,
            "raw_card_lines": lines,
        })

      # 若成功抓到有效航班資料，立刻回傳
      if len(flights_data) > 0:
        return flights_data

      # 若抓到 0 筆且尚未達重試上限，執行漸進式冷卻等待後重試
      if attempt < max_retries:
        cooldown = 3 + (attempt * 3)  # 第1次等6秒, 第2次等9秒, 第3次等12秒, 第4次等15秒
        print(
            f"    [空結果重試 {attempt}/{max_retries - 1}] 頁面未顯示航班，冷卻"
            f" {cooldown} 秒後重新載入..."
        )
        time.sleep(cooldown)

    except Exception as e:
      if attempt < max_retries:
        cooldown = 3 + (attempt * 3)
        print(
            f"    [異常重試 {attempt}/{max_retries - 1}] {e}，冷卻 {cooldown}"
            " 秒後重新載入..."
        )
        time.sleep(cooldown)

  return []


# ==============================================================================
# 3. 核心擷取流程
# ==============================================================================
lake_records = []
total_flights_found = 0
inbound_cache = {}

print(
    f"=== [Step 1] 啟動高耐受版 Playwright 擷取 (最多 {MAX_RETRIES} 次嘗試) ==="
)

with sync_playwright() as p:
  browser = p.chromium.launch(
      headless=True, args=["--disable-blink-features=AutomationControlled"]
  )
  context = browser.new_context(
      locale="en-US",
      timezone_id="Asia/Hong_Kong",
      viewport={"width": 1280, "height": 900},
      user_agent=(
          "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
          " (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
      ),
  )
  page = context.new_page()

  for dest in DESTINATIONS:
    for days in LEAD_DAYS:
      dep_dt = now_hkt + timedelta(days=days)
      dep_date_str = dep_dt.strftime("%Y-%m-%d")

      for duration in TRIP_DURATIONS:
        ret_dt = dep_dt + timedelta(days=duration)
        ret_date_str = ret_dt.strftime("%Y-%m-%d")
        route_label = f"{ORIGIN}<->{dest} ({dep_date_str} ~ {ret_date_str})"

        try:
          # 1. 去程來回查詢
          out_params = urlencode({
              "q": (
                  f"Flights to {dest} from {ORIGIN} on {dep_date_str} through"
                  f" {ret_date_str}"
              ),
              "curr": CURRENCY,
              "hl": "en",
          })
          out_url = f"{BASE_FLIGHTS_URL}?{out_params}"
          out_flights = scrape_google_flights_page(page, out_url)

          time.sleep(random.uniform(1.5, 2.5))

          # 2. 單程回程查詢（僅快取 > 0 筆的有效結果）
          cache_key = (dest, ret_date_str)
          if cache_key in inbound_cache:
            in_flights = inbound_cache[cache_key]
            cache_tag = "(快取命中)"
          else:
            in_params = urlencode({
                "q": f"Flights to {ORIGIN} from {dest} on {ret_date_str} oneway",
                "curr": CURRENCY,
                "hl": "en",
            })
            in_url = f"{BASE_FLIGHTS_URL}?{in_params}"
            in_flights = scrape_google_flights_page(page, in_url)
            if len(in_flights) > 0:
              inbound_cache[cache_key] = in_flights
            cache_tag = "(新抓取)"
            time.sleep(random.uniform(1.5, 2.5))

          total_flights_found += len(out_flights) + len(in_flights)

          lake_records.append({
              "meta": {
                  "scrape_date": scrape_date,
                  "scrape_timestamp": now_hkt.isoformat(),
                  "origin": ORIGIN,
                  "destination": dest,
                  "departure_date": dep_date_str,
                  "return_date": ret_date_str,
                  "days_left": days,
                  "trip_duration_days": duration,
                  "currency_requested": CURRENCY,
              },
              "outbound_raw": out_flights,
              "inbound_raw": in_flights,
          })

          min_p = (
              min(f["price"] for f in out_flights) if out_flights else "N/A"
          )
          print(
              f"成功: {route_label} | 去:{len(out_flights)}班,"
              f" 回:{len(in_flights)}班 {cache_tag} (最低來回價: HK${min_p})"
          )

        except Exception as e:
          print(f"[警告] {route_label} 擷取失敗: {e}")
          time.sleep(4)

  browser.close()

# ==============================================================================
# 4. 防呆寫入 Data Lake
# ==============================================================================
LAKE_DIR.mkdir(parents=True, exist_ok=True)
lake_path = LAKE_DIR / f"{scrape_date}_roundtrip.json"

if total_flights_found > 0:
  with open(lake_path, "w", encoding="utf-8") as f:
    json.dump(lake_records, f, ensure_ascii=False, indent=2)
  print(
      f"\n[Data Lake] 寫入成功！共 {total_flights_found} 筆航班快照已儲存至"
      f" {lake_path}"
  )
else:
  print(
      "\n[Data Lake] 警告：本次擷取結果為 0 筆，為保護歷史數據，不覆蓋既有檔案。"
  )
