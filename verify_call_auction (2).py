"""④ 과거 분봉 검사 (한 번만 수동 실행, 읽기 전용, 주문 없음, 결과는 로그에만).

x = 당일 종가(15:30 동시호가) / 15:19 1분봉 종가 - 1   ← ④의 대용값. 15:30 값이라 주문 전에는 알 수 없음(거르기 전용)
y = 다음 거래일 시가 / 당일 종가 - 1 - 0.006%
예측: x > 0 → 상승, x <= 0 → 하락

판정 (실행 전 고정, KODEX 200): 아래 둘 다면 '관계 있음', 아니면 '관계 없음'
  1) Fisher 단측(순열검정과 같음) p <= 0.05
  2) x > 0 밤만 산 누적 > 매일 산 누적
대상 밤: 매수일 2025-12-01 ~ 2026-12-21 중 분봉이 있는 밤 (④를 고를 때 본 12-22 이후는 제외)
제외: 다음 거래일이 월요일 / KODEX 200 분배락 밤(가정: 1·4·7·10·12월 마지막 거래일의 전 거래일 시가에 파는 밤)
      / (일봉 종가 ÷ 분봉 15:30) 배율이 앞뒤 5밤 중 2밤 이상과 0.05% 안에서 같지 않은 밤
참고: KIS 분봉은 분배금을 반영한 수정주가, 일봉은 원주가(FID_ORG_ADJ_PRC=1). x는 같은 날 분봉끼리, y는 일봉끼리 나눠 배율 영향 없음.
"""
import os
import sys
import time
import datetime as dt
from math import comb

import requests

BASE = "https://openapi.koreainvestment.com:9443"
P_MIN, TR_MIN = "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230"
P_DAY, TR_DAY = "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100"
TICKERS = {"069500": "KODEX 200", "105190": "ACE 200"}
FIRST_BUY, LAST_BUY = "20251201", "20261221"
DAY_FROM, DAY_TO = "20251101", "20261223"
COST = 0.00006
TOL = 0.0005   # 배율(일봉/분봉)이 주변 밤과 같다고 보는 허용 오차
S = requests.Session()


def token(key, sec):
    for k in range(4):
        try:
            r = S.post(f"{BASE}/oauth2/tokenP", json={"grant_type": "client_credentials", "appkey": key, "appsecret": sec}, timeout=30)
            if r.status_code == 200 and r.json().get("access_token"):
                return r.json()["access_token"]
            print(f"토큰 실패 HTTP {r.status_code}")
        except Exception as e:
            print(f"토큰 오류 {type(e).__name__}")
        if k < 3:
            time.sleep(65)
    raise SystemExit("KIS 토큰 최종 실패")


def make_get(key, sec, tok):
    def get(path, tr, params):
        h = {"content-type": "application/json", "authorization": f"Bearer {tok}", "appkey": key, "appsecret": sec,
             "tr_id": tr, "custtype": "P"}
        last = None
        for k in range(6):
            time.sleep(0.2)
            try:
                r = S.get(BASE + path, headers=h, params=params, timeout=30)
                j = r.json()
            except Exception as e:
                last = type(e).__name__
                time.sleep(1 + k)
                continue
            if r.status_code == 200 and j.get("rt_cd") == "0":
                return j.get("output2") or []
            last = f"HTTP {r.status_code} {j.get('msg_cd')}"
            time.sleep(1 + k)
        raise SystemExit(f"KIS 조회 실패: {last}")   # 조용히 건너뛰지 않음
    return get


def daily(get, code):
    """{날짜: (시가, 종가)} 원주가. 한 번에 최대 100행이라 끝 날짜를 당겨 가며 받음."""
    out, end = {}, DAY_TO
    while True:
        rows = get(P_DAY, TR_DAY, {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": DAY_FROM,
                                   "FID_INPUT_DATE_2": end, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "1"})
        new = [x for x in rows if x.get("stck_bsop_date") and x["stck_bsop_date"] not in out]
        if not new:
            return out
        for x in new:
            out[x["stck_bsop_date"]] = (float(x["stck_oprc"]), float(x["stck_clpr"]))
        first = min(out)
        if first <= DAY_FROM:
            return out
        end = (dt.datetime.strptime(first, "%Y%m%d") - dt.timedelta(days=1)).strftime("%Y%m%d")


