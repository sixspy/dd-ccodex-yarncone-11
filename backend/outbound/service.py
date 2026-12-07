"""出库签：盖签、捻度栏硬闸、吐纸回执原子升正、班次计数数据源。

本任务统一采用**甲写法**（``yc_f11_prefill_jia.py`` 锁定）：
捻度写入正式栏与「签纸已印」标记绑定在同一个数据库事务里，且该事务只能由
打印机吐纸回执（``print_receipts``）驱动。未取得本签回执前，任何预填请求
都失败，``outbound_slips.twist_value`` 保持 NULL、``paper_ejected=0``，
正式捻度栏零改。系统不设影子预填条，因此不存在两份捻度让司机装错车。

红线规则见 ``backend/pending_cuts/outbound_twist_prefill_before_print.py``。
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from typing import Any

from backend.cones.service import append_timeline_event, get_lot
from backend.db import row_to_dict, session, utc_now
from backend.pending_cuts import colorfast_sample_blocks_outbound
from backend.pending_cuts import dye_open_blocks_outbound_release
from backend.pending_cuts import outbound_twist_prefill_before_print
from backend.pending_cuts import sample_yarn_marked_mass_sale

RULE_LABEL = outbound_twist_prefill_before_print.RULE_LABEL

# 同进程内把「回执校验 + 条件更新」临界区串行化；跨进程再靠
# print_receipts.receipt_id UNIQUE 与 outbound_slips.receipt_id 部分唯一索引、
# 以及 UPDATE ... WHERE paper_ejected=0 的条件更新兜底。
_COMMIT_LOCK = threading.RLock()


class OutboundRuleError(ValueError):
    """业务硬闸：未印预填、重复回执、人工勾选等 -> HTTP 409。"""


class TwistProvenanceError(ValueError):
    """捻度与本签纱批目标不符（如抄入邻批 820）-> HTTP 400。"""


class SlipNotFoundError(ValueError):
    """出库签不存在 -> HTTP 404。"""


class RoleForbiddenError(Exception):
    """只读账号尝试写操作 -> HTTP 403（路由依赖通常已先行拦截）。"""


def list_slips(limit: int = 100) -> list[dict[str, Any]]:
    with session() as conn:
        rows = conn.execute(
            """
            SELECT s.*, l.lot_code AS lot_code, l.color_name AS color_name,
                   l.target_twist_cpm AS lot_target_twist
            FROM outbound_slips s
            LEFT JOIN yarn_lots l ON l.id = s.lot_id
            ORDER BY s.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    items = [row_to_dict(r) for r in rows]  # type: ignore[misc]
    for item in items:
        item["print_state"] = "printed" if int(item.get("paper_ejected") or 0) == 1 else "awaiting_paper"
    return items


def _assert_outbound_gates(lot: dict[str, Any]) -> None:
    """盖出库签的既有闸门：色牢样、试样纱、染程结案。"""
    if lot.get("colorfast_pending"):
        raise ValueError(colorfast_sample_blocks_outbound.RULE_LABEL)
    if lot.get("sale_grade") == "sample":
        sample_yarn_marked_mass_sale.check({"lot_id": lot["id"]})
        raise ValueError(sample_yarn_marked_mass_sale.RULE_LABEL)
    if not lot.get("dye_case_closed"):
        raise ValueError(dye_open_blocks_outbound_release.RULE_LABEL)


