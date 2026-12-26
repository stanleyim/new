"""
orderbook_collect.py — KODEX 200·ACE 200의 KIS 실시간 호가(H0STASP0)·예상체결(H0STANC0)을
종가 단일가(15:20~15:30, mode=close) 구간에 받아 원자료 그대로 저장.
읽기 전용(주문 없음). 저장: orderbook/raw_YYYYMMDD_{mode}.csv.gz, orderbook/run_log.csv

저장 열: recv_kst(받은 시각, KST), tr_id, n_fields, payload(KIS 원문 '^' 구분, 첫 필드=종목코드)
필드 해석은 저장 뒤에 한다(수집 중에는 원문만 저장 → 필드 순서를 잘못 알아도 자료는 안 잃음).
중간 저장: 60초마다 지금까지 받은 전부를 파일에 덮어씀 → 도중에 끊겨도 그때까지의 자료는 남음.
종료 신호(SIGTERM/SIGINT, Actions 취소·제한 시간)를 받으면 수집을 멈추고 저장·기록 후 종료.
실행: cron-job.org가 workflow_dispatch로 호출(close: 15:15 KST). 창 시작 전이면 기다림(최대 20분), 창이 지났으면 수집 안 하고 종료.
"""
import asyncio
import csv
import gzip
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
import websockets

KST = timezone(timedelta(hours=9))
BASE = "https://openapi.koreainvestment.com:9443"
WS_URL = "ws://ops.koreainvestment.com:21000"
WINDOWS = {"close": ("15:19:30", "15:31:00")}
MAX_WAIT_SEC = 20 * 60
CHECKPOINT_SEC = 60
OUT = "orderbook"
STOP = {"flag": False}


def log(*a):
    print(*a, flush=True)


def now():
    return datetime.now(KST)


def at(day, hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=KST)


def get_approval(key, sec, tries=5):
    """접속키 발급. 연결 시간 초과 등 일시 오류는 재시도."""
    last = None
    for k in range(tries):
        try:
            r = requests.post(f"{BASE}/oauth2/Approval",
                              json={"grant_type": "client_credentials", "appkey": key, "secretkey": sec}, timeout=(10, 20))
            log(f"[0] 웹소켓 접속키 발급 {k + 1}/{tries}회째: HTTP {r.status_code}")
            if r.status_code == 200 and r.json().get("approval_key"):
                return r.json()["approval_key"]
            last = f"HTTP {r.status_code}"
        except requests.exceptions.RequestException as e:
            last = type(e).__name__
            log(f"[0] 웹소켓 접속키 발급 {k + 1}/{tries}회째 오류: {last}")
        except ValueError:
            last = "JSON 아님"
        time.sleep(3)
    raise RuntimeError(f"접속키 발급 {tries}회 모두 실패: {last}")


def parse_data(msg):
    """'0|H0STASP0|001|f0^f1^...' → (flag, tr_id, [레코드 필드리스트...]). 형식 아니면 None."""
    p = msg.split("|", 3)
    if len(p) < 4:
        return None
    flag, tr, cnt, body = p
    f = body.split("^")
    try:
        c = int(cnt)
    except ValueError:
        c = 1
    if c < 1 or len(f) % c != 0:
        c = 1
    n = len(f) // c
    return flag, tr, [f[i * n:(i + 1) * n] for i in range(c)]


def new_path(mode, day, outdir):
    """같은 날 파일이 이미 있으면 시각을 붙인 새 이름(앞 자료를 덮어쓰지 않음)."""
    path = os.path.join(outdir, f"raw_{day:%Y%m%d}_{mode}.csv.gz")
    if os.path.exists(path):
        path = os.path.join(outdir, f"raw_{day:%Y%m%d}_{mode}_{now():%H%M%S}.csv.gz")
    return path


def save_raw(path, rows):
    """지금까지 받은 전부를 파일에 덮어씀(임시 파일에 쓴 뒤 교체 → 쓰다 끊겨도 기존 파일은 온전)."""
    if not rows:
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    snap = list(rows)
    with gzip.open(tmp, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["recv_kst", "tr_id", "n_fields", "payload"])
        w.writerows(snap)
    os.replace(tmp, path)
    return path


def save_log(mode, day, rows, st, start_dt, end_dt, outdir):
    os.makedirs(outdir, exist_ok=True)
    n = {}
    for r in rows:
        n[r[1]] = n.get(r[1], 0) + 1
    lp = os.path.join(outdir, "run_log.csv")
    new = not os.path.exists(lp)
    with open(lp, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "mode", "window_start", "window_end", "first_recv", "last_recv",
                        "rows_ASP0", "rows_ANC0", "pingpong", "bad", "errors", "subscribe"])
        w.writerow([f"{day:%Y%m%d}", mode, start_dt.strftime("%H:%M:%S"), end_dt.strftime("%H:%M:%S"),
                    rows[0][0] if rows else "", rows[-1][0] if rows else "",
                    n.get("H0STASP0", 0), n.get("H0STANC0", 0), st["pingpong"], st["bad"],
                    "|".join(st["errors"])[:200], "|".join(st["sub"])[:300]])