def minute(get, code, ds):
    """(15:19 가격, 15:30 가격). 없으면 None."""
    rows = get(P_MIN, TR_MIN, {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": "153500",
                               "FID_INPUT_DATE_1": ds, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": "N"})
    b = {x["stck_cntg_hour"]: float(x["stck_prpr"]) for x in rows
         if x.get("stck_bsop_date") == ds and x.get("stck_cntg_hour")}
    pre = [h for h in b if "151000" <= h < "152000"]
    end = [h for h in b if "153000" <= h <= "153459"]
    if not pre or not end:
        return None
    return b[max(pre)], b[max(end)]


def ex_sell_days(days):
    """분배락(가정) 날짜: 1·4·7·10·12월의 뒤에서 두 번째 거래일. 다음 달 자료가 있거나 12월이면 30일까지 있는 달만."""
    months = {}
    for d in days:
        months.setdefault(d[:6], []).append(d)
    return {sorted(v)[-2] for m, v in months.items() if m[4:] in ("01", "04", "07", "10", "12") and len(v) > 1 and m < DAY_TO[:6]}


def fisher(tp, P, U, n):
    return sum(comb(U, i) * comb(n - U, P - i) for i in range(tp, min(P, U) + 1) if 0 <= P - i <= n - U) / comb(n, P)


def stats(rows):
    """rows: [(x, y)]"""
    n = len(rows)
    P = sum(x > 0 for x, _ in rows)
    U = sum(y > 0 for _, y in rows)
    tp = sum(x > 0 and y > 0 for x, y in rows)
    hit = sum((x > 0) == (y > 0) for x, y in rows)
    cum_all, cum_f = 1.0, 1.0
    for x, y in rows:
        cum_all *= 1 + y
        if x > 0:
            cum_f *= 1 + y
    p = fisher(tp, P, U, n) if n else 1.0
    return dict(n=n, P=P, U=U, tp=tp, hit=hit, p=p, cum_all=cum_all - 1, cum_f=cum_f - 1)


def run(get):
    day = {c: daily(get, c) for c in TICKERS}
    days = sorted(day["069500"])
    if not days or days[0] > "20251110" or days[-1] < "20261222":
        raise SystemExit(f"일봉 범위 부족: {days[:1]} ~ {days[-1:]}")
    ex = ex_sell_days(days)
    print(f"일봉 {days[0]}~{days[-1]} {len(days)}일 · 분배락(가정) 날짜 {sorted(ex)}")
    rows = {c: [] for c in TICKERS}
    skip = dict(monday=0, ex=0, no_min=0, mismatch=0)
    used, cand = [], []
    for d, nx in zip(days, days[1:]):
        if not FIRST_BUY <= d <= LAST_BUY:
            continue
        if dt.datetime.strptime(nx, "%Y%m%d").weekday() == 0:
            skip["monday"] += 1
            continue
        if nx in ex:
            skip["ex"] += 1
            continue
        got, ratio, why = {}, {}, None
        for c in TICKERS:
            m = minute(get, c, d) if d in day[c] and nx in day[c] else None
            if m is None:
                why = "no_min"
                break
            got[c] = (m[1] / m[0] - 1, day[c][nx][0] / day[c][d][1] - 1 - COST)
            ratio[c] = day[c][d][1] / m[1]   # 일봉 원주가 / 분봉 수정주가
        if why:           # 두 ETF 모두 있는 밤만 씀(같은 조건)
            skip[why] += 1
            continue
        cand.append((d, got, ratio))
    bad = set()
    for c in TICKERS:
        r = [q[2][c] for q in cand]
        for i in range(len(r)):
            near = r[max(0, i - 5):i] + r[i + 1:i + 6]
            if sum(abs(v / r[i] - 1) <= TOL for v in near) < 2:
                bad.add(i)
            elif i and abs(r[i] / r[i - 1] - 1) > TOL:
                print(f"  배율 변화 {TICKERS[c]}: {cand[i - 1][0]} {r[i - 1]:.4f} → {cand[i][0]} {r[i]:.4f}")
    for i, (d, got, ratio) in enumerate(cand):
        if i in bad:
            skip["mismatch"] += 1
            print(f"  제외(배율 이상): {d} " + " ".join(f"{TICKERS[c]} {ratio[c]:.4f}" for c in TICKERS))
            continue
        for c in TICKERS:
            rows[c].append(got[c])
        used.append(d)
    print(f"사용 밤 {len(used)} ({used[:1]} ~ {used[-1:]}) · 제외: 월요일 {skip['monday']}, 분배락 {skip['ex']}, "
          f"분봉 없음 {skip['no_min']}, 종가 불일치 {skip['mismatch']}")
    for d, a, b in zip(used, rows["069500"], rows["105190"]):
        if abs(a[1] - b[1]) > 0.007:
            print(f"  확인 필요: {d} 매수 밤 KODEX {a[1]:+.2%} / ACE {b[1]:+.2%}")
    if len(used) < 100:
        raise SystemExit("사용 밤 100 미만 → 판정하지 않음")
    res = {c: stats(rows[c]) for c in TICKERS}
    for c, s in res.items():
        print(f"\n[{TICKERS[c]}] {s['n']}밤 · 적중 {s['hit']} ({s['hit'] / s['n']:.1%}) · 실제 상승 {s['U']} ({s['U'] / s['n']:.1%})"
              f"\n  x>0 {s['P']}밤 중 상승 {s['tp']} · p={s['p']:.4f}"
              f"\n  누적: 매일 {s['cum_all']:+.2%} · x>0 밤만 {s['cum_f']:+.2%}")
    k = res["069500"]
    ok = k["p"] <= 0.05 and k["cum_f"] > k["cum_all"]
    print(f"\n판정(KODEX 200): {'관계 있음' if ok else '관계 없음'}  (ACE 200은 참고)")
    return res, ok


if __name__ == "__main__":
    key, sec = os.environ.get("KIS_APP_KEY"), os.environ.get("KIS_APP_SECRET")
    if not key or not sec:
        sys.exit("KIS 비밀값 없음")
    run(make_get(key, sec, token(key, sec)))