def create_slip(lot_id: int, actor: str) -> dict[str, Any]:
    """盖一张新出库签：只建签壳，捻度栏留空、未吐纸。"""
    lot = get_lot(lot_id)
    if not lot:
        raise ValueError("纱批不存在")
    _assert_outbound_gates(lot)
    slip_code = f"OB-{lot['lot_code']}-{secrets.token_hex(3).upper()}"
    with session() as conn:
        conn.execute(
            "INSERT INTO outbound_slips(lot_id,slip_code,twist_printed,twist_value,dye_stamp_ok,"
            "cone_stamp_ok,signed_at,released,paper_ejected) VALUES(?,?,?,?,?,?,?,?,?)",
            (lot_id, slip_code, 0, None, 1, 1, utc_now(), 1, 0),
        )
        conn.execute("UPDATE yarn_lots SET status=? WHERE id=?", ("shipped", lot_id))
        row = conn.execute("SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)).fetchone()
    slip = row_to_dict(row)
    assert slip is not None
    slip["print_state"] = "awaiting_paper"
    return slip


def sign_outbound(
    lot_id: int,
    *,
    actor: str,
    twist_value: float | None = None,
    prefill_twist: bool = False,
) -> dict[str, Any]:
    """签单入口（兼容旧调用形状）。

    甲口径下，签单时**绝不接受捻度**：只要携带 twist_value 或 prefill_twist，
    就在入库前硬闸拒绝，正式捻度栏零改、不留签。捻度只能走吐纸回执事务。
    """
    if twist_value is not None or prefill_twist:
        raise OutboundRuleError(
            f"{RULE_LABEL}：签单时不得预填捻度（收到打印机吐纸回执前正式捻度栏保持空白）"
        )
    return create_slip(lot_id, actor)


def _resolve_committed_twist(lot: dict[str, Any], twist_value: float | None, actor_name: str) -> tuple[float, str]:
    """捻度来源校验：只允许本纱批自己的目标捻度；客户端给值也必须与之相符。

    820 是邻批青瓷色 YC-2604-01 的目标 820.5 的取整，对 yarncone-11 不合法，
    无论是否夹带回执都在此被拒。
    """
    authoritative = float(lot["target_twist_cpm"])
    if twist_value is None:
        return authoritative, f"lot_target:{lot['lot_code']}"
    try:
        requested = float(twist_value)
    except (TypeError, ValueError) as exc:
        raise TwistProvenanceError(f"捻度值非法: {twist_value!r}") from exc
    if requested <= 0:
        raise TwistProvenanceError(f"捻度必须为正数: {requested}")
    if abs(requested - authoritative) > 0.01:
        raise TwistProvenanceError(
            f"捻度 {requested:g} 与本签纱批 {lot['lot_code']} 自身目标捻度 "
            f"{authoritative:g} cpm 不符；禁止抄入邻批目标捻度（如青瓷色批 820）"
        )
    return requested, f"operator_confirmed:{actor_name}"


def prefill_twist(
    slip_code: str,
    twist_value: float | None,
    *,
    receipt_id: str | None,
    actor_name: str,
    role: str = "operator",
    paper_ejected: bool = True,
) -> dict[str, Any]:
    """预填口（甲）：吐纸回执驱动的捻度原子提交。

    一个事务内完成：回执归属校验 -> 回执落库 -> 条件更新正式捻度栏与已印标记
    -> 时间线审计。未吐纸/无回执/回执跨签复用/重复回执冲突一律拒绝且零改动。
    同一 ``receipt_id`` 重复提交按幂等返回（并发双发只生效一次）。
    """
    if role == "reader":
        raise RoleForbiddenError("只读账号不能预填捻度")
    if not receipt_id or not str(receipt_id).strip():
        raise OutboundRuleError(
            f"{RULE_LABEL}：预填必须附带打印机吐纸回执号；未吐纸的签捻度栏保持空白"
        )
    receipt_id = str(receipt_id).strip()
    if not paper_ejected:
        raise OutboundRuleError(
            f"{RULE_LABEL}：回执未确认纸张吐出（打印机卡纸），预填失败，正式捻度栏零改"
        )

    with session() as conn:
        slip_row = conn.execute(
            "SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)
        ).fetchone()
    if slip_row is None:
        raise SlipNotFoundError("出库签不存在")
    slip = row_to_dict(slip_row)
    assert slip is not None

    lot = get_lot(int(slip["lot_id"]))
    if not lot:
        raise SlipNotFoundError(f"出库签 {slip_code} 关联的纱批不存在")
    committed_twist, twist_source = _resolve_committed_twist(lot, twist_value, actor_name)
    now = utc_now()

    with _COMMIT_LOCK:
        with session() as conn:
            existing_receipt = conn.execute(
                "SELECT receipt_id, slip_code FROM print_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            if existing_receipt is not None:
                if existing_receipt["slip_code"] == slip_code:
                    # 同一吐纸回执的重复/并发提交：幂等返回当前正式栏状态
                    cur = conn.execute(
                        "SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)
                    ).fetchone()
                    cur_dict = row_to_dict(cur)
                    assert cur_dict is not None
                    return {
                        "ok": True,
                        "idempotent": True,
                        "slip_code": slip_code,
                        "receipt_id": receipt_id,
                        "twist_value": cur_dict["twist_value"],
                        "paper_ejected": bool(int(cur_dict.get("paper_ejected") or 0)),
                        "print_state": "printed" if int(cur_dict.get("paper_ejected") or 0) else "awaiting_paper",
                        "actor": actor_name,
                    }
                raise OutboundRuleError(
                    f"吐纸回执 {receipt_id} 已属于另一张签 "
                    f"{existing_receipt['slip_code']}，禁止借用已印批回执顶替本签"
                )

            current = conn.execute(
                "SELECT paper_ejected, receipt_id FROM outbound_slips WHERE slip_code=?",
                (slip_code,),
            ).fetchone()
            if int(current["paper_ejected"] or 0) == 1:
                raise OutboundRuleError(
                    f"签纸已由回执 {current['receipt_id']} 吐纸并写入捻度，"
                    "不得重复预填或改写已印标记"
                )

            try:
                conn.execute(
                    "INSERT INTO print_receipts(receipt_id,slip_code,lot_id,twist_value,"
                    "actor,role,created_at) VALUES(?,?,?,?,?,?,?)",
                    (receipt_id, slip_code, int(slip["lot_id"]), committed_twist,
                     actor_name, role, now),
                )
            except sqlite3.IntegrityError as exc:
                # 跨进程并发下同回执号抢先落库
                raise OutboundRuleError(f"吐纸回执 {receipt_id} 争用失败，本次预填未生效") from exc

            cursor = conn.execute(
                "UPDATE outbound_slips SET twist_value=?, twist_printed=1, paper_ejected=1, "
                "ejected_at=?, receipt_id=?, twist_source=? "
                "WHERE slip_code=? AND paper_ejected=0",
                (committed_twist, now, receipt_id, twist_source, slip_code),
            )
            if cursor.rowcount != 1:
                raise OutboundRuleError("签纸状态在提交前已变更，本次预填回滚")

            append_timeline_event(
                conn,
                int(slip["lot_id"]),
                "outbound_print",
                "出库签吐纸回执",
                f"回执 {receipt_id}：{slip_code} 正式捻度写入 {committed_twist:g} cpm"
                f"（来源 {twist_source}，操作 {actor_name}）",
                actor_name,
            )

            final_row = conn.execute(
                "SELECT * FROM outbound_slips WHERE slip_code=?", (slip_code,)
            ).fetchone()
            final = row_to_dict(final_row)
            assert final is not None

    return {
        "ok": True,
        "idempotent": False,
        "slip_code": slip_code,
        "receipt_id": receipt_id,
        "twist_value": committed_twist,
        "paper_ejected": True,
        "print_state": "printed",
        "actor": actor_name,
    }


def manual_mark_printed(slip_code: str, actor_name: str) -> dict[str, Any]:
    """人工勾选「已印」口：只做存在性校验后硬闸拒绝，绝不改写标记。

    已印标记只由打印机吐纸回执改写；页面上的人工勾选因此拿不到任何成功落库。
    """
    with session() as conn:
        row = conn.execute(
            "SELECT slip_code, paper_ejected FROM outbound_slips WHERE slip_code=?",
            (slip_code,),
        ).fetchone()
    if row is None:
        raise SlipNotFoundError("出库签不存在")
    raise OutboundRuleError(
        "已印标记只由打印机吐纸回执改写，人工勾选无效；"
        f"签 {slip_code} 当前 paper_ejected={int(row['paper_ejected'] or 0)}"
    )


# 向后兼容的旧函数名：旧调用方不应再绕过回执直接写捻度。
def print_twist_on_slip(slip_code: str, twist_value: float) -> dict[str, Any]:
    raise OutboundRuleError(
        f"{RULE_LABEL}：/print-twist 不再接受无回执捻度写入，请改用吐纸回执预填口"
    )
