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
TRIP_DURATIONS = [4, 6]  # 4 = 5日4夜, 6 = 7日6夜
CURRENCY = "HKD"
MAX_RETRIES = 5  # 總嘗試次數設為 5 次（首次查詢 + 最多 4 次重試）

# --- 缺失比例改善參數 (2026-12-11 QA: 12-07 曾缺 20%，目標 5%) ---
# 每次查詢之間隨機等 3-5 秒（原 1.5-2.5 秒），減低被 Google throttle 的機會
INTER_QUERY_SLEEP = (3.0, 5.0)
# 完場補查：跑完 320 個組合後，等 10 分鐘再查空咗的組合；
# 仲有空就再等 15 分鐘查多次。被擋窗口通常只維持幾分鐘，
# 即時重試（1 分鐘內）全部死喺同一個窗口，隔一段時間再查先救得返。
SWEEP_WAITS = [600, 900]
# 缺失比例目標：去程完全冇數據的組合 / 320
MISSING_TARGET = 0.05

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
    - 最多嘗試 5 次，每次重試用指數退避冷卻 (約 6s -> 12s -> 24s -> 48s，
      另加 0-5 秒隨機 jitter，上限 120 秒），並執行重新載入。
      原版冷卻最長只得 15 秒，5 次重試全部喺 1 分鐘內完成，
      撞正 Google 擋幾分鐘的窗口就全軍覆沒。
    - 向下捲動直至卡片數量不再增加，確保懶載入 (Lazy-load) 的航班卡片
      全部渲染出來（原版只碌兩次固定距離，凌晨班等較後的卡片可能未出現）。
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

      # 漸進增加頁面渲染等待時間（首次等 4.5 秒，重試時逐次加長）
      render_wait = 3.0 + (attempt * 1.5)
      time.sleep(render_wait)

      # 分段向下捲動直至卡片數量穩定（最多 8 次），確保懶載入的航班卡片全部渲染
      prev_count = -1
      stable_rounds = 0
      for _ in range(8):
        page.mouse.wheel(0, 1200)
        time.sleep(1.0)
        try:
          count = page.locator("li.pIav2d").count()
        except Exception:
          count = prev_count
        if count == prev_count:
          stable_rounds += 1
          if stable_rounds >= 2:
            break
        else:
          stable_rounds = 0
        prev_count = count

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

      # 若抓到 0 筆且尚未達重試上限，執行指數退避冷卻等待後重試
      if attempt < max_retries:
        cooldown = min(120, 6 * (2 ** (attempt - 1))) + random.uniform(0, 5)
        print(
            f"    [空結果重試 {attempt}/{max_retries - 1}] 頁面未顯示航班，冷卻"
            f" {cooldown:.0f} 秒後重新載入..."
        )
        time.sleep(cooldown)

    except Exception as e:
      if attempt < max_retries:
        cooldown = min(120, 6 * (2 ** (attempt - 1))) + random.uniform(0, 5)
        print(
            f"    [異常重試 {attempt}/{max_retries - 1}] {e}，冷卻 {cooldown:.0f}"
            " 秒後重新載入..."
        )
        time.sleep(cooldown)

  return []


# ==============================================================================
# 3. 核心擷取流程
# ==============================================================================

def build_work_items():
  """建立 320 個來回組合，並以 scrape_date 做 seed 洗勻次序。

  原版按目的地順序跑（NRT 做晒先做 HND……），一個被擋窗口
  就成個目的地一日冇晒（12-05 NRT 缺 27/64、12-06 HND 缺 41/64、
  12-07 CTS 缺 33/64）。洗勻之後，一個窗口只會零散影響各目的地，
  再配合完場補查，缺失比例先壓得低。用 scrape_date 做 seed，
  同一日重跑的次序一致，方便除錯。
  """
  items = [
      (dest, days, duration)
      for dest in DESTINATIONS
      for days in LEAD_DAYS
      for duration in TRIP_DURATIONS
  ]
  random.Random(scrape_date).shuffle(items)
  return items


def scrape_combo(page, dest, days, duration, inbound_cache, inbound_empty):
  """查一個來回組合，回傳 lake record。

  即使去程或回程查唔到，都回傳一個有齊 meta、但對應 raw list 為空的
  record（原版例外時直接跳過，令缺失組合喺 lake 完全冇痕跡）。
  只有發生例外先會在 record 加上 "error"，方便之後對數。
  """
  dep_dt = now_hkt + timedelta(days=days)
  dep_date_str = dep_dt.strftime("%Y-%m-%d")
  ret_dt = dep_dt + timedelta(days=duration)
  ret_date_str = ret_dt.strftime("%Y-%m-%d")
  route_label = f"{ORIGIN}<->{dest} ({dep_date_str} ~ {ret_date_str})"

  out_flights = []
  in_flights = []
  error = None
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

    time.sleep(random.uniform(*INTER_QUERY_SLEEP))

    # 2. 單程回程查詢（快取有效結果；空結果都記低，同一 run 唔好重複 hammer 同一個回程日）
    cache_key = (dest, ret_date_str)
    if cache_key in inbound_cache:
      in_flights = inbound_cache[cache_key]
      cache_tag = "(快取命中)"
    elif cache_key in inbound_empty:
      in_flights = []
      cache_tag = "(空結果快取命中)"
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
      else:
        inbound_empty.add(cache_key)
      cache_tag = "(新抓取)"
      time.sleep(random.uniform(*INTER_QUERY_SLEEP))

    min_p = (
        min(f["price"] for f in out_flights) if out_flights else "N/A"
    )
    print(
        f"成功: {route_label} | 去:{len(out_flights)}班,"
        f" 回:{len(in_flights)}班 {cache_tag} (最低來回價: HK${min_p})"
    )
  except Exception as e:
    error = str(e)
    print(f"[警告] {route_label} 擷取失敗: {e}")
    time.sleep(4)

  record = {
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
  }
  if error:
    record["error"] = error
  return record


def merge_records(old, new):
  """補查合併：新舊 record 各取非空的一邊，永不丟失已有數據。"""
  merged = dict(old)
  if new.get("outbound_raw"):
    merged["outbound_raw"] = new["outbound_raw"]
  if new.get("inbound_raw"):
    merged["inbound_raw"] = new["inbound_raw"]
  merged.pop("error", None)
  return merged


print(
    f"=== [Step 1] 啟動高耐受版 Playwright 擷取 (最多 {MAX_RETRIES} 次嘗試) ==="
)

lake_records = {}  # key: (destination, departure_date, return_date) -> record
inbound_cache = {}
inbound_empty = set()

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

  # --- 第一輪：320 個組合 ---
  for dest, days, duration in build_work_items():
    record = scrape_combo(page, dest, days, duration, inbound_cache, inbound_empty)
    key = (
        record["meta"]["destination"],
        record["meta"]["departure_date"],
        record["meta"]["return_date"],
    )
    lake_records[key] = record

  # --- 完場補查：重查去程或回程未齊的組合 ---
  # 即時重試救唔到被擋窗口（窗口通常維持幾分鐘），隔 10 / 15 分鐘
  # 再查先有效。最多兩輪，目標缺失比例 <= 5%。
  for sweep_no, wait_secs in enumerate(SWEEP_WAITS, start=1):
    failed_keys = [
        key
        for key, rec in lake_records.items()
        if not rec.get("outbound_raw") or not rec.get("inbound_raw")
    ]
    if not failed_keys:
      print(f"=== [補查] 全部 320 個組合齊晒，唔使補查 ===")
      break
    print(
        f"=== [補查第 {sweep_no} 輪] {len(failed_keys)} 個組合未齊，"
        f"等 {wait_secs // 60} 分鐘後重查 ==="
    )
    time.sleep(wait_secs)
    recovered = 0
    for dest, dep_date_str, ret_date_str in failed_keys:
      # 清除呢個回程日的快取（包括空結果快取），等補查真係再查一次
      inbound_cache.pop((dest, ret_date_str), None)
      inbound_empty.discard((dest, ret_date_str))
      dep_date = datetime.strptime(dep_date_str, "%Y-%m-%d").date()
      ret_date = datetime.strptime(ret_date_str, "%Y-%m-%d").date()
      days = (dep_date - now_hkt.date()).days
      duration = (ret_date - dep_date).days
      new_record = scrape_combo(
          page, dest, days, duration, inbound_cache, inbound_empty
      )
      old_record = lake_records[(dest, dep_date_str, ret_date_str)]
      merged = merge_records(old_record, new_record)
      if merged != old_record:
        recovered += 1
      lake_records[(dest, dep_date_str, ret_date_str)] = merged
    print(f"=== [補查第 {sweep_no} 輪] 救返 {recovered}/{len(failed_keys)} 個組合 ===")

  browser.close()

lake_records_list = sorted(
    lake_records.values(),
    key=lambda r: (
        r["meta"]["destination"],
        r["meta"]["departure_date"],
        r["meta"]["return_date"],
    ),
)
total_flights_found = sum(
    len(r.get("outbound_raw") or []) + len(r.get("inbound_raw") or [])
    for r in lake_records_list
)

# ==============================================================================
# 4. 缺失比例閘門 + 防呆寫入 Data Lake
# ==============================================================================

missing_out = [
    {
        "destination": r["meta"]["destination"],
        "departure_date": r["meta"]["departure_date"],
        "return_date": r["meta"]["return_date"],
        "days_left": r["meta"]["days_left"],
        "trip_duration_days": r["meta"]["trip_duration_days"],
    }
    for r in lake_records_list
    if not r.get("outbound_raw")
]
missing_in = [
    {
        "destination": r["meta"]["destination"],
        "departure_date": r["meta"]["departure_date"],
        "return_date": r["meta"]["return_date"],
        "days_left": r["meta"]["days_left"],
        "trip_duration_days": r["meta"]["trip_duration_days"],
    }
    for r in lake_records_list
    if not r.get("inbound_raw")
]
missing_ratio = len(missing_out) / len(lake_records_list) if lake_records_list else 1.0
print(
    f"\n[缺失比例] 去程缺失 {len(missing_out)}/{len(lake_records_list)} "
    f"= {missing_ratio:.1%}（目標 <= {MISSING_TARGET:.0%}），"
    f"回程缺失 {len(missing_in)}/{len(lake_records_list)}"
)
if missing_ratio > MISSING_TARGET:
  print(
      f"[警告] 缺失比例 {missing_ratio:.1%} 高過 {MISSING_TARGET:.0%} 目標，"
      "請檢查 GitHub Actions 記錄或考慮再加一輪補查。"
  )

LAKE_DIR.mkdir(parents=True, exist_ok=True)
lake_path = LAKE_DIR / f"{scrape_date}_roundtrip.json"

if total_flights_found > 0:
  with open(lake_path, "w", encoding="utf-8") as f:
    json.dump(lake_records_list, f, ensure_ascii=False, indent=2)
  print(
      f"\n[Data Lake] 寫入成功！共 {total_flights_found} 筆航班快照已儲存至"
      f" {lake_path}"
  )
else:
  print(
      "\n[Data Lake] 警告：本次擷取結果為 0 筆，為保護歷史數據，不覆蓋既有檔案。"
  )

# 缺失清單無論如何都寫入，方便之後對數（workflow 會一併 commit data/）。
# 0 隻結果嗰日更加要留底，唔可以因為 total_flights_found == 0 就冇咗份清單。
missing_path = LAKE_DIR / f"{scrape_date}_missing.json"
with open(missing_path, "w", encoding="utf-8") as f:
  json.dump(
      {
          "scrape_date": scrape_date,
          "total_combos": len(lake_records_list),
          "missing_outbound_count": len(missing_out),
          "missing_outbound_ratio": round(missing_ratio, 4),
          "missing_inbound_count": len(missing_in),
          "missing_outbound": missing_out,
          "missing_inbound": missing_in,
      },
      f,
      ensure_ascii=False,
      indent=2,
  )
print(f"[Data Lake] 缺失清單已儲存至 {missing_path}")
