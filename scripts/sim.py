"""
공백기 시뮬레이터 데이터 만들기

매일 실행:
  1) 어제 저녁에 뽑아둔 '재료 종목'이 실제로 얼마나 움직였는지 채점용 결과 저장
  2) 다음 거래일에 볼 '재료 종목' 후보 만들기
     - Massive 뉴스 (무료 플랜에서 막히면 건너뜀)
     - SEC EDGAR 최신 8-K 공시 (무료, 키 필요 없음)
     - 제목·내용 키워드로 임상·FDA / 공시·실적 / 뉴스 재료 / 주의(증자·병합) 분류

결과: docs/data/sim.json
실제 돈과 무관한 연습용 데이터예요.
"""

import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET_XML
from datetime import date, datetime, timedelta
from pathlib import Path

import collect as c

ROOT = Path(__file__).resolve().parent.parent
SIM_FILE = ROOT / "docs" / "data" / "sim.json"
CIK_CACHE = c.CACHE_DIR / "sec_company_tickers.json"
UA = "LeaderCalendar satiya2099@users.noreply.github.com"

CATS = [
    ("주의", r"\b(offering|registered direct|private placement|reverse (stock )?split|warrants? exercise|dilut|delist|going concern|ATM program)\b"),
    ("임상·FDA", r"\b(FDA|PDUFA|phase\s?(1|2|3|i{1,3})(/\d)?\b|topline|top-line|clinical (trial|data|study|results|hold)|IND\b|NDA\b|BLA\b|biosimilar|orphan drug|fast track|breakthrough therapy|EMA approval|CHMP)"),
    ("공시·실적", r"(financial results|quarter(ly)? results|\bQ[1-4]\b.*(results|earnings|revenue)|\brevenue\b|\bearnings\b|\bguidance\b|net income|record sales)"),
]
# 시장 보고서·요약 기사처럼 특정 종목 재료가 아닌 글은 건너뜀
SKIP = r"(market (to reach|size|share|report)|CAGR|since last earnings report|stocks? to (buy|watch)|top \d+|movers|premarket|transcript|prediction|which stock|better buy|investors? (of|who)|class action|lawsuit|securities fraud|stock notification|investigation|shareholder alert|\?|^(why|how|here|is|can|should|what|only)\b)"
# 회사가 직접 낸 보도자료 형태만 (발표·보고·수령·체결 등)
PRESS = r"\b(announces?|reports?|receives?|granted|enters?|signs?|wins?|awarded|launches?|completes?|initiates?|doses?|achieves?|secures?|expands?|unveils?|regains?|approves?|clears?)\b"
WIRES = r"(globenewswire|pr newswire|business ?wire|accesswire|newsfile|accesswire|benzinga)"
MAX_ITEMS = 40


def classify(text):
    for name, pat in CATS:
        if re.search(pat, text, re.I):
            return name
    return "뉴스 재료"


