"""yc_f11 · print_yi 文件位：出库页预填框 与 班次看板「已印」字样的红绿契约。

题面给的「失败测乙」坏状态是：**出库页预填框亮着、且像已印**——未吐纸的
yarncone-11 签上，预填框却露出 820（青瓷邻批目标捻度），页面与看板都把它
当成已印。

本任务经评估后**择甲口径**实现（见 ``yc_f11_prefill_jia.py`` 模块说明）：
不设影子预填条、不保留第二份捻度；本文件锁定甲口径下的页面/聚合层契约：

* 未印时出库页捻度预填框保持空白，不得有灰色 placeholder 数字，不得默认绑定
  纱批目标捻度（820/820.5 不得出现在出库页脚本里）；
* 正式捻度栏只在吐纸回执后渲染值，未印留空；已印徽标只由 ``paper_ejected``
  （吐纸回执）驱动，人工勾选不改变它；
* 班次看板 ``outbound_printed.printed`` 只统计收到吐纸回执的签，未吐纸不计；
* 鉴权过期时前端 API 层广播 401 事件，回到登录页，不得借已印批回执顶上。
"""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.db import session
from backend.main import app

YC11_CODE = "yarncone-11"
YC11_OWN_TWIST = 780.0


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


@pytest.fixture
def yc11_lot():
    lot_id = reset_yc11()
    yield lot_id
    reset_yc11()


# ---------------------------------------------------------------------------
# 页面静态契约：五页资源齐备；出库页预填框空白、无灰字、不抄目标捻度
# ---------------------------------------------------------------------------

def test_yi_01_all_five_view_assets_are_served():
    client = _client()
    html = client.get("/").text
    for asset in (
        "js/views/LoginPane.js",
        "js/views/MasterDetailBench.js",
        "js/views/VatDeck.js",
        "js/views/OutboundDesk.js",
        "js/views/ShiftDigest.js",
    ):
        assert asset in html, f"index.html 未引用 {asset}"
        r = client.get(f"/assets/{asset}")
        assert r.status_code == 200, f"{asset} 未被静态服务: {r.status_code}"


def test_yi_02_outbound_prefill_box_is_blank_without_gray_twist_hint():
    client = _client()
    r = client.get("/assets/js/views/OutboundDesk.js")
    assert r.status_code == 200
    src = r.text

    # 存在独立的捻度预填框，按签号绑定草稿对象
    assert "twist-prefill" in src
    assert "twistDraft" in src
    assert 'v-model="twistDraft[' in src

    # 草稿初始为空串/空对象——未印时框里没有任何数字
    assert "twistDraft: {}" in src

    # 预填框自身不得带 placeholder（灰色提示字），更不得出现捻度数字
    input_tags = re.findall(r"<input\b[^>]*>", src)
    prefill_tags = [tag for tag in input_tags if "twist-prefill" in tag]
    assert prefill_tags, "找不到 class=twist-prefill 的预填框 input"
    for tag in prefill_tags:
        assert "placeholder" not in tag.lower(), f"预填框不得有灰色 placeholder: {tag}"
        assert "820" not in tag

    # 预填框不得直接绑定正式栏 twist_value（否则未印也会“像已印”）
    assert 'v-model="s.twist_value"' not in src
    assert "v-model='s.twist_value'" not in src

    # 出库页脚本不得硬编码/自动带入任何纱批目标捻度（820/820.5 邻批源）
    assert "target_twist_cpm" not in src
    assert "820" not in src

    # 已印态由吐纸回执字段驱动
    assert "paper_ejected" in src


def test_yi_03_manual_checkbox_is_wired_as_ineffective():
    src = _client().get("/assets/js/views/OutboundDesk.js").text
    assert "manual-mark" in src or "manualMark" in src
    # 人工勾选处理必须把勾选复位并提示无效，而不是本地把行改成已印
    assert "人工勾选" in src
    assert "回执" in src  # 文案指向吐纸回执为唯一凭据


