from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import os
import random
import subprocess
import re
import time
import base64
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
# Incremental checkpoint (2026-12-18: runs #34/#35/#36 hit GitHub's 6-hour
# job limit in Extract and lost the whole day because results were only
# written at the very end). Persist partial results to disk periodically so
# the workflow's always() Transform/commit steps can land whatever completed
# before a timeout. Checkpoint every N combos or X seconds, whichever first.
CHECKPOINT_EVERY_COMBOS = 20
CHECKPOINT_EVERY_SECS = 600
# Self time-budget: stop scraping gracefully well before GitHub's 360-min
# job cap so Transform/commit steps still run with partial data, instead
# of the whole job being cancelled. Default 320 min from script start.
MAX_RUNTIME_SECS = int(os.environ.get("EXTRACT_MAX_RUNTIME_SECS", 320 * 60))
START_MONOTONIC = time.monotonic()


def _budget_exceeded():
  return time.monotonic() - START_MONOTONIC >= MAX_RUNTIME_SECS


def _checkpoint_git_commit():
  """In GitHub Actions, commit+push checkpointed lake files immediately.

  This is the literal incremental commit: even if the job is later
  cancelled at the 360-min cap, already-pushed partial data survives.
  No-op outside Actions. Failures are logged, never fatal.
  """
  if os.environ.get("GITHUB_ACTIONS") != "true":
    return
  branch = os.environ.get("GITHUB_REF_NAME", "main")
  try:
    subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], check=False)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=False)
    subprocess.run(["git", "add", "data/lake/"], check=False)
    diff = subprocess.run(["git", "diff", "--staged", "--quiet"])
    if diff.returncode == 0:
      return
    subprocess.run(
        ["git", "commit", "-m", f"data: checkpoint partial lake ({scrape_date})"],
        check=False,
    )
    push = subprocess.run(
        ["git", "push", "origin", f"HEAD:{branch}"],
        capture_output=True, text=True,
    )
    if push.returncode != 0:
      print(f"[checkpoint] git push 失敗（唔致命，完場 commit 會再試）: {push.stderr.strip()[:300]}")
    else:
      print("[checkpoint] 部分數據已 commit + push。")
  except Exception as e:
    print(f"[checkpoint] git commit 例外（唔致命）: {e}")

HKT = timezone(timedelta(hours=8))
now_hkt = datetime.now(HKT)
scrape_date = now_hkt.strftime("%Y-%m-%d")

BASE_FLIGHTS_URL = "https://www.google.com/travel/flights/search"


# --- Google Flights tfs URL (2026-12-20) ---
# The old natural-language ?q=Flights+to+... URL now lands on the Google
# Flights homepage without executing the search (verified locally: 0 cards,
# homepage title/body). The real search URL carries the query as a
# base64 protobuf in the `tfs` parameter. Encoded by hand here (pure
# stdlib, no new dependency); verified byte-identical to fast-flights
# output for HKG<->NRT round-trip and one-way queries.
def _varint(n):
  out = b""
  while True:
    b = n & 0x7F
    n >>= 7
    if n:
      out += bytes([b | 0x80])
    else:
      return out + bytes([b])


def _pb_field(num, payload):
  """Length-delimited protobuf field."""
  return _varint((num << 3) | 2) + _varint(len(payload)) + payload


def _pb_airport(code):
  return _pb_field(2, code.encode())


def _pb_segment(date, frm, to):
  return (
      _pb_field(2, date.encode())
      + _pb_field(13, _pb_airport(frm))
      + _pb_field(14, _pb_airport(to))
  )


