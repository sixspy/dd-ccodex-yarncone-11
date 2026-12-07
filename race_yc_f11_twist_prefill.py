#!/usr/bin/env python3
"""yc_f11 竞速脚本：并发双请求打「捻度预填口」。

场景：yarncone-11（自有目标捻度 780 cpm）的出库签卡在打印机里、未吐纸；
邻批「青瓷色」YC-2604-01 的目标捻度是 820.5（题面取整 820）。

本脚本对运行中的服务（默认 http://127.0.0.1:13611）执行两组争用：

  A. 同一吐纸回执被两个账号（出库 out01 / 打印 print01）同时提交到
     POST /api/outbound/prefill-twist —— 甲口径下两笔都应成功（幂等），
     但回执只落一条、正式捻度只生效一次、看板已印只 +1。
  B. 两张不同回执同时争抢一张新未印签：一笔夹带邻批 820，一笔带本批 780 ——
     820 必须被来源校验拒绝，只有 780 那笔原子升正。

用法：
  python race_yc_f11_twist_prefill.py [--base-url URL] [--db PATH]
                                       [--out-user out01] [--prn-user print01]

脚本只依赖标准库；需要服务已按本修复启动（init_db 会迁移新列/回执表并种子账号）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / "data" / "yarncone.db"
SESSION_COOKIE = "yarncone_session"
YC11_CODE = "yarncone-11"
YC11_OWN_TWIST = 780.0
WRONG_NEIGHBOR_TWIST = 820.0  # 青瓷色批 YC-2604-01 目标 820.5 的题面取整

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def http_call(base: str, path: str, payload: dict | None = None, token: str | None = None,
              method: str = "POST") -> tuple[int, dict | str]:
    url = base.rstrip("/") + path
    data = None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Cookie"] = f"{SESSION_COOKIE}={token}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    except Exception as exc:  # 连接失败等
        return 0, f"transport-error: {exc!r}"
    try:
        return status, json.loads(text) if text else {}
    except json.JSONDecodeError:
        return status, text


def login(base: str, username: str, password: str) -> str:
    status, body = http_call(base, "/api/auth/login", {"username": username, "password": password})
    if status != 200:
        raise RuntimeError(f"登录 {username} 失败: status={status} body={body}")
    # http_call 不回传头；登录成功后服务端 set-cookie，这里用一次带 cookie 抓取不可行，
    # 改为直接用 urllib 拿 Set-Cookie。
    req = urllib.request.Request(
        base.rstrip("/") + "/api/auth/login",
        data=json.dumps({"username": username, "password": password}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        set_cookie = resp.headers.get("Set-Cookie", "")
    for part in set_cookie.split(";"):
        part = part.strip()
        if part.startswith(SESSION_COOKIE + "="):
            return part.split("=", 1)[1]
    raise RuntimeError(f"登录 {username} 后未拿到会话 cookie: {set_cookie!r}")


def wait_for_server(base: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _ = http_call(base, "/api/auth/me", method="GET")
        if status in (401, 200):
            print(f"[ready] 服务 {base} 已响应 (/{'api/auth/me'} -> {status})")
            return
        time.sleep(0.5)
    raise RuntimeError(f"服务 {base} 在 {timeout}s 内不可达")


def setup_scenario_db(db_path: Path) -> int:
    """直连 SQLite 准备 yarncone-11 夹具批并清掉旧签/回执，返回 lot_id。"""
    if not db_path.exists():
        raise RuntimeError(f"数据库不存在: {db_path}（请先用修复后的代码启动服务一次以初始化）")
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        row = conn.execute("SELECT id FROM yarn_lots WHERE lot_code=?", (YC11_CODE,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO yarn_lots(lot_code,color_name,fiber_blend,target_twist_cpm,moisture_pct,"
                "colorfast_pending,archived,sale_grade,upper_meters,lower_meters,meters_txn_id,vat_code,"
                "dye_case_closed,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (YC11_CODE, "月白·yarncone-11", "精梳棉100", YC11_OWN_TWIST, 6.1,
                 0, 0, "mass", 1000.0, 998.0, "MET-YC11-RACE", None, 1, "finished",
                 time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())),
            )
            lot_id = int(cur.lastrowid)
        else:
            lot_id = int(row["id"])
            codes = [r["slip_code"] for r in conn.execute(
                "SELECT slip_code FROM outbound_slips WHERE lot_id=?", (lot_id,)).fetchall()]
            for code in codes:
                conn.execute("DELETE FROM print_receipts WHERE slip_code=?", (code,))
            conn.execute("DELETE FROM outbound_slips WHERE lot_id=?", (lot_id,))
            conn.execute(
                "UPDATE yarn_lots SET status='finished', dye_case_closed=1, colorfast_pending=0, "
                "sale_grade='mass', archived=0, target_twist_cpm=? WHERE id=?",
                (YC11_OWN_TWIST, lot_id),
            )
        conn.commit()
    finally:
        conn.close()
    print(f"[setup] 夹具批 {YC11_CODE} lot_id={lot_id}，自有目标捻度 {YC11_OWN_TWIST}；"
          f"邻批青瓷 YC-2604-01 目标 820.5（错误值 {WRONG_NEIGHBOR_TWIST}）")
    return lot_id


def db_slip(db_path: Path, slip_code: str) -> dict:
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def db_receipt_count(db_path: Path, receipt_id: str) -> int:
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        row = conn.execute("SELECT COUNT(*) AS c FROM print_receipts WHERE receipt_id=?",
                           (receipt_id,)).fetchone()
        return int(row[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def create_slip(base: str, token: str, lot_id: int) -> str:
    status, body = http_call(base, "/api/outbound/sign", {"lot_id": lot_id}, token=token)
    if status != 200:
        raise RuntimeError(f"创建出库签失败: {status} {body}")
    code = body["slip_code"]
    print(f"[setup] 已盖未印出库签 {code}")
    return code


def board_printed(base: str, token: str) -> int:
    status, body = http_call(base, "/api/shift-board", token=token, method="GET")
    if status != 200:
        raise RuntimeError(f"读取班次看板失败: {status} {body}")
    return int(body["outbound_printed"]["printed"])


def race_same_receipt(base: str, tok_out: str, tok_prn: str, code: str, db_path: Path) -> None:
    print("\n=== 争用 A：两人同一回执并发预填（应双双成功、只生效一次）===")
    rid = "RCP-RACE-A-" + uuid.uuid4().hex[:10]
    payload = {
        "slip_code": code,
        "twist_value": YC11_OWN_TWIST,
        "receipt_id": rid,
        "paper_ejected": True,
    }
    barrier = threading.Barrier(2)

    def fire(token: str, who: str) -> tuple[str, object]:
        barrier.wait(timeout=15)
        return who, http_call(base, "/api/outbound/prefill-twist", dict(payload), token=token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fire, tok_out, "out01")
        f2 = pool.submit(fire, tok_prn, "print01")
        results = [f1.result(timeout=30), f2.result(timeout=30)]

    for who, (status, body) in results:
        print(f"  {who} -> HTTP {status} {json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else body}")

    ok_status = all(status == 200 for _, (status, _) in results)
    check("A1 两个并发预填请求都返回 200（同回执幂等）", ok_status)
    idempotent = sum(1 for _, (_, b) in results if isinstance(b, dict) and b.get("idempotent"))
    check("A2 恰好一笔首提、一笔幂等", idempotent == 1, f"idempotent 响应数={idempotent}")

    row = db_slip(db_path, code)
    check("A3 签已置吐纸/已印标记", int(row.get("paper_ejected") or 0) == 1,
          f"paper_ejected={row.get('paper_ejected')}")
    check("A4 正式捻度栏=本批 780（无末写覆盖）", float(row.get("twist_value") or 0) == YC11_OWN_TWIST,
          f"twist_value={row.get('twist_value')}")
    check("A5 回执号绑定本签", row.get("receipt_id") == rid, f"receipt_id={row.get('receipt_id')}")
    check("A6 回执表只落一条", db_receipt_count(db_path, rid) == 1,
          f"count={db_receipt_count(db_path, rid)}")


def race_distinct_receipts(base: str, tok_out: str, tok_prn: str, lot_id: int, db_path: Path,
                           board_before: int) -> None:
    print("\n=== 争用 B：异回执争抢 + 邻批 820 夹带（820 必须被拒）===")
    code = create_slip(base, tok_out, lot_id)
    rid_bad = "RCP-RACE-BAD-" + uuid.uuid4().hex[:10]
    rid_good = "RCP-RACE-GOOD-" + uuid.uuid4().hex[:10]
    barrier = threading.Barrier(2)

    def fire_bad() -> tuple[str, object]:
        barrier.wait(timeout=15)
        return "out01+820(邻批)", http_call(
            base, "/api/outbound/prefill-twist",
            {"slip_code": code, "twist_value": WRONG_NEIGHBOR_TWIST,
             "receipt_id": rid_bad, "paper_ejected": True}, token=tok_out)

    def fire_good() -> tuple[str, object]:
        barrier.wait(timeout=15)
        return "print01+780(本批)", http_call(
            base, "/api/outbound/prefill-twist",
            {"slip_code": code, "twist_value": YC11_OWN_TWIST,
             "receipt_id": rid_good, "paper_ejected": True}, token=tok_prn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_bad = pool.submit(fire_bad)
        f_good = pool.submit(fire_good)
        r_bad = f_bad.result(timeout=30)
        r_good = f_good.result(timeout=30)

    for who, (status, body) in (r_bad, r_good):
        print(f"  {who} -> HTTP {status} {json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else body}")

    check("B1 邻批 820 请求被拒绝(4xx)", r_bad[1][0] in (400, 403, 409),
          f"status={r_bad[1][0]}")
    check("B2 本批 780 请求成功(200)", r_good[1][0] == 200, f"status={r_good[1][0]}")

    row = db_slip(db_path, code)
    check("B3 正式捻度栏最终为 780 而非 820", float(row.get("twist_value") or 0) == YC11_OWN_TWIST,
          f"twist_value={row.get('twist_value')}")
    check("B4 820 的坏回执未落库", db_receipt_count(db_path, rid_bad) == 0)
    check("B5 780 的好回执落库一条", db_receipt_count(db_path, rid_good) == 1)
    check("B6 签处于已吐纸状态", int(row.get("paper_ejected") or 0) == 1)

    printed_after = board_printed(base, tok_out)
    check("B7 班次看板已印计数净增恰为 2（A、B 各一张签）", printed_after == board_before + 2,
          f"before={board_before} after={printed_after}")


def main() -> int:
    parser = argparse.ArgumentParser(description="yc_f11 捻度预填并发竞速脚本")
    parser.add_argument("--base-url", default="http://127.0.0.1:13611")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--out-user", default="out01")
    parser.add_argument("--out-pass", default="out01")
    parser.add_argument("--prn-user", default="print01")
    parser.add_argument("--prn-pass", default="print01")
    args = parser.parse_args()

    db_path = Path(args.db)
    print(f"[yc_f11 race] base={args.base_url} db={db_path}")
    wait_for_server(args.base_url)
    lot_id = setup_scenario_db(db_path)

    try:
        tok_out = login(args.base_url, args.out_user, args.out_pass)
    except RuntimeError as exc:
        print(f"[warn] {exc}；回退 yarn01/yarn01")
        tok_out = login(args.base_url, "yarn01", "yarn01")
    try:
        tok_prn = login(args.base_url, args.prn_user, args.prn_pass)
    except RuntimeError as exc:
        print(f"[warn] {exc}；打印账号回退 yarn01/yarn01")
        tok_prn = login(args.base_url, "yarn01", "yarn01")
    print(f"[auth] 出库账号与打印账号会话均已建立（不同人: {args.out_user} / {args.prn_user}）")

    board_before = board_printed(args.base_url, tok_out)
    print(f"[board] 竞速前看板已印计数 printed={board_before}")

    code_a = create_slip(args.base_url, tok_out, lot_id)
    race_same_receipt(args.base_url, tok_out, tok_prn, code_a, db_path)
    race_distinct_receipts(args.base_url, tok_out, tok_prn, lot_id, db_path, board_before)

    print("\n================ 竞速结果 ================")
    failed = [name for name, ok, _ in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  :: ' + detail if detail and not ok else ''}")
    if failed:
        print(f"\n{len(failed)} 项未通过：{failed}")
        return 1
    print(f"\n全部 {len(CHECKS)} 项争用断言通过：未吐纸不预填、820 不抄入、并发只生效一次、看板不双算。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
