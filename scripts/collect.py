"""
미국 초소형 대장주 달력 - 매일 데이터 수집 및 분석

Massive(구 Polygon.io) 무료 플랜 기준 (분당 5회 호출 제한)
환경변수 MASSIVE_API_KEY 필요

사용법:
  python scripts/collect.py              # 최근 거래일 중 아직 처리 안 된 날 처리
  python scripts/collect.py 2026-12-03   # 특정 날짜 처리
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "docs" / "data" / "days.json"
CACHE_DIR = ROOT / ".cache"
VOL_CACHE = CACHE_DIR / "volume_history_adj.json"  # 분할 보정 데이터 (2026-12-05~)
REF_CACHE = CACHE_DIR / "ticker_reference.json"

# ---------------- 기준값 (프로젝트 문서와 동일) ----------------
CONFIG = {
    "price_min": 0.01,            # 주가 하한 ($) — 동전주 포함 (2026-12-04 사용자 결정, 이전 $0.5)
    "price_max": 20.0,            # 주가 상한 ($)
    "float_max": None,            # 유통주식수 상한 없음 (2026-12-04 사용자 결정, 이전 2,000만 주)
    "pre_volume_min": 1_000_000,  # 프리마켓 누적 거래량 (주)
    "pre_dollar_min": 5_000_000,  # 프리마켓 거래대금 ($)
    "rvol_min": 5.0,              # 평소(20일 평균) 대비 당일 거래량 배수
    "rvol_days": 20,
    "leaders": 3,                 # 상승률 1~3위
    "hold_pass_min": 120,         # 유지력 합격: 3위 안 2시간 이상
    "dip_pct": 0.10,              # 눌림 -10%
    "bounce_pct": 0.10,           # 반등 +10%
    "points_pass": 2,             # 먹을 포인트 2회 이상
    "max_gain_pass": 1.00,        # 최고 상승률 100% 이상
    "rabbit_drop": 0.50,          # 토끼: 고점 대비 -50% 이상 하락
    # 함정 (2026-12-05 사용자 정의: 가짜 돌파, 거래정지 뒤 급락, 장전 상승 후 본장 직후 밀림)
    "fake_break_pct": 0.03,       # 가짜 돌파: 그때까지 고점을 3% 이상 넘었다가
    "fake_drop_pct": 0.10,        #   10분 안에 새 고점 대비 -10% 이상 밀림
    "fake_window_min": 10,
    "halt_gap_min": 5,            # 거래정지 추정: 본장 중 분봉이 5분 이상 비어 있음
    "halt_drop_pct": 0.10,        # 정지 풀린 뒤 10분 안에 정지 직전 가격 대비 -10% 이상
    "open_fade_pct": 0.15,        # 장전 상승 후 본장 30분 안에 09:29 가격 대비 -15% 이상 밀림
    "rabbit_peak_by": (10, 0),    # 토끼: 고점이 본장 시작 30분 안(10:00 ET 전)에 나옴
    "rabbit_avg_days": 20,        # 배드: 최근 20거래일 평균 토끼 수보다 많으면
    "rabbit_min_days": 5,         # 배드 판정에 필요한 최소 기록 일수
    "leader_min_gain": 1.80,      # 대장: 장전 1~3위 중 최고 상승률 180% 이상
    "super_gain": 3.00,           # 슈퍼대장: 최고 상승률 300% 초과
    "ultra_gain": 10.00,          # 초슈퍼대장: 최고 상승률 1000% 이상
    "mad_spike": 0.30,            # 미친 토끼: 5분 안에 +30% 이상 급등
    "mad_spike_min": 5,
    "mad_crash_min": 15,          # 꼭대기 후 15분 안에
    "mad_crash_level": -0.05,     # 전일 종가 대비 -5% 이하로 곤두박질
    "candidate_gain_min": 0.20,   # 후보 1차 거름: 전일 종가 대비 20% 이상 오른 적 있음
    "candidate_limit": 25,        # 분봉 조회할 최대 후보 수 (호출 수 제한 때문)
    "allowed_types": {"CS", "ADRC", "ADRP", "ADRS"},  # 보통주와 ADR만
}

API_BASE = "https://api.polygon.io"  # Massive와 동일 API (api.massive.com 도 가능)
CALL_GAP = 12.5                      # 분당 5회 → 12초 간격
_last_call = 0.0


def api_get(path, params=None):
    """Massive API 호출 (호출 간격 자동 조절, 429 재시도)."""
    global _last_call
    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        sys.exit("MASSIVE_API_KEY 환경변수가 없습니다.")
    params = dict(params or {})
    params["apiKey"] = key
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(5):
        wait = CALL_GAP - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(30)
                continue
            if e.code in (403, 404):
                return {"status": "ERROR", "code": e.code, "results": []}
            if attempt == 4:
                raise
            time.sleep(10)
        except urllib.error.URLError:
            if attempt == 4:
                raise
            time.sleep(10)
    return {"results": []}


# ---------------- 저장소 ----------------
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    else:
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------- 종목 거르기 ----------------
def looks_like_excluded_symbol(t):
    """워런트·유닛·라이츠·우선주 등 티커 모양으로 1차 제외."""
    if not t.isalpha() or not t.isupper():
        return True  # 'ABC.WS', 'ABC.U', 'ABCpA' 같은 형태
    if len(t) == 5 and t[-1] in "WURQ":
        return True  # 나스닥 5글자 접미사 (W 워런트, U 유닛, R 라이츠, Q 파산)
    return False


def grouped_daily(d):
    """전 종목 일봉 1회 호출."""
    res = api_get(f"/v2/aggs/grouped/locale/us/market/stocks/{d.isoformat()}", {"adjusted": "true"})
    return {r["T"]: r for r in res.get("results") or []}


def prev_trading_day(d):
    x = d - timedelta(days=1)
    while x.weekday() >= 5:
        x -= timedelta(days=1)
    return x


def get_reference(ticker, refs):
    """종목 유형과 발행주식수 (30일 캐시)."""
    today = date.today().isoformat()
    c = refs.get(ticker)
    if c and (date.fromisoformat(today) - date.fromisoformat(c["fetched"])).days < 30:
        return c
    res = api_get(f"/v3/reference/tickers/{ticker}")
    r = res.get("results") or {}
    shares = r.get("share_class_shares_outstanding") or r.get("weighted_shares_outstanding")
    c = {"type": r.get("type"), "shares": shares, "name": r.get("name", ""), "fetched": today}
    refs[ticker] = c
    return c


def minute_bars(ticker, d_prev, d):
    """전일 장후 ~ 당일 장후까지 1분봉 (1회 호출)."""
    res = api_get(
        f"/v2/aggs/ticker/{ticker}/range/1/minute/{d_prev.isoformat()}/{d.isoformat()}",
        {"adjusted": "true", "sort": "asc", "limit": 50000},
    )
    bars = []
    for b in res.get("results") or []:
        t = datetime.fromtimestamp(b["t"] / 1000, ET)
        bars.append({"t": t, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b.get("v", 0)})
    return bars


# ---------------- 분석 ----------------
def session_windows(d_prev, d):
    ah_start = datetime(d_prev.year, d_prev.month, d_prev.day, 16, 0, tzinfo=ET)
    pre_start = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET)
    open_t = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)
    day_end = datetime(d.year, d.month, d.day, 20, 0, tzinfo=ET)
    return ah_start, pre_start, open_t, day_end


def count_points(bars, dip, bounce):
    """고점 대비 -dip 눌림 후 저점 대비 +bounce 반등 = 1회."""
    if not bars:
        return 0
    points = 0
    high = bars[0]["h"]
    low = None
    for b in bars:
        if low is None:
            high = max(high, b["h"])
            if b["l"] <= high * (1 - dip):
                low = b["l"]
        else:
            low = min(low, b["l"])
            if b["h"] >= low * (1 + bounce):
                points += 1
                high = b["h"]
                low = None
    return points


def rank_minutes(series, prev_close, start, end):
    """분마다 후보들의 상승률 순위를 계산 → 종목별 3위 안 머문 분 수."""
    # series: {ticker: [bars]} / 각 분의 마지막 가격으로 순위 (가격이 없으면 직전 가격 유지)
    idx = {t: 0 for t in series}
    last = {t: None for t in series}
    in_top = {t: 0 for t in series}
    m = start
    one = timedelta(minutes=1)
    while m < end:
        for t, bars in series.items():
            i = idx[t]
            while i < len(bars) and bars[i]["t"] <= m:
                last[t] = bars[i]["c"]
                i += 1
            idx[t] = i
        gains = [(last[t] / prev_close[t] - 1, t) for t in series if last[t] is not None]
        gains.sort(reverse=True)
        for _, t in gains[: CONFIG["leaders"]]:
            in_top[t] += 1
        m += one
    return in_top


def find_rabbits(series, prev_close, d):
    """급등 후 추가 상승 없이(고점이 10:00 ET 전) 고점 대비 -50% 이상 빠진 종목."""
    h, m = CONFIG["rabbit_peak_by"]
    peak_by = datetime(d.year, d.month, d.day, h, m, tzinfo=ET)
    pre_start = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET)
    out = []
    for t, bars in series.items():
        day = [b for b in bars if b["t"] >= pre_start]
        if not day:
            continue
        peak_i = max(range(len(day)), key=lambda i: day[i]["h"])
        peak = day[peak_i]
        if peak["t"] >= peak_by:
            continue
        after = day[peak_i + 1:]
        if not after:
            continue
        bot_i = min(range(len(after)), key=lambda i: after[i]["l"])
        bottom = after[bot_i]
        drop = 1 - bottom["l"] / peak["h"]
        if drop >= CONFIG["rabbit_drop"]:
            out.append({
                "ticker": t,
                "peak_gain": round((peak["h"] / prev_close[t] - 1) * 100, 1),
                "peak_time": peak["t"].strftime("%H:%M"),
                "drop": round(drop * 100, 1),
                "bottom_time": bottom["t"].strftime("%H:%M"),
            })
    out.sort(key=lambda r: -r["drop"])
    return out


def find_mad_rabbits(series, prev_close, d):
    """5분 안에 +30% 이상 급등 → 꼭대기 후 15분 안에 전일 종가 대비 -5% 이하로 추락."""
    pre_start = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET)
    spike_w = timedelta(minutes=CONFIG["mad_spike_min"])
    crash_w = timedelta(minutes=CONFIG["mad_crash_min"])
    out = []
    for t, bars in series.items():
        day = [b for b in bars if b["t"] >= pre_start]
        floor = prev_close[t] * (1 + CONFIG["mad_crash_level"])
        found = None
        lo = 0
        for i, b in enumerate(day):
            while day[lo]["t"] < b["t"] - spike_w:
                lo += 1
            window = day[lo:i + 1]
            j = min(range(len(window)), key=lambda k: window[k]["l"])
            start = window[j]
            if start["t"] >= b["t"] or b["h"] < start["l"] * (1 + CONFIG["mad_spike"]):
                continue
            for c in day[i + 1:]:
                if c["t"] > b["t"] + crash_w:
                    break
                if c["l"] <= floor:
                    found = {
                        "ticker": t,
                        "start_time": start["t"].strftime("%H:%M"),
                        "spike": round((b["h"] / start["l"] - 1) * 100, 1),
                        "top_time": b["t"].strftime("%H:%M"),
                        "top_gain": round((b["h"] / prev_close[t] - 1) * 100, 1),
                        "crash_time": c["t"].strftime("%H:%M"),
                        "crash_gain": round((c["l"] / prev_close[t] - 1) * 100, 1),
                        "minutes": int((c["t"] - b["t"]).total_seconds() // 60),
                    }
                    break
            if found:
                break
        if found:
            out.append(found)
    return out


def find_traps(bars, d, reg_price):
    """상승 유도 함정 포인트: 가짜 돌파 횟수, 거래정지 뒤 급락 횟수, 장전 상승 후 본장 직후 밀림."""
    pre_start = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET)
    open_t = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)
    close_t = datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET)
    day = [b for b in bars if b["t"] >= pre_start]
    fw = timedelta(minutes=CONFIG["fake_window_min"])
    # 1) 가짜 돌파
    fakes, times, run_high, last_fake = 0, [], None, None
    for i, b in enumerate(day):
        if run_high is None:
            run_high = b["h"]
            continue
        if b["h"] >= run_high * (1 + CONFIG["fake_break_pct"]):
            new_high = b["h"]
            if last_fake is None or b["t"] > last_fake:
                for c in day[i + 1:]:
                    if c["t"] > b["t"] + fw:
                        break
                    if c["l"] <= new_high * (1 - CONFIG["fake_drop_pct"]):
                        fakes += 1
                        times.append(b["t"].strftime("%H:%M"))
                        last_fake = c["t"]
                        break
        run_high = max(run_high, b["h"])
    # 2) 거래정지(분봉 공백) 뒤 급락
    halts, halt_dumps, halt_times = 0, 0, []
    gap = timedelta(minutes=CONFIG["halt_gap_min"])
    reg = [b for b in day if open_t <= b["t"] < close_t]
    for i in range(1, len(reg)):
        if reg[i]["t"] - reg[i - 1]["t"] >= gap:
            halts += 1
            before = reg[i - 1]["c"]
            for c in reg[i:]:
                if c["t"] > reg[i]["t"] + fw:
                    break
                if c["l"] <= before * (1 - CONFIG["halt_drop_pct"]):
                    halt_dumps += 1
                    halt_times.append(reg[i]["t"].strftime("%H:%M"))
                    break
    # 3) 장전 상승 후 본장 30분 안에 밀림
    first30 = [b for b in day if open_t <= b["t"] < open_t + timedelta(minutes=30)]
    open_low = min((b["l"] for b in first30), default=reg_price)
    open_fade = 1 - open_low / reg_price if reg_price else 0
    fade = open_fade >= CONFIG["open_fade_pct"]
    return {
        "fake_breaks": fakes, "fake_times": times[:8],
        "halts": halts, "halt_dumps": halt_dumps, "halt_times": halt_times[:8],
        "open_fade": round(open_fade * 100, 1), "open_fade_trap": fade,
        "trap_points": fakes + halt_dumps + int(fade),
    }


def mark_bad_days(day_list):
    """최근 평균보다 토끼가 많은 날 = 배드."""
    hist = []
    for day in day_list:
        if "rabbit_count" not in day:
            continue
        prior = hist[-CONFIG["rabbit_avg_days"]:]
        if len(prior) >= CONFIG["rabbit_min_days"]:
            avg = sum(prior) / len(prior)
            day["rabbit_avg"] = round(avg, 2)
            day["bad"] = day["rabbit_count"] > avg
        else:
            day["rabbit_avg"] = None
            day["bad"] = None
        hist.append(day["rabbit_count"])


def verdict(passes):
    if passes == 3:
        return "good"
    if passes >= 1:
        return "normal"
    return "bad"


def analyze_day(d, vol_hist, refs):
    d_prev = prev_trading_day(d)
    today = grouped_daily(d)
    if not today:
        # 데이터가 아직 안 올라온 것일 수 있음 → 2일 지나도 없으면 휴장으로 기록
        if (datetime.now(ET).date() - d).days < 2:
            return None
        return {"date": d.isoformat(), "status": "holiday"}
    prev = grouped_daily(d_prev)
    tries = 0
    while not prev and tries < 4:  # 전일이 휴장이면 더 앞으로
        d_prev = prev_trading_day(d_prev)
        prev = grouped_daily(d_prev)
        tries += 1

    # 거래량 기록 갱신 (평소 거래량 계산용, 저가주만 저장해서 용량 절약)
    vol_hist[d.isoformat()] = {t: int(r["v"]) for t, r in today.items() if r.get("c", 99) <= 40}
    for k in sorted(vol_hist)[: -CONFIG["rvol_days"] - 45]:
        del vol_hist[k]

    # 1차 후보: 일봉 기준
    cands = []
    for t, r in today.items():
        p = prev.get(t)
        if not p or looks_like_excluded_symbol(t):
            continue
        pc = p["c"]
        if not (CONFIG["price_min"] <= pc <= CONFIG["price_max"] * 1.5):
            continue
        if r.get("v", 0) < CONFIG["pre_volume_min"]:
            continue
        best = max(r["o"], r["h"]) / pc - 1
        if best >= CONFIG["candidate_gain_min"]:
            cands.append((best, t, pc, r))
    cands.sort(reverse=True)
    cands = cands[: CONFIG["candidate_limit"] * 2]

    # 2차: 종목 유형·발행주식수
    kept = []
    for best, t, pc, r in cands:
        ref = get_reference(t, refs)
        if ref.get("type") not in CONFIG["allowed_types"]:
            continue
        if CONFIG["float_max"] and ref.get("shares") and ref["shares"] > CONFIG["float_max"]:
            continue
        kept.append((best, t, pc, r, ref))
        if len(kept) >= CONFIG["candidate_limit"]:
            break

    if not kept:
        return {"date": d.isoformat(), "status": "no_leader", "leaders": [], "candidates": 0,
                "rabbits": [], "rabbit_count": 0, "rabbit_base": 0, "mad_rabbits": [], "mad_count": 0}

    ah_start, pre_start, open_t, day_end = session_windows(d_prev, d)

    series, prev_close, info = {}, {}, {}
    for best, t, pc, r, ref in kept:
        bars = [b for b in minute_bars(t, d_prev, d) if ah_start <= b["t"] < day_end]
        if not bars:
            continue
        series[t] = bars
        prev_close[t] = pc
        info[t] = (r, ref)

    rabbits = find_rabbits(series, prev_close, d)
    mads = find_mad_rabbits(series, prev_close, d)
    rabbit_info = {"rabbits": rabbits, "rabbit_count": len(rabbits), "rabbit_base": len(series),
                   "mad_rabbits": mads, "mad_count": len(mads)}

    # 대장 선정: 장 시작 직전(09:29) 상승률 순위 + 거래량 조건
    rows = []
    for t, bars in series.items():
        ext = [b for b in bars if b["t"] < open_t]
        if not ext:
            continue
        pre_vol = sum(b["v"] for b in ext)
        pre_dollar = sum(b["v"] * b["c"] for b in ext)
        day_bars = [b for b in bars if b["t"] >= pre_start]
        day_vol = sum(b["v"] for b in day_bars)
        day_dollar = sum(b["v"] * b["c"] for b in day_bars)
        reg_price = ext[-1]["c"]
        pre_gain = reg_price / prev_close[t] - 1
        past = [vol_hist[k].get(t) for k in sorted(vol_hist) if k < d.isoformat()]
        past = [v for v in past if v]
        avg_vol = sum(past) / len(past) if past else None
        day_vol = info[t][0].get("v", 0)
        rvol = day_vol / avg_vol if avg_vol else None
        rows.append({
            "ticker": t, "name": info[t][1].get("name", ""), "pre_gain": pre_gain,
            "reg_price": reg_price, "prev_close": prev_close[t], "pre_volume": pre_vol,
            "pre_dollar": pre_dollar, "day_volume": day_vol, "day_dollar": day_dollar, "rvol": rvol, "shares": info[t][1].get("shares"),
            "day_gain": max((b["h"] for b in bars if b["t"] >= pre_start), default=reg_price) / prev_close[t] - 1,
        })

    def qualifies(x, session):
        # session "pre": 장전 대장은 장후+장전 거래량·거래대금으로, "day": 장중 대장은 하루 전체 거래량·거래대금으로 판단
        if not (CONFIG["price_min"] <= x["reg_price"] <= CONFIG["price_max"]):
            return False
        vol, dollar = (x["pre_volume"], x["pre_dollar"]) if session == "pre" else (x["day_volume"], x["day_dollar"])
        if vol < CONFIG["pre_volume_min"] or dollar < CONFIG["pre_dollar_min"]:
            return False
        if x["rvol"] is not None and x["rvol"] < CONFIG["rvol_min"]:
            return False
        return True

    # 대장 = 장전 상승률 1~3위 + 그날 장중 최고 상승률 1~3위 (INV·GOVX처럼 본장에서 터진 종목 포함)
    pre_top = sorted([x for x in rows if qualifies(x, "pre") and x["pre_gain"] > 0], key=lambda x: x["pre_gain"], reverse=True)[: CONFIG["leaders"]]
    day_top = sorted([x for x in rows if qualifies(x, "day")], key=lambda x: x["day_gain"], reverse=True)[: CONFIG["leaders"]]
    leaders = []
    for x in pre_top + day_top:
        if x in leaders:
            continue
        x["source"] = ("장전+장중" if x in pre_top and x in day_top else "장전" if x in pre_top else "장중")
        leaders.append(x)
    if not leaders:
        return {"date": d.isoformat(), "status": "no_leader", "leaders": [], "candidates": len(rows), **rabbit_info}

    # 등록 후(09:30~20:00) 3위 안 유지 시간: 모든 후보 대상으로 분 단위 순위
    in_top = rank_minutes(series, prev_close, open_t, day_end)

    out = []
    for x in leaders:
        t = x["ticker"]
        day_bars = [b for b in series[t] if b["t"] >= pre_start]
        after_reg = [b for b in series[t] if b["t"] >= open_t]
        max_high = max(b["h"] for b in day_bars) if day_bars else x["reg_price"]
        max_gain = max_high / x["prev_close"] - 1
        points = count_points(after_reg, CONFIG["dip_pct"], CONFIG["bounce_pct"])
        traps = find_traps(series[t], d, x["reg_price"])
        hold = in_top.get(t, 0)
        passes = int(hold >= CONFIG["hold_pass_min"]) + int(points >= CONFIG["points_pass"]) \
            + int(max_gain >= CONFIG["max_gain_pass"])
        close = after_reg[-1]["c"] if after_reg else x["reg_price"]
        out.append({
            "ticker": t,
            "name": x["name"],
            "prev_close": round(x["prev_close"], 4),
            "reg_price": round(x["reg_price"], 4),
            "pre_gain": round(x["pre_gain"] * 100, 1),
            "pre_volume": int(x["pre_volume"]),
            "pre_dollar": int(x["pre_dollar"]),
            "rvol": round(x["rvol"], 1) if x["rvol"] else None,
            "shares": x["shares"],
            "hold_min": hold,
            "points": points,
            **traps,
            "max_gain": round(max_gain * 100, 1),
            "close_gain": round((close / x["prev_close"] - 1) * 100, 1),
            "passes": passes,
            "verdict": verdict(passes),
            "rabbit": any(r["ticker"] == t for r in rabbits),
            "source": x["source"],
            "mad": any(r["ticker"] == t for r in mads),
            "grade": "ultra" if max_gain >= CONFIG["ultra_gain"]
                     else "super" if max_gain > CONFIG["super_gain"]
                     else "leader" if max_gain >= CONFIG["leader_min_gain"] else "candidate",
        })

    graded = [r for r in out if r["grade"] != "candidate"]
    if not graded:
        return {"date": d.isoformat(), "status": "no_leader", "leaders": out, "candidates": len(rows),
                **rabbit_info, "super": False}
    best = max(graded, key=lambda r: (r["passes"], r["max_gain"]))
    return {
        "date": d.isoformat(),
        "status": "ok",
        "super": any(r["grade"] in ("super", "ultra") for r in graded),
        "ultra": any(r["grade"] == "ultra" for r in graded),
        "trap_points": sum(r["trap_points"] for r in graded),
        "verdict": best["verdict"],
        "best": best["ticker"],
        "leaders": out,
        "candidates": len(rows),
        **rabbit_info,
        "rvol_days_available": len([k for k in vol_hist if k < d.isoformat()]),
    }


def backfill_volume(vol_hist, before, days):
    """처음 실행 시 평소 거래량 계산용 과거 일봉 채우기."""
    d = before
    n = 0
    while len([k for k in vol_hist if k < before.isoformat()]) < days and n < days + 10:
        d = prev_trading_day(d)
        n += 1
        if d.isoformat() in vol_hist:
            continue
        g = grouped_daily(d)
        if g:
            vol_hist[d.isoformat()] = {t: int(r["v"]) for t, r in g.items() if r.get("c", 99) <= 40}
            print(f"  거래량 기록 채움: {d}")


def write_csv(days):
    """대장주 전체 기록 (엑셀·구글시트에서 열 수 있는 CSV)."""
    import csv
    csv_path = DATA_FILE.parent / "leaders.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["날짜", "순위", "종목", "회사명", "전일종가", "등록가(09:29)", "장전상승률%",
                    "최고상승률%", "종가상승률%", "3위안유지(분)", "먹을포인트(회)",
                    "장전거래량", "장전거래대금$", "평소대비배수", "발행주식수", "합격수", "판정", "그날판정", "토끼여부", "그날토끼수", "그날배드", "등급", "미친토끼여부", "그날미친토끼수", "출처", "가짜돌파", "거래정지", "정지후급락", "개장밀림%", "함정포인트"])
        names = {"good": "좋음", "normal": "보통", "bad": "나쁨"}
        for day in days["days"]:
            if day.get("status") not in ("ok", "no_leader") or not day.get("leaders"):
                continue
            for i, L in enumerate(day["leaders"], 1):
                w.writerow([day["date"], i, L["ticker"], L["name"], L["prev_close"], L["reg_price"],
                            L["pre_gain"], L["max_gain"], L["close_gain"], L["hold_min"], L["points"],
                            L["pre_volume"], L["pre_dollar"], L["rvol"], L["shares"], L["passes"],
                            names[L["verdict"]], names.get(day.get("verdict"), "대장없음"),
                            "토끼" if L.get("rabbit") else "", day.get("rabbit_count", ""),
                            {True: "배드", False: "", None: "기록부족"}.get(day.get("bad"), ""),
                            {"ultra": "초슈퍼대장", "super": "슈퍼대장", "leader": "대장", "candidate": "후보"}.get(L.get("grade"), ""),
                            "미친토끼" if L.get("mad") else "", day.get("mad_count", ""), L.get("source", "장전"),
                            L.get("fake_breaks", ""), L.get("halts", ""), L.get("halt_dumps", ""),
                            L.get("open_fade", ""), L.get("trap_points", "")])


def main():
    days = load_json(DATA_FILE, {"updated": None, "config": {}, "days": []})
    # 주말 기록은 제외 (잘못 넣은 날짜 정리)
    by_date = {x["date"]: x for x in days["days"] if date.fromisoformat(x["date"]).weekday() < 5}
    vol_hist = load_json(VOL_CACHE, {})
    refs = load_json(REF_CACHE, {})

    if len(sys.argv) > 1:
        targets = [date.fromisoformat(a) for a in sys.argv[1:] if date.fromisoformat(a).weekday() < 5]
    else:
        now = datetime.now(ET)
        last = now.date() if now.hour >= 20 else now.date() - timedelta(days=1)
        targets = []
        d = last
        for _ in range(7):  # 최근 일주일 중 빠진 날 처리
            if d.weekday() < 5 and d.isoformat() not in by_date:
                targets.append(d)
            d -= timedelta(days=1)
        targets.sort()

    if not targets:
        print("처리할 날짜가 없습니다.")
        return

    for d in targets:
        print(f"[{d}] 분석 시작")
        backfill_volume(vol_hist, d, CONFIG["rvol_days"])
        result = analyze_day(d, vol_hist, refs)
        if result is None:
            print(f"[{d}] 아직 데이터가 없어 다음 실행 때 다시 시도합니다.")
            continue
        by_date[d.isoformat()] = result
        print(f"[{d}] {result['status']} {result.get('verdict', '')} {result.get('best', '')}")
        save_json(VOL_CACHE, vol_hist, compact=True)
        save_json(REF_CACHE, refs, compact=True)

    cfg = {k: (sorted(v) if isinstance(v, set) else v) for k, v in CONFIG.items()}
    days["days"] = sorted(by_date.values(), key=lambda x: x["date"])
    mark_bad_days(days["days"])
    days["config"] = cfg
    days["updated"] = datetime.now(ET).isoformat(timespec="minutes")
    save_json(DATA_FILE, days)

    write_csv(days)

if __name__ == "__main__":
    main()
