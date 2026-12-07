"""yc_f11 · 甲写法（本任务择一，锁定甲口径，不得与乙口径混用）。

事故场景
--------
签号/筒编号 ``yarncone-11``（自有目标捻度 780 cpm）的出库签卡在出库打印机里、
始终未吐纸；但正式捻度栏已被写成 ``820``。``820`` 来自邻批「青瓷色」
``YC-2604-01`` 的目标捻度 ``820.5``（题面取整 820）——是把邻批目标抄进了
这张未印签。

甲口径（本文件锁定）
--------------------
* 捻度预填与「签纸已印」标记绑进**同一数据库事务**：未取得本签吐纸回执时，
  预填口必须失败，``outbound_slips.twist_value`` 保持 NULL、
  ``twist_printed/paper_ejected`` 保持 0（正式捻度栏零改）。
* 捻度写入与已印标记只由打印机吐纸回执原子改写；人工勾选无效。
* 只读账号不能预填；鉴权过期返回 401；不得借用其他已印批的回执顶替。
* 出库账号与打印账号不是同一人时，仍然只认本签吐纸回执。
* 即使携带回执，捻度也必须是本纱批自己的目标捻度；邻批 820 一律拒绝。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from backend.db import session
from backend.main import app

YC11_CODE = "yarncone-11"
YC11_OWN_TWIST = 780.0
CELADON_CODE = "YC-2604-01"
CELADON_TARGET = 820.5
WRONG_NEIGHBOR_TWIST = 820.0  # 题面数字，源自青瓷色批 820.5

REFUSAL_STATUSES = {400, 403, 409}


def _client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, username: str = "yarn01", password: str = "yarn01") -> None:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, f"登录 {username}/{password} 失败: {r.status_code} {r.text}"


def reset_yc11() -> int:
    """确保 yarncone-11 夹具批存在、闸门全开，并清掉它名下的签与回执，返回 lot_id。"""
    with session() as conn:
        row = conn.execute("SELECT id FROM yarn_lots WHERE lot_code=?", (YC11_CODE,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO yarn_lots(lot_code,color_name,fiber_blend,target_twist_cpm,moisture_pct,"
                "colorfast_pending,archived,sale_grade,upper_meters,lower_meters,meters_txn_id,vat_code,"
                "dye_case_closed,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    YC11_CODE,
                    "月白·yarncone-11",
                    "精梳棉100",
                    YC11_OWN_TWIST,
                    6.1,
                    0,
                    0,
                    "mass",
                    1000.0,
                    998.0,
                    "MET-YC11-FIX",
                    None,
                    1,
                    "finished",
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
                pass  # 红灯阶段旧 schema 尚无 print_receipts 表
        conn.execute("DELETE FROM outbound_slips WHERE lot_id=?", (lot_id,))
        conn.execute(
            "UPDATE yarn_lots SET status='finished', dye_case_closed=1, colorfast_pending=0, "
            "sale_grade='mass', archived=0, target_twist_cpm=? WHERE id=?",
            (YC11_OWN_TWIST, lot_id),
        )
        return lot_id


def lot_id_by_code(code: str) -> int:
    with session() as conn:
        row = conn.execute("SELECT id FROM yarn_lots WHERE lot_code=?", (code,)).fetchone()
    assert row is not None, f"种子批 {code} 不存在"
    return int(row["id"])


def create_unprinted_slip(client: TestClient, lot_id: int) -> dict:
    r = client.post("/api/outbound/sign", json={"lot_id": lot_id})
    assert r.status_code == 200, f"盖签失败: {r.status_code} {r.text}"
    code = r.json()["slip_code"]
    items = client.get("/api/outbound/slips").json()["items"]
    slip = next(s for s in items if s["slip_code"] == code)
    return slip


def slip_row(slip_code: str) -> dict:
    with session() as conn:
        row = conn.execute(
            "SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)
        ).fetchone()
    assert row is not None, f"签 {slip_code} 不存在"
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


# ---------------------------------------------------------------------------
# 0. 夹具基线：未印签的正式捻度栏本来就必须是空的
# ---------------------------------------------------------------------------

def test_jia_01_fixture_unprinted_slip_formal_twist_column_is_empty(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)

    assert slip["twist_value"] is None
    assert int(slip["twist_printed"]) == 0
    assert not slip.get("paper_ejected")

    row = slip_row(slip["slip_code"])
    assert row["twist_value"] is None
    assert int(row["twist_printed"]) == 0
    assert int(row.get("paper_ejected") or 0) == 0


# ---------------------------------------------------------------------------
# 1. 核心红灯：未印时打预填口写 820，必须失败且正式栏零改
# ---------------------------------------------------------------------------

def test_jia_02_prefill_820_without_eject_receipt_is_refused_and_column_unchanged(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    code = slip["slip_code"]
    before = slip_row(code)

    # 1a. 根本没有吐纸回执号
    r = client.post(
        "/api/outbound/prefill-twist",
        json={"slip_code": code, "twist_value": WRONG_NEIGHBOR_TWIST},
    )
    assert r.status_code in REFUSAL_STATUSES, r.text

    # 1b. 带了回执号但回执明确未吐纸（打印机卡纸）
    rid = "RCP-JAM-" + uuid.uuid4().hex[:8]
    r2 = client.post(
        "/api/outbound/prefill-twist",
        json={
            "slip_code": code,
            "twist_value": WRONG_NEIGHBOR_TWIST,
            "receipt_id": rid,
            "paper_ejected": False,
        },
    )
    assert r2.status_code in REFUSAL_STATUSES, r2.text

    after = slip_row(code)
    assert after["twist_value"] is None
    assert int(after["twist_printed"]) == 0
    assert int(after.get("paper_ejected") or 0) == 0
    assert after["twist_value"] == before["twist_value"] is None
    assert receipt_count(rid) == 0


def test_jia_03_neighbor_celadon_820_rejected_even_with_a_receipt(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)

    # 820（题面取整）与 820.5（青瓷批精确目标）都属于邻批，不得抄入 yarncone-11
    for wrong in (WRONG_NEIGHBOR_TWIST, CELADON_TARGET):
        rid = "RCP-CROSS-" + uuid.uuid4().hex[:10]
        r = client.post(
            "/api/outbound/prefill-twist",
            json={
                "slip_code": slip["slip_code"],
                "twist_value": wrong,
                "receipt_id": rid,
                "paper_ejected": True,
            },
        )
        assert r.status_code == 400, f"邻批捻度 {wrong} 必须被拒: {r.status_code} {r.text}"
        assert receipt_count(rid) == 0

    row = slip_row(slip["slip_code"])
    assert row["twist_value"] is None
    assert int(row.get("paper_ejected") or 0) == 0


# ---------------------------------------------------------------------------
# 2. 甲的正向腿：真实吐纸回执在同一事务里原子写入本批捻度并置已印
# ---------------------------------------------------------------------------

def test_jia_04_valid_eject_receipt_commits_own_twist_and_marks_printed(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    rid = "RCP-OK-" + uuid.uuid4().hex[:10]

    # 不传 twist_value：服务端只能取本签纱批自己的目标捻度 780，杜绝客户端抄邻批
    r = client.post(
        "/api/outbound/prefill-twist",
        json={"slip_code": slip["slip_code"], "receipt_id": rid, "paper_ejected": True},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["paper_ejected"] is True
    assert float(data["twist_value"]) == YC11_OWN_TWIST

    row = slip_row(slip["slip_code"])
    assert float(row["twist_value"]) == YC11_OWN_TWIST
    assert int(row["twist_printed"]) == 1
    assert int(row["paper_ejected"]) == 1
    assert row["receipt_id"] == rid
    assert receipt_count(rid) == 1


# ---------------------------------------------------------------------------
# 3. 鉴权与账号角色
# ---------------------------------------------------------------------------

def test_jia_05_readonly_account_cannot_prefill_but_can_read(yc11_lot):
    operator = _client()
    _login(operator, "yarn01", "yarn01")
    slip = create_unprinted_slip(operator, yc11_lot)

    reader = _client()
    lr = reader.post("/api/auth/login", json={"username": "read01", "password": "read01"})
    assert lr.status_code == 200, f"只读账号 read01 应已种子化: {lr.status_code} {lr.text}"

    assert reader.get("/api/outbound/slips").status_code == 200
    rid = "RCP-READ-" + uuid.uuid4().hex[:8]
    r = reader.post(
        "/api/outbound/prefill-twist",
        json={
            "slip_code": slip["slip_code"],
            "twist_value": YC11_OWN_TWIST,
            "receipt_id": rid,
            "paper_ejected": True,
        },
    )
    assert r.status_code == 403, r.text
    row = slip_row(slip["slip_code"])
    assert row["twist_value"] is None
    assert int(row.get("paper_ejected") or 0) == 0
    assert receipt_count(rid) == 0


def test_jia_06_expired_or_forged_session_cannot_prefill(yc11_lot):
    client = _client()
    slip_owner = _client()
    _login(slip_owner)
    slip = create_unprinted_slip(slip_owner, yc11_lot)

    stale = _client()
    r = stale.post(
        "/api/outbound/prefill-twist",
        json={
            "slip_code": slip["slip_code"],
            "twist_value": YC11_OWN_TWIST,
            "receipt_id": "RCP-STALE-" + uuid.uuid4().hex[:8],
            "paper_ejected": True,
        },
        headers={"Cookie": "yarncone_session=expired-forged-token"},
    )
    assert r.status_code == 401, r.text
    assert stale.get("/api/auth/me", headers={"Cookie": "yarncone_session=expired-forged-token"}).status_code == 401

    row = slip_row(slip["slip_code"])
    assert row["twist_value"] is None
    assert int(row.get("paper_ejected") or 0) == 0


def test_jia_07_cannot_borrow_an_already_printed_other_batch_receipt(yc11_lot):
    client = _client()
    _login(client)

    # 邻批青瓷 YC-2604-01 正常吐纸，拿到一张属于它的回执
    cel_id = lot_id_by_code(CELADON_CODE)
    r = client.post("/api/outbound/sign", json={"lot_id": cel_id})
    assert r.status_code == 200, r.text
    cel_code = r.json()["slip_code"]
    rid_other = "RCP-CELADON-" + uuid.uuid4().hex[:10]
    try:
        r = client.post(
            "/api/outbound/prefill-twist",
            json={"slip_code": cel_code, "receipt_id": rid_other, "paper_ejected": True},
        )
        assert r.status_code == 200, r.text
        assert float(slip_row(cel_code)["twist_value"]) == CELADON_TARGET

        # yarncone-11 未吐纸，却拿青瓷批已印回执来顶替
        yc_slip = create_unprinted_slip(client, yc11_lot)
        r = client.post(
            "/api/outbound/prefill-twist",
            json={"slip_code": yc_slip["slip_code"], "receipt_id": rid_other, "paper_ejected": True},
        )
        assert r.status_code == 409, r.text
        yc_row = slip_row(yc_slip["slip_code"])
        assert yc_row["twist_value"] is None
        assert int(yc_row.get("paper_ejected") or 0) == 0
        assert receipt_count(rid_other) == 1  # 回执仍只归属青瓷签
    finally:
        with session() as conn:
            conn.execute("DELETE FROM print_receipts WHERE slip_code=?", (cel_code,))
            conn.execute("DELETE FROM outbound_slips WHERE slip_code=?", (cel_code,))


# ---------------------------------------------------------------------------
# 4. 人工勾选 / 旧签单口 / 跨账号
# ---------------------------------------------------------------------------

def test_jia_08_manual_print_checkbox_cannot_rewrite_printed_flag(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)

    r = client.post(
        "/api/outbound/manual-mark",
        json={"slip_code": slip["slip_code"], "printed": True},
    )
    assert r.status_code == 409, r.text

    row = slip_row(slip["slip_code"])
    assert int(row["twist_printed"]) == 0
    assert int(row.get("paper_ejected") or 0) == 0
    assert row["twist_value"] is None


def test_jia_09_legacy_sign_mouth_with_twist_is_closed_before_print(yc11_lot):
    client = _client()
    _login(client)

    # 事故真实形状：签单请求只带 twist_value=820（prefill_twist 缺省为 False）。
    # 旧实现据此把 820 写进未印签正式栏并置 twist_printed=1 —— 必须被硬闸拒绝。
    r_incident = client.post(
        "/api/outbound/sign",
        json={"lot_id": yc11_lot, "twist_value": WRONG_NEIGHBOR_TWIST},
    )
    assert r_incident.status_code == 409, (
        f"未印签带捻度签单必须拒绝，实际 {r_incident.status_code}: {r_incident.text}"
    )

    # 显式 prefill_twist=true 的旧预填形状同样不得放行
    r_prefill = client.post(
        "/api/outbound/sign",
        json={"lot_id": yc11_lot, "twist_value": WRONG_NEIGHBOR_TWIST, "prefill_twist": True},
    )
    assert r_prefill.status_code == 409, f"显式预填形状必须拒绝: {r_prefill.status_code} {r_prefill.text}"

    with session() as conn:
        count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM outbound_slips WHERE lot_id=?", (yc11_lot,)
            ).fetchone()["c"]
        )
    assert count == 0  # 硬闸在入库前，不留未印捻度签


def test_jia_10_distinct_outbound_and_printer_accounts_still_await_eject_receipt(yc11_lot):
    outbound = _client()
    _login(outbound, "out01", "out01")
    slip = create_unprinted_slip(outbound, yc11_lot)
    code = slip["slip_code"]

    printer = _client()
    _login(printer, "print01", "print01")

    # 打印账号与出库账号不是同一人，但没有本签吐纸回执照样拒绝
    r = printer.post(
        "/api/outbound/prefill-twist",
        json={"slip_code": code, "twist_value": YC11_OWN_TWIST},
    )
    assert r.status_code in REFUSAL_STATUSES, r.text
    assert slip_row(code)["twist_value"] is None

    # 打印岗拿到打印机吐纸回执后，才能原子写入
    rid = "RCP-PRINT-" + uuid.uuid4().hex[:10]
    r = printer.post(
        "/api/outbound/prefill-twist",
        json={
            "slip_code": code,
            "twist_value": YC11_OWN_TWIST,
            "receipt_id": rid,
            "paper_ejected": True,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["actor"] == "打印岗·老陈"
    row = slip_row(code)
    assert int(row["paper_ejected"]) == 1
    assert float(row["twist_value"]) == YC11_OWN_TWIST
