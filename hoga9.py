"""⑨ 예측 기록 (호가함수_탐색식_9_v2.md). 주문 없음. 익일 결과·적중·누적은 읽지도 계산하지도 않음.
orderbook/raw_YYYYMMDD_close*.csv.gz -> orderbook/pred9.csv (날짜당 한 줄, 기존 줄은 절대 고치지 않음)
분배락 밤 제외는 채점 때 적용(여기서는 판단하지 않음)."""
import argparse
import csv
import datetime as dt
import glob
import gzip
import hashlib
import os
import sys
from fractions import Fraction

KST = dt.timezone(dt.timedelta(hours=9))
CODE = "069500"
START = dt.date(2027, 1, 4)
# 2026-12-25·31(월요일 판정 시험용) + 2027 KRX 평일 휴장일 16일. 임시휴장이 새로 지정되면 여기에 추가
HOLIDAYS = {dt.date(2026, 12, 25), dt.date(2026, 12, 31)} | {dt.date(2027, m, d) for m, d in [
    (1, 1), (2, 8), (2, 9), (3, 1), (5, 3), (5, 5), (5, 13), (7, 19), (8, 16),
    (9, 14), (9, 15), (9, 16), (10, 4), (10, 11), (12, 27), (12, 31)]}
COLS = ["date", "code", "next_day", "exclude", "max_gap_sec",
        "A_recv", "A_buy", "A_sell", "A_price", "A_qty", "A_F",
        "B_recv", "B_buy", "B_sell", "B_price", "B_qty", "B_F",
        "dF", "dP", "pred9a", "pred9b", "run_kst", "raw_files", "raw_sha256"]


def is_open(d):
    return d.weekday() < 5 and d not in HOLIDAYS


def next_open(d):
    d += dt.timedelta(days=1)
    while not is_open(d):
        d += dt.timedelta(days=1)
    return d


def raw_files(rawdir, d):
    return sorted(glob.glob(os.path.join(rawdir, f"raw_{d:%Y%m%d}_close*.csv.gz")))


def load(files, d):
    """KODEX 200 H0STASP0 중 15:20:00 이상 15:29:00 미만. 재시도로 파일이 여러 개면 합쳐 시간순."""
    out = []
    lo = dt.datetime.combine(d, dt.time(15, 20), KST)
    hi = dt.datetime.combine(d, dt.time(15, 29), KST)
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["tr_id"] != "H0STASP0":
                    continue
                p = r["payload"].split("^")
                if p[0] != CODE:
                    continue
                t = dt.datetime.fromisoformat(r["recv_kst"])
                if lo <= t < hi:
                    out.append({"t": t, "sell": int(p[43]), "buy": int(p[44]),
                                "price": int(p[47]), "qty": int(p[48])})
    out.sort(key=lambda x: x["t"])   # 같은 시각은 받은 순서 유지
    return out


def record(d, files, run_kst):
    nxt = next_open(d)
    row = dict.fromkeys(COLS, "")
    row.update(date=d.isoformat(), code=CODE, next_day=nxt.isoformat(), run_kst=run_kst,
               raw_files="|".join(os.path.basename(p) for p in files))
    why = ["월요일"] if nxt.weekday() == 0 else []
    if not files:
        row["exclude"] = ";".join(why + ["수집파일없음"])
        return row
    h = hashlib.sha256()
    for p in files:
        with open(p, "rb") as f:
            h.update(f.read())
    row["raw_sha256"] = h.hexdigest()
    rows = load(files, d)
    edges = ([dt.datetime.combine(d, dt.time(15, 20), KST)] + [x["t"] for x in rows]
             + [dt.datetime.combine(d, dt.time(15, 29), KST)])
    gap = max((b - a).total_seconds() for a, b in zip(edges, edges[1:]))
    row["max_gap_sec"] = f"{gap:.3f}"
    if gap >= 60:
        why.append("1분공백")
    valid = [x for x in rows if x["price"] > 0 and x["qty"] > 0]
    cut_a = dt.datetime.combine(d, dt.time(15, 25), KST)
    a_list = [x for x in valid if x["t"] < cut_a]
    picked = {"A": a_list[-1] if a_list else None, "B": valid[-1] if valid else None}
    f = {}
    for k, x in picked.items():
        if x is None:
            continue
        f[k] = Fraction(x["buy"] - x["sell"], x["qty"])   # 반올림 없는 분수
        row.update({f"{k}_recv": x["t"].isoformat(timespec="milliseconds"), f"{k}_buy": x["buy"],
                    f"{k}_sell": x["sell"], f"{k}_price": x["price"], f"{k}_qty": x["qty"],
                    f"{k}_F": repr(float(f[k]))})
    if len(f) == 2:
        dF = f["B"] - f["A"]
        dP = picked["B"]["price"] - picked["A"]["price"]
        row["dF"], row["dP"] = repr(float(dF)), dP
        row["pred9a"] = "상승" if dP > 0 else "하락"
        row["pred9b"] = "하락" if dP <= 0 and dF > 0 else "상승"
    else:
        why.append("값없음")
    row["exclude"] = ";".join(why)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="orderbook")
    ap.add_argument("--out", default="orderbook/pred9.csv")
    ap.add_argument("--start", help="시험용 YYYY-MM-DD (기본 2027-01-04)")
    ap.add_argument("--now", help="시험용 KST 시각 ISO")
    a = ap.parse_args()
    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=KST) if a.now else dt.datetime.now(KST)
    start = dt.date.fromisoformat(a.start) if a.start else START
    if start < START and os.path.abspath(a.out) == os.path.abspath("orderbook/pred9.csv"):
        sys.exit("검증 표본 파일에는 2027-01-04 이전을 쓰지 않음. --out 을 따로 지정")
    if now.year > 2027:
        sys.exit("휴장일 목록이 2027년까지임. HOLIDAYS를 추가해야 함")
    old = {}
    if os.path.exists(a.out):
        with open(a.out, encoding="utf-8", newline="") as f:
            old = {r["date"]: r for r in csv.DictReader(f)}
    new, d = [], start
    while d <= now.date():
        files = raw_files(a.raw, d)
        trading = is_open(d) if d >= START else bool(files)
        # 당일은 파일이 있고 15:31 이후일 때만 기록(부분 자료·빈 줄이 먼저 잠기는 것 방지)
        ready = d < now.date() or (bool(files) and now.time() >= dt.time(15, 31))   # 당일은 수집 창이 끝난 뒤에만
        if trading and ready:
            row = record(d, files, now.isoformat(timespec="seconds"))
            prev = old.get(d.isoformat())
            if prev is None:
                new.append(row)
                print("기록", {k: row[k] for k in ("date", "exclude", "dF", "dP", "pred9a", "pred9b")})
            elif prev["raw_sha256"] != row["raw_sha256"]:
                print(f"::warning::{d} 원자료가 기록 뒤 달라짐. 기존 줄은 그대로 둠")
        d += dt.timedelta(days=1)
    if new:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        head = not os.path.exists(a.out)
        with open(a.out, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLS)
            if head:
                w.writeheader()
            w.writerows(new)
    print(f"추가 {len(new)}줄, 기존 {len(old)}줄은 변경 없음")


if __name__ == "__main__":
    main()
