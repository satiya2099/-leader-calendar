"""
특정 종목이 특정 날짜에 왜 대장으로 잡히거나 빠졌는지 단계별로 점검

사용법: python scripts/diagnose.py INV 2026-12-03
"""

import sys
from datetime import date

import collect as c


def main():
    ticker = sys.argv[1].upper()
    d = date.fromisoformat(sys.argv[2])
    cfg = c.CONFIG
    d_prev = c.prev_trading_day(d)
    print(f"=== {ticker} {d} 점검 (전일 {d_prev}) ===")

    today = c.grouped_daily(d)
    prev = c.grouped_daily(d_prev)
    r, p = today.get(ticker), prev.get(ticker)
    if not r or not p:
        print(f"[X] 일봉 데이터 없음 (당일 {bool(r)}, 전일 {bool(p)})")
        return
    pc = p["c"]
    best = max(r["o"], r["h"]) / pc - 1
    print(f"일봉: 전일종가 ${pc} / 시가 ${r['o']} / 고가 ${r['h']} / 종가 ${r['c']} / 거래량 {int(r['v']):,}")
    print(f"일봉 기준 최고 상승률 {best * 100:.1f}%")

    checks = [
        ("티커 모양(워런트·유닛 등 아님)", not c.looks_like_excluded_symbol(ticker)),
        (f"전일종가 ${cfg['price_min']}~${cfg['price_max'] * 1.5}", cfg["price_min"] <= pc <= cfg["price_max"] * 1.5),
        (f"당일 거래량 {cfg['pre_volume_min']:,} 이상", r.get("v", 0) >= cfg["pre_volume_min"]),
        (f"최고 상승률 {cfg['candidate_gain_min'] * 100:.0f}% 이상", best >= cfg["candidate_gain_min"]),
    ]
    for name, ok in checks:
        print(f"  [{'O' if ok else 'X'}] 1차 후보: {name}")

    # 1차 후보 순위
    cands = []
    for t, x in today.items():
        q = prev.get(t)
        if not q or c.looks_like_excluded_symbol(t):
            continue
        if not (cfg["price_min"] <= q["c"] <= cfg["price_max"] * 1.5) or x.get("v", 0) < cfg["pre_volume_min"]:
            continue
        b = max(x["o"], x["h"]) / q["c"] - 1
        if b >= cfg["candidate_gain_min"]:
            cands.append((b, t))
    cands.sort(reverse=True)
    rank = next((i + 1 for i, (_, t) in enumerate(cands) if t == ticker), None)
    print(f"  1차 후보 {len(cands)}개 중 순위: {rank} (상위 {cfg['candidate_limit'] * 2}개까지 다음 단계로)")
    print("  1차 후보 상위 10:", ", ".join(f"{t} {b * 100:.0f}%" for b, t in cands[:10]))

    ref = c.get_reference(ticker, {})
    print(f"종목정보: 유형 {ref.get('type')} / 발행주식 {ref.get('shares')} / {ref.get('name')}")
    print(f"  [{'O' if ref.get('type') in cfg['allowed_types'] else 'X'}] 종목 유형 {sorted(cfg['allowed_types'])}")

    ah_start, pre_start, open_t, day_end = c.session_windows(d_prev, d)
    bars = [b for b in c.minute_bars(ticker, d_prev, d) if ah_start <= b["t"] < day_end]
    ext = [b for b in bars if b["t"] < open_t]
    if not ext:
        print("[X] 장후·장전 분봉 없음")
        return
    pre_vol = sum(b["v"] for b in ext)
    pre_dollar = sum(b["v"] * b["c"] for b in ext)
    reg = ext[-1]["c"]
    day = [b for b in bars if b["t"] >= pre_start]
    hi = max(b["h"] for b in day)
    print(f"장후+장전: 등록가(09:29) ${reg} / 장전 상승률 {(reg / pc - 1) * 100:.1f}% / 거래량 {pre_vol:,.0f} / 거래대금 ${pre_dollar:,.0f}")
    print(f"분봉 기준 장중 최고가 ${hi} → 최고 상승률 {(hi / pc - 1) * 100:.1f}%")
    print(f"  [{'O' if cfg['price_min'] <= reg <= cfg['price_max'] else 'X'}] 등록가 ${cfg['price_min']}~${cfg['price_max']}")
    print(f"  [{'O' if pre_vol >= cfg['pre_volume_min'] else 'X'}] 장전 거래량 {cfg['pre_volume_min']:,} 이상")
    print(f"  [{'O' if pre_dollar >= cfg['pre_dollar_min'] else 'X'}] 장전 거래대금 ${cfg['pre_dollar_min']:,} 이상")
    dv = sum(b["v"] for b in day); dd = sum(b["v"] * b["c"] for b in day)
    print(f"하루 전체: 거래량 {dv:,.0f} / 거래대금 ${dd:,.0f}")
    print(f"  [{'O' if dv >= cfg['pre_volume_min'] and dd >= cfg['pre_dollar_min'] else 'X'}] 장중 대장용 거래량·거래대금 (하루 전체 기준)")
    print("  (평소 대비 거래량 5배 조건과 장전 1~3위 순위는 그날 다른 후보와 비교해야 해서 본 분석 결과로 확인)")


if __name__ == "__main__":
    main()
