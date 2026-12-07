"""yc_f11 · twist_race：两人同时预填同一未印签的争用失败测。

旧实现里捻度写入口（``/api/outbound/print-twist`` 或签单带 twist）既不校验
吐纸回执，也没有条件更新/唯一回执约束，两个并发请求都会成功、末写覆盖——
于是 yarncone-11 的正式栏可能被邻批 820 或错误捻度覆盖，司机按错数装车。

甲口径下的正确争用契约（本文件锁定）：
* 同一吐纸回执被两人/双击并发提交：两笔都返回成功（幂等），但回执只落一条、
  正式捻度只生效一次、看板已印只 +1；
* 两个不同回执争抢同一签：只有一笔能完成原子升正，另一笔收到规则冲突；
* 并发中夹带邻批 820：来源校验先于写入，820 永远不能胜出；
* 完整 HTTP 栈上的同回执重复提交同样幂等。
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.db import session
from backend.main import app
from backend.outbound import service as outbound_svc

YC11_CODE = "yarncone-11"
YC11_OWN_TWIST = 780.0
WRONG_NEIGHBOR_TWIST = 820.0


def _client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, username: str = "yarn01", password: str = "yarn01") -> None:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, f"登录失败: {r.status_code} {r.text}"


def reset_yc11() -> int:
    with session() as conn:
        row = conn.execute("SELECT id FROM yarn_lots WHERE lot_code=?", (YC11_CODE,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO yarn_lots(lot_code,color_name,fiber_blend,target_twist_cpm,moisture_pct,"
                "colorfast_pending,archived,sale_grade,upper_meters,lower_meters,meters_txn_id,vat_code,"
                "dye_case_closed,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    YC11_CODE, "月白·yarncone-11", "精梳棉100", YC11_OWN_TWIST, 6.1,
                    0, 0, "mass", 1000.0, 998.0, "MET-YC11-FIX", None, 1, "finished",
                    "2026-12-07T01:00:00+00:00",
                ),
            )
            return int(cur.lastrowid)
        lot_id = int(row["id"])
        codes = [
            r["slip_code"]
            for r in conn.execute(
                "SELECT slip_code FROM outbound_slips WHERE lot_id=?", (lot_id,)
            ).fetchall()
        ]
        for code in codes:
            try:
                conn.execute("DELETE FROM print_receipts WHERE slip_code=?", (code,))
            except Exception:
                pass
        conn.execute("DELETE FROM outbound_slips WHERE lot_id=?", (lot_id,))
        conn.execute(
            "UPDATE yarn_lots SET status='finished', dye_case_closed=1, colorfast_pending=0, "
            "sale_grade='mass', archived=0, target_twist_cpm=? WHERE id=?",
            (YC11_OWN_TWIST, lot_id),
        )
        return lot_id


def create_unprinted_slip(client: TestClient, lot_id: int) -> dict:
    r = client.post("/api/outbound/sign", json={"lot_id": lot_id})
    assert r.status_code == 200, r.text
    code = r.json()["slip_code"]
    items = client.get("/api/outbound/slips").json()["items"]
    return next(s for s in items if s["slip_code"] == code)


def slip_row(slip_code: str) -> dict:
    with session() as conn:
        row = conn.execute(
            "SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)
        ).fetchone()
    assert row is not None
    return dict(row)


def receipt_count(receipt_id: str) -> int:
    with session() as conn:
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM print_receipts WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
        except Exception:
            return 0
    return int(row["c"])


@pytest.fixture
def yc11_lot():
    lot_id = reset_yc11()
    yield lot_id
    reset_yc11()


def _board_printed() -> int:
    client = _client()
    _login(client)
    return int(client.get("/api/shift-board").json()["outbound_printed"]["printed"])


# ---------------------------------------------------------------------------
# 1. 同一回执两人同时预填：都成功（幂等），但只生效一次
# ---------------------------------------------------------------------------

def test_race_01_two_concurrent_same_receipt_both_succeed_with_single_effect(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    code = slip["slip_code"]
    rid = "RCP-RACE-SAME-" + uuid.uuid4().hex[:10]
    printed_before = _board_printed()

    barrier = threading.Barrier(2)

    def call(actor: str, role: str) -> dict:
        barrier.wait(timeout=10)
        return outbound_svc.prefill_twist(
            code,
            YC11_OWN_TWIST,
            receipt_id=rid,
            actor_name=actor,
            role=role,
            paper_ejected=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_out = pool.submit(call, "出库员·周敏", "operator")
        fut_prn = pool.submit(call, "打印岗·老陈", "printer")
        results = [fut_out.result(timeout=30), fut_prn.result(timeout=30)]

    # 题面争用失败测的正面口径：两人同时预填都成功（同回执幂等）
    assert all(r.get("ok") is True for r in results), results
    idempotent = [r for r in results if r.get("idempotent")]
    assert len(idempotent) == 1, f"应恰好一笔首提、一笔幂等，实际: {results}"

    row = slip_row(code)
    assert int(row["paper_ejected"]) == 1
    assert int(row["twist_printed"]) == 1
    assert float(row["twist_value"]) == YC11_OWN_TWIST
    assert row["receipt_id"] == rid
    assert receipt_count(rid) == 1

    printed_after = _board_printed()
    assert printed_after == printed_before + 1  # 看板已印只 +1，没有双算


# ---------------------------------------------------------------------------
# 2. 两个不同回执争抢同一签：恰好一笔提交，另一笔被规则冲突拒绝
# ---------------------------------------------------------------------------

def test_race_02_two_concurrent_distinct_receipts_only_one_commits(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    code = slip["slip_code"]
    rid_a = "RCP-RACE-A-" + uuid.uuid4().hex[:10]
    rid_b = "RCP-RACE-B-" + uuid.uuid4().hex[:10]

    barrier = threading.Barrier(2)

    def call(rid: str) -> dict:
        barrier.wait(timeout=10)
        return outbound_svc.prefill_twist(
            code, YC11_OWN_TWIST, receipt_id=rid,
            actor_name="打印岗·老陈", role="printer", paper_ejected=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(call, rid_a)
        fb = pool.submit(call, rid_b)
        outcomes: list[dict | Exception] = []
        for fut in (fa, fb):
            try:
                outcomes.append(fut.result(timeout=30))
            except Exception as exc:  # 竞争失败方应抛规则冲突
                outcomes.append(exc)

    successes = [o for o in outcomes if isinstance(o, dict)]
    failures = [o for o in outcomes if isinstance(o, Exception)]
    assert len(successes) == 1, f"应只有一笔成功: {outcomes!r}"
    assert len(failures) == 1
    assert isinstance(failures[0], outbound_svc.OutboundRuleError), failures[0]

    row = slip_row(code)
    assert int(row["paper_ejected"]) == 1
    assert float(row["twist_value"]) == YC11_OWN_TWIST
    assert receipt_count(rid_a) + receipt_count(rid_b) == 1


# ---------------------------------------------------------------------------
# 3. 并发夹带邻批 820：来源校验先于写入，错误捻度永不胜出
# ---------------------------------------------------------------------------

def test_race_03_concurrent_neighbor_820_never_wins(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    code = slip["slip_code"]
    rid_bad = "RCP-RACE-BAD-" + uuid.uuid4().hex[:10]
    rid_good = "RCP-RACE-GOOD-" + uuid.uuid4().hex[:10]

    barrier = threading.Barrier(2)

    def call(twist: float, rid: str, actor: str) -> dict:
        barrier.wait(timeout=10)
        return outbound_svc.prefill_twist(
            code, twist, receipt_id=rid, actor_name=actor,
            role="operator", paper_ejected=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_bad = pool.submit(call, WRONG_NEIGHBOR_TWIST, rid_bad, "出库员·周敏")
        f_good = pool.submit(call, YC11_OWN_TWIST, rid_good, "打印岗·老陈")
        bad_exc: Exception | None = None
        good_res: dict | None = None
        try:
            f_bad.result(timeout=30)
        except Exception as exc:
            bad_exc = exc
        try:
            good_res = f_good.result(timeout=30)
        except Exception as exc:  # pragma: no cover
            raise AssertionError(f"本批正确捻度的预填不应失败: {exc!r}")

    assert bad_exc is not None
    assert isinstance(bad_exc, outbound_svc.TwistProvenanceError), bad_exc
    assert good_res is not None and good_res["ok"] is True

    row = slip_row(code)
    assert float(row["twist_value"]) == YC11_OWN_TWIST
    assert row["receipt_id"] == rid_good
    assert receipt_count(rid_bad) == 0
    assert receipt_count(rid_good) == 1


# ---------------------------------------------------------------------------
# 4. 完整 HTTP 栈：同一回执双击重复提交幂等
# ---------------------------------------------------------------------------

def test_race_04_http_duplicate_same_receipt_is_idempotent(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    rid = "RCP-HTTP-DUP-" + uuid.uuid4().hex[:10]
    payload = {
        "slip_code": slip["slip_code"],
        "twist_value": YC11_OWN_TWIST,
        "receipt_id": rid,
        "paper_ejected": True,
    }
    r1 = client.post("/api/outbound/prefill-twist", json=payload)
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/outbound/prefill-twist", json=payload)
    assert r2.status_code == 200, r2.text
    assert r2.json().get("idempotent") is True

    row = slip_row(slip["slip_code"])
    assert int(row["paper_ejected"]) == 1
    assert float(row["twist_value"]) == YC11_OWN_TWIST
    assert receipt_count(rid) == 1