def flights_search_url(segments, trip_type):
  """segments: [(date, from, to), ...]; trip_type 1=round-trip, 2=one-way."""
  body = b"".join(_pb_field(3, _pb_segment(*seg)) for seg in segments)
  body += _pb_field(8, b"\x01")  # 1 adult passenger
  body += _varint((9 << 3) | 0) + _varint(1)  # seat: economy
  body += _varint((19 << 3) | 0) + _varint(trip_type)
  tfs = base64.urlsafe_b64encode(body).decode()
  return f"{BASE_FLIGHTS_URL}?tfs={tfs}&hl=en&curr={CURRENCY}"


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
    - 主要用 li.pIav2d；fallback 只接受同時有 HK$ 價錢、出發/到達時間
      同飛行時長嘅 listitem，避免首頁「熱門目的地」卡被當成航班結果。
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

      # 優先抓取 li.pIav2d。Fallback 必須同時有價錢、時間同飛行時長：
      # 2026-12-20 實測舊 fallback 會喺首頁撈到「熱門目的地」卡
      # （例如 Hong Kong | Singapore | Nonstop | from HK$2,101），
      # 嗰啲冇時間/時長，唔可以當航班結果落地。
      cards = page.locator("li.pIav2d").all()
      if not cards:
        cards = []
        for c in page.locator("div[role='listitem'], li").all():
          text = c.inner_text()
          if (
              "HK$" in text
              and re.search(r"\d{1,2}:\d{2}\s?[AP]M", text)
              and re.search(r"\d+\s?hr", text)
          ):
            cards.append(c)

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
    out_url = flights_search_url(
        [(dep_date_str, ORIGIN, dest), (ret_date_str, dest, ORIGIN)],
        trip_type=1,
    )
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
      in_url = flights_search_url(
          [(ret_date_str, dest, ORIGIN)], trip_type=2
      )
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