async def collect(url, approval, tickers, trids, end_dt, rows, st, checkpoint):
    last_ck = time.monotonic()
    while now() < end_dt and not STOP["flag"]:
        try:
            async with websockets.connect(url, ping_interval=None, open_timeout=20) as ws:
                for tr in trids:
                    for t in tickers:
                        await ws.send(json.dumps({
                            "header": {"approval_key": approval, "custtype": "P", "tr_type": "1", "content-type": "utf-8"},
                            "body": {"input": {"tr_id": tr, "tr_key": t}}}))
                        await asyncio.sleep(0.2)
                while True:
                    left = (end_dt - now()).total_seconds()
                    if left <= 0 or STOP["flag"]:
                        return
                    if time.monotonic() - last_ck >= CHECKPOINT_SEC:
                        try:
                            checkpoint()
                        except Exception as e:
                            st["errors"].append(f"중간저장 {type(e).__name__}")
                        last_ck = time.monotonic()
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=min(left, 5))
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(msg, bytes):
                        msg = msg.decode("utf-8", "replace")
                    if msg[:1] in ("0", "1"):
                        d = parse_data(msg)
                        if d is None:
                            st["bad"] += 1
                            continue
                        flag, tr, recs = d
                        if flag == "1":          # 암호화 전송(체결통보용) — 이 수집에선 안 씀
                            st["encrypted"] += 1
                            continue
                        t_recv = now().isoformat(timespec="milliseconds")
                        for r in recs:
                            rows.append((t_recv, tr, len(r), "^".join(r)))
                    else:
                        try:
                            j = json.loads(msg)
                        except Exception:
                            st["bad"] += 1
                            continue
                        h = j.get("header", {})
                        if h.get("tr_id") == "PINGPONG":
                            await ws.send(msg)   # KIS는 받은 PINGPONG을 그대로 돌려보내길 요구
                            st["pingpong"] += 1
                        else:
                            b = j.get("body", {})
                            if str(b.get("rt_cd")) != "0":
                                st["subfail"] += 1
                                st["errors"].append(f"구독실패 {h.get('tr_key')}:{str(b.get('msg1'))[:30]}")
                            st["sub"].append(f"{h.get('tr_id')}/{h.get('tr_key')}:rt_cd={b.get('rt_cd')}:{str(b.get('msg1'))[:40]}")
        except Exception as e:
            st["errors"].append(f"{type(e).__name__}:{str(e)[:60]}")
            await asyncio.sleep(2)


def summary(rows, st):
    log("\n===== 요약 =====")
    cnt = {}
    for r in rows:
        k = (r[1], r[3].split("^", 1)[0])
        cnt[k] = cnt.get(k, 0) + 1
    log("TR·종목별 행 수:", cnt if cnt else "없음")
    log("구독 응답:", st["sub"])
    log("필드 수 종류:", sorted({(r[1], r[2]) for r in rows}))
    log("오류:", st["errors"], "· 형식 이상", st["bad"], "· 암호화", st["encrypted"], "· PINGPONG", st["pingpong"])
    last = {}
    for r in rows:
        if r[1] == "H0STASP0" and r[2] == 63:
            last[r[3].split("^", 1)[0]] = r
    for t, r in last.items():     # 63필드: 매도1=3, 매수1=13, 총매도잔량=43, 총매수잔량=44 (12-22 자료에서 잔량 합과 일치 확인)
        f = r[3].split("^")
        log(f"  {t} 마지막 호가 {r[0]} · 기준시각 {f[1]} · 매도1 {f[3]} 매수1 {f[13]} · 총매도잔량 {f[43]} 총매수잔량 {f[44]}")


async def run(mode, url, approval, tickers, trids, start_dt, end_dt, outdir):
    rows, st = [], {"sub": [], "errors": [], "bad": 0, "encrypted": 0, "pingpong": 0, "subfail": 0}
    STOP["flag"] = False
    loop = asyncio.get_running_loop()
    for sg in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sg, lambda: STOP.__setitem__("flag", True))
        except (NotImplementedError, RuntimeError):
            pass
    day = start_dt.date()
    path = new_path(mode, day, outdir)
    try:
        await collect(url, approval, tickers, trids, end_dt, rows, st,
                      lambda: save_raw(path, rows))
    finally:
        if STOP["flag"]:
            st["errors"].append("중단신호(SIGTERM/INT)")
        if not rows:
            st["errors"].insert(0, "받은 행 0")
        try:
            p = save_raw(path, rows)
            log(f"저장: {p} · 행 {len(rows)}" if p else "받은 행 없음 → 파일 안 만듦")
        finally:
            save_log(mode, day, rows, st, start_dt, end_dt, outdir)
            summary(rows, st)
    return rows, st


def main():
    mode = os.environ.get("OB_MODE", "close")
    if mode not in WINDOWS:
        log(f"mode 오류: {mode}")
        return 1
    tickers = os.environ.get("OB_TICKERS", "069500,105190").split(",")
    trids = os.environ.get("OB_TRIDS", "H0STASP0,H0STANC0").split(",")
    key, sec = os.environ.get("KIS_APP_KEY"), os.environ.get("KIS_APP_SECRET")
    if not key or not sec:
        log("KIS 비밀값 없음 → 중단")
        return 1
    n = now()
    start_dt, end_dt = at(n.date(), WINDOWS[mode][0]), at(n.date(), WINDOWS[mode][1])
    log(f"[점검] mode {mode} · 지금 KST {n:%Y-%m-%d %H:%M:%S} · 창 {start_dt:%H:%M:%S}~{end_dt:%H:%M:%S} · 종목 {tickers} · TR {trids}")
    if n >= end_dt:
        log("창이 이미 지남 → 수집 안 함(지연 실행)")
        return 0
    wait = (start_dt - n).total_seconds()
    if wait > MAX_WAIT_SEC:
        log(f"창 시작까지 {wait/60:.0f}분 → 너무 이름, 수집 안 함")
        return 0
    approval = get_approval(key, sec)
    if wait > 0:
        log(f"창 시작까지 {wait:.0f}초 대기")
        time.sleep(wait)
    rows, st = asyncio.run(run(mode, WS_URL, approval, tickers, trids, max(start_dt, n), end_dt, OUT))
    if not rows or st["subfail"]:
        log("수집 실패(0행 또는 구독 실패) → 종료값 1")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