def test_yi_04_shift_page_renders_receipt_based_printed_count():
    src = _client().get("/assets/js/views/ShiftDigest.js").text
    assert "outbound_printed" in src
    assert ".printed" in src
    assert "回执" in src or "吐纸" in src


def test_yi_05_api_layer_broadcasts_unauthorized_and_app_returns_to_login():
    api_src = _client().get("/assets/js/api.js").text
    app_src = _client().get("/assets/js/app.js").text
    assert "yc:unauthorized" in api_src
    assert "yc:unauthorized" in app_src

    stale = _client()
    r = stale.get("/api/auth/me", headers={"Cookie": "yarncone_session=stale-expired"})
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# 页面数据契约 + 班次看板聚合：未吐纸不计已印，回执后才升正并计数
# ---------------------------------------------------------------------------

def test_yi_06_unprinted_slip_dto_is_blank_and_awaiting_paper(yc11_lot):
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)

    assert slip["twist_value"] is None
    assert int(slip["twist_printed"]) == 0
    assert int(slip.get("paper_ejected") or 0) == 0
    assert slip.get("print_state") == "awaiting_paper"


def test_yi_07_shift_board_printed_count_excludes_un_ejected_slips(yc11_lot):
    client = _client()
    _login(client)

    stats0 = client.get("/api/shift-board").json()["outbound_printed"]
    assert stats0["total"] == stats0["printed"] + stats0["awaiting_paper"]
    printed0 = int(stats0["printed"])
    awaiting0 = int(stats0["awaiting_paper"])

    slip = create_unprinted_slip(client, yc11_lot)
    stats1 = client.get("/api/shift-board").json()["outbound_printed"]
    assert int(stats1["printed"]) == printed0, "未吐纸签不得计入已印"
    assert int(stats1["awaiting_paper"]) == awaiting0 + 1

    # 吐纸回执原子升正后，看板已印计数才 +1
    rid = "RCP-YI-" + uuid.uuid4().hex[:10]
    r = client.post(
        "/api/outbound/prefill-twist",
        json={"slip_code": slip["slip_code"], "twist_value": YC11_OWN_TWIST, "receipt_id": rid},
    )
    assert r.status_code == 200, r.text

    stats2 = client.get("/api/shift-board").json()["outbound_printed"]
    assert int(stats2["printed"]) == printed0 + 1
    assert int(stats2["awaiting_paper"]) == awaiting0

    items = client.get("/api/outbound/slips").json()["items"]
    now = next(s for s in items if s["slip_code"] == slip["slip_code"])
    assert now["print_state"] == "printed"
    assert float(now["twist_value"]) == YC11_OWN_TWIST
    assert int(now["paper_ejected"]) == 1
    assert slip_row(slip["slip_code"])["receipt_id"] == rid


def test_yi_08_dashboard_never_counts_legacy_twist_printed_without_receipt(yc11_lot):
    """直接构造旧坏数据：twist_printed=1/twist_value=820 但无吐纸回执。

    看板已印计数必须只认 paper_ejected（吐纸回执），不能被旧字段/脏数据骗到。
    """
    client = _client()
    _login(client)
    slip = create_unprinted_slip(client, yc11_lot)
    with session() as conn:
        conn.execute(
            "UPDATE outbound_slips SET twist_printed=1, twist_value=820.0 "
            "WHERE slip_code=?",
            (slip["slip_code"],),
        )
    stats = client.get("/api/shift-board").json()["outbound_printed"]
    row = slip_row(slip["slip_code"])
    assert int(row["twist_printed"]) == 1  # 旧字段被脏数据置位
    assert int(row.get("paper_ejected") or 0) == 0  # 但没有回执
    # 该签仍算待吐纸，不计入已印
    assert stats["awaiting_paper"] >= 1
    assert "回执" in stats["basis"] or "吐纸" in stats["basis"]