def _atomic_write_json(path, payload):
  """Write JSON via a temp file + rename so a kill mid-write cannot
  leave a truncated lake/manifest file behind."""
  tmp_path = path.with_suffix(path.suffix + ".tmp")
  with open(tmp_path, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
  tmp_path.replace(path)


def _existing_nonempty_outbound_count(lake_path):
  """Non-empty outbound combos in an existing same-day lake file (0 if none)."""
  try:
    with open(lake_path, encoding="utf-8") as f:
      existing = json.load(f)
    return sum(1 for r in existing if r.get("outbound_raw"))
  except Exception:
    return 0


def persist_results(lake_records, all_work_items, complete):
  """Write lake + missing manifest for whatever has completed so far.

  - Lake file holds attempted records only.
  - Manifest total_combos is always the full day (320); combos not yet
    attempted count as missing (outbound and inbound), so a partial day
    is reported honestly instead of looking complete.
  - "complete" is False for checkpoints, True only after the final sweep.
    The workflow guard only skips a rerun when the manifest is complete
    (or a legacy manifest without the field), so a partial day can still
    be re-run to completion.
  - Overwrite protection: never replace an existing same-day lake file
    that has MORE non-empty outbound combos than this write (e.g. a
    partial rerun must not clobber a good complete day), and never write
    a zero-flight lake file.
  Returns True if files were written.
  """
  LAKE_DIR.mkdir(parents=True, exist_ok=True)
  lake_path = LAKE_DIR / f"{scrape_date}_roundtrip.json"
  # Partial manifests use a different filename so the PR #2 guard (which
  # skips when _roundtrip + _missing both exist) does not block a same-day
  # rerun from completing a partial day. Only a complete run writes
  # _missing.json.
  missing_path = LAKE_DIR / (
      f"{scrape_date}_missing.json" if complete
      else f"{scrape_date}_missing_partial.json"
  )

  records_list = sorted(
      lake_records.values(),
      key=lambda r: (
          r["meta"]["destination"],
          r["meta"]["departure_date"],
          r["meta"]["return_date"],
      ),
  )
  attempted_keys = set(lake_records.keys())
  total_combos = len(all_work_items)

  def _missing_entry(dest, dep, ret, days, duration):
    return {
        "destination": dest,
        "departure_date": dep,
        "return_date": ret,
        "days_left": days,
        "trip_duration_days": duration,
    }

  missing_out, missing_in = [], []
  for dest, days, duration in all_work_items:
    dep = (now_hkt + timedelta(days=days)).strftime("%Y-%m-%d")
    ret = (now_hkt + timedelta(days=days + duration)).strftime("%Y-%m-%d")
    rec = lake_records.get((dest, dep, ret))
    if rec is None or not rec.get("outbound_raw"):
      missing_out.append(_missing_entry(dest, dep, ret, days, duration))
    if rec is None or not rec.get("inbound_raw"):
      missing_in.append(_missing_entry(dest, dep, ret, days, duration))

  total_flights = sum(
      len(r.get("outbound_raw") or []) + len(r.get("inbound_raw") or [])
      for r in records_list
  )
  nonempty_out = sum(1 for r in records_list if r.get("outbound_raw"))
  existing_nonempty = _existing_nonempty_outbound_count(lake_path)
  if existing_nonempty > nonempty_out:
    print(
        f"[checkpoint] 既有同日 lake 已有 {existing_nonempty} 個有數據組合，"
        f"多過今次 {nonempty_out} 個，唔覆蓋（保護較好嘅數據）。"
    )
    return False

  if total_flights > 0:
    _atomic_write_json(lake_path, records_list)
  else:
    print("[checkpoint] 暫時 0 筆航班，唔寫 lake 檔（保護歷史數據）。")

  missing_ratio = len(missing_out) / total_combos if total_combos else 1.0
  _atomic_write_json(missing_path, {
      "scrape_date": scrape_date,
      "complete": complete,
      "attempted_combos": len(attempted_keys),
      "total_combos": total_combos,
      "missing_outbound_count": len(missing_out),
      "missing_outbound_ratio": round(missing_ratio, 4),
      "missing_inbound_count": len(missing_in),
      "missing_outbound": missing_out,
      "missing_inbound": missing_in,
  })
  print(
      f"[checkpoint] 已寫入部分結果：已嘗試 {len(attempted_keys)}/{total_combos} "
      f"組合，去程缺失 {len(missing_out)}/{total_combos} = {missing_ratio:.1%}，"
      f"complete={complete}"
  )
  if complete:
    partial_path = LAKE_DIR / f"{scrape_date}_missing_partial.json"
    if partial_path.exists():
      partial_path.unlink()
  _checkpoint_git_commit()
  return True


print(
    f"=== [Step 1] 啟動高耐受版 Playwright 擷取 (最多 {MAX_RETRIES} 次嘗試) ==="
)

lake_records = {}  # key: (destination, departure_date, return_date) -> record
inbound_cache = {}
inbound_empty = set()

with sync_playwright() as p:
  # channel="chromium" 用完整版 Chromium 嘅新 headless 模式，唔用預設
  # headless shell：2026-12-20 本地實測 Google 認得出 headless shell，
  # 只俾返首頁（0 卡）；channel="chromium" headless 同 headed 一樣
  # 正常出結果（44 卡，約 22 秒完成一個組合）。
  browser = p.chromium.launch(
      channel="chromium",
      headless=True,
      args=["--disable-blink-features=AutomationControlled"],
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
  all_work_items = build_work_items()
  last_checkpoint = time.monotonic()
  for done_count, (dest, days, duration) in enumerate(all_work_items, start=1):
    if _budget_exceeded():
      print(f"=== [時間預算] 已跑 {MAX_RUNTIME_SECS // 60} 分鐘，停低保住部分數據（{len(lake_records)}/320 已嘗試）===")
      break
    record = scrape_combo(page, dest, days, duration, inbound_cache, inbound_empty)
    key = (
        record["meta"]["destination"],
        record["meta"]["departure_date"],
        record["meta"]["return_date"],
    )
    lake_records[key] = record
    if (
        done_count % CHECKPOINT_EVERY_COMBOS == 0
        or time.monotonic() - last_checkpoint >= CHECKPOINT_EVERY_SECS
    ):
      persist_results(lake_records, all_work_items, complete=False)
      last_checkpoint = time.monotonic()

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
    if _budget_exceeded():
      print("=== [時間預算] 已超時，跳過補查，保住部分數據 ===")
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
    persist_results(lake_records, all_work_items, complete=False)

  browser.close()

# Final write: complete=True. persist_results keeps the zero-result and
# don't-clobber-better-data protections and always writes the manifest.
persist_results(lake_records, all_work_items, complete=len(lake_records) >= len(all_work_items))