def http_get(url, accept="application/json"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def next_weekday(d):
    x = d + timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x


def latest_trading_day():
    """미 동부 기준으로 데이터가 올라온 가장 최근 거래일."""
    d = datetime.now(c.ET).date()
    for _ in range(7):
        if d.weekday() < 5:
            g = c.grouped_daily(d)
            if g:
                return d, g
        d -= timedelta(days=1)
    return None, {}


def is_noise(title):
    return re.search(SKIP, title, re.I) is not None


def massive_news(since_iso):
    try:
        res = c.api_get("/v2/reference/news", {"published_utc.gte": since_iso, "order": "desc", "limit": 1000, "sort": "published_utc"})
    except Exception as e:
        print("  뉴스 조회 실패:", e)
        return []
    if res.get("status") == "ERROR":
        print("  뉴스: 무료 플랜에서 막힘 또는 오류", res.get("code"))
        return []
    out = []
    for n in res.get("results") or []:
        title = n.get("title", "")
        tickers = n.get("tickers") or []
        pub = ((n.get("publisher") or {}).get("name") or "")
        if is_noise(title) or len(tickers) > 3:
            continue
        if not (re.search(WIRES, pub, re.I) or re.search(PRESS, title, re.I)):
            continue
        text = title  # 분류는 제목 기준 (본문은 너무 넓게 걸림)
        for t in tickers:
            out.append({"ticker": t, "source": "뉴스", "title": n.get("title", "")[:180],
                        "url": n.get("article_url", ""), "time": n.get("published_utc", ""), "text": text})
    print(f"  뉴스 {len(out)}건")
    return out


def sec_ticker_map():
    m = c.load_json(CIK_CACHE, {})
    if m and (date.today() - date.fromisoformat(m.get("_fetched", "2000-01-01"))).days < 7:
        return m
    try:
        raw = json.loads(http_get("https://www.sec.gov/files/company_tickers.json"))
        m = {str(v["cik_str"]): v["ticker"].upper() for v in raw.values()}
        m["_fetched"] = date.today().isoformat()
        c.save_json(CIK_CACHE, m, compact=True)
    except Exception as e:
        print("  SEC 종목표 실패:", e)
    return m


def sec_8k():
    cik2t = sec_ticker_map()
    if not cik2t:
        return []
    out = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for start in (0, 100):
        try:
            xml = http_get("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
                           f"&start={start}&count=100&output=atom", accept="application/atom+xml")
            root = ET_XML.fromstring(xml)
        except Exception as e:
            print("  SEC 8-K 실패:", e)
            break
        for e in root.findall("a:entry", ns):
            title = (e.findtext("a:title", "", ns) or "")
            m = re.search(r"\((\d{6,10})\)", title)
            if not m:
                continue
            t = cik2t.get(str(int(m.group(1))))
            if not t:
                continue
            summ = re.sub("<[^>]+>", " ", e.findtext("a:summary", "", ns) or "")
            items = re.findall(r"Item\s+(\d\.\d\d)", summ)
            link = e.find("a:link", ns)
            label = {"2.02": "실적 발표", "1.01": "중요 계약", "8.01": "기타 중요 사항", "7.01": "공정 공시",
                     "3.01": "상장 유지 관련", "5.07": "주총 결과", "3.02": "주식 발행"}
            names = ", ".join(label.get(i, i) for i in items) or "8-K"
            text = f"{title} {summ}"
            if "2.02" in items:
                text += " results"
            if "3.02" in items or "3.01" in items:
                text += " offering"
            out.append({"ticker": t, "source": "SEC 8-K", "title": f"8-K: {names}",
                        "url": link.get("href") if link is not None else "", "time": e.findtext("a:updated", "", ns), "text": text})
    print(f"  SEC 8-K {len(out)}건")
    return out


def main():
    sim = c.load_json(SIM_FILE, {"updated": None, "candidates": {}, "results": {}})
    D, today = latest_trading_day()
    if not D:
        print("거래일 데이터가 아직 없어요.")
        return
    # 1) 채점용 결과: 장이 끝났는데 아직 결과가 없는 후보 날짜들 (최근 5개)
    pending = [k for k in sorted(sim["candidates"]) if k <= D.isoformat() and k not in sim["results"]][-5:]
    for k in pending:
        kd = date.fromisoformat(k)
        g = today if kd == D else c.grouped_daily(kd)
        if not g:
            sim["results"][k] = {}  # 휴장
            continue
        p = c.grouped_daily(c.prev_trading_day(kd))
        res = {}
        for x in sim["candidates"][k]:
            t = x["ticker"]
            r, q = g.get(t), p.get(t)
            if r and q and q.get("c"):
                res[t] = {"max": round((r["h"] / q["c"] - 1) * 100, 1), "close": round((r["c"] / q["c"] - 1) * 100, 1),
                          "volume": int(r.get("v", 0))}
        sim["results"][k] = res
        print(f"[{k}] 후보 {len(sim['candidates'][k])}개 중 {len(res)}개 결과 저장")

    # 2) 아직 장이 열리지 않은 다음 거래일 후보 (미 동부 9시 이후면 다음 날)
    now = datetime.now(c.ET)
    T = now.date() if (now.weekday() < 5 and now.hour < 9) else next_weekday(now.date())
    since = datetime(D.year, D.month, D.day, 4, 0, tzinfo=c.ET).astimezone().isoformat(timespec="seconds")
    raw = massive_news(since) + sec_8k()
    items = {}
    for x in raw:
        t = x["ticker"].upper()
        r = today.get(t)
        if not r or not (c.CONFIG["price_min"] <= r["c"] <= c.CONFIG["price_max"]) or c.looks_like_excluded_symbol(t):
            continue
        cat = classify(x["text"])
        cur = items.get(t)
        if cat == "주의" and cur is not None:
            cur["warn"] = True
            continue
        prio = {"임상·FDA": 0, "공시·실적": 1, "뉴스 재료": 2, "주의": 3}
        if cur is None or prio[cat] < prio[cur["category"]]:
            items[t] = {"ticker": t, "category": cat, "title": x["title"], "url": x["url"], "source": x["source"],
                        "time": x["time"], "last_close": r["c"], "last_change": round((r["c"] / r["o"] - 1) * 100, 1) if r.get("o") else None,
                        "volume": int(r.get("v", 0)), "warn": cat == "주의" or bool(cur and cur.get("warn"))}
    order = {"임상·FDA": 0, "공시·실적": 1, "뉴스 재료": 2, "주의": 3}
    old = {x["ticker"]: x for x in sim["candidates"].get(T.isoformat(), [])}
    for t, x in items.items():
        old.setdefault(t, x)
    # 근거별로 고르게: 분류마다 거래량 많은 순 최대 15개
    cand = []
    for cat in order:
        grp = sorted([x for x in old.values() if x["category"] == cat], key=lambda x: -x["volume"])
        cand += grp[:15]
    cand = cand[:MAX_ITEMS + 5]
    sim["candidates"][T.isoformat()] = cand
    print(f"[{T}] 재료 후보 {len(cand)}개")

    for k in ("candidates", "results"):
        for old in sorted(sim[k])[:-60]:
            del sim[k][old]
    sim["updated"] = datetime.now(c.ET).isoformat(timespec="minutes")
    c.save_json(SIM_FILE, sim)


if __name__ == "__main__":
    main()
