"""出库签 API：盖签、吐纸回执预填口、人工勾选硬闸、签单查询。

yc_f11 甲口径：``/prefill-twist`` 与 ``/print-receipt`` 是同一个
「吐纸回执 + 正式捻度原子提交」事务口；未印（无本签回执）一律 4xx 拒绝。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth import require_user, require_writer
from backend.outbound import service as outbound_svc

router = APIRouter(prefix="/api/outbound", tags=["outbound"])


class SignBody(BaseModel):
    lot_id: int = Field(gt=0)
    # 兼容旧客户端形状：只要带捻度/预填标记，服务层即在入库前硬闸拒绝。
    twist_value: float | None = None
    prefill_twist: bool = False


class PrefillTwistBody(BaseModel):
    slip_code: str = Field(min_length=1, max_length=80)
    twist_value: float | None = Field(default=None, gt=0)
    receipt_id: str | None = Field(default=None, min_length=1, max_length=80)
    paper_ejected: bool = True


class ManualMarkBody(BaseModel):
    slip_code: str = Field(min_length=1, max_length=80)
    printed: bool = True  # 人工勾选载荷；服务端一律不认


class LegacyPrintTwistBody(BaseModel):
    slip_code: str
    twist_value: float = Field(gt=0)
    receipt_id: str | None = Field(default=None, min_length=1, max_length=80)
    paper_ejected: bool = True


def _raise_domain(exc: Exception) -> None:
    if isinstance(exc, outbound_svc.SlipNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, outbound_svc.TwistProvenanceError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, outbound_svc.RoleForbiddenError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, outbound_svc.OutboundRuleError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


@router.get("/slips")
def get_slips(_user=Depends(require_user)):
    return {"items": outbound_svc.list_slips()}


@router.post("/sign")
def post_sign(body: SignBody, user=Depends(require_writer)):
    try:
        return outbound_svc.sign_outbound(
            body.lot_id,
            actor=user.get("display_name", "操作员"),
            twist_value=body.twist_value,
            prefill_twist=body.prefill_twist,
        )
    except Exception as exc:  # 领域异常统一映射
        _raise_domain(exc)


@router.post("/prefill-twist")
def post_prefill_twist(body: PrefillTwistBody, user=Depends(require_writer)):
    """预填口（甲）：必须携带本签吐纸回执，事务内原子写入正式捻度栏。"""
    try:
        return outbound_svc.prefill_twist(
            body.slip_code,
            body.twist_value,
            receipt_id=body.receipt_id,
            actor_name=user.get("display_name", "操作员"),
            role=user.get("role", "operator"),
            paper_ejected=body.paper_ejected,
        )
    except Exception as exc:
        _raise_domain(exc)


@router.post("/print-receipt")
def post_print_receipt(body: PrefillTwistBody, user=Depends(require_writer)):
    """打印机吐纸回执回调：与预填口同一原子事务（甲：预填与已印绑定）。"""
    try:
        return outbound_svc.prefill_twist(
            body.slip_code,
            body.twist_value,
            receipt_id=body.receipt_id,
            actor_name=user.get("display_name", "操作员"),
            role=user.get("role", "operator"),
            paper_ejected=body.paper_ejected,
        )
    except Exception as exc:
        _raise_domain(exc)


@router.post("/manual-mark")
def post_manual_mark(body: ManualMarkBody, user=Depends(require_writer)):
    """人工勾选已印：硬闸拒绝，不产生任何标记变更。"""
    try:
        return outbound_svc.manual_mark_printed(body.slip_code, user.get("display_name", "操作员"))
    except Exception as exc:
        _raise_domain(exc)


@router.post("/print-twist")
def post_print_twist(body: LegacyPrintTwistBody, user=Depends(require_writer)):
    """旧捻度写入口：升级为必须附吐纸回执，否则 409；附回执则走同一事务。"""
    try:
        if not body.receipt_id:
            raise outbound_svc.OutboundRuleError(
                "捻度写入必须附带打印机吐纸回执（receipt_id）；未吐纸的签捻度栏保持空白，"
                "请改打 /api/outbound/prefill-twist 或 /api/outbound/print-receipt"
            )
        return outbound_svc.prefill_twist(
            body.slip_code,
            body.twist_value,
            receipt_id=body.receipt_id,
            actor_name=user.get("display_name", "操作员"),
            role=user.get("role", "operator"),
            paper_ejected=body.paper_ejected,
        )
    except Exception as exc:
        _raise_domain(exc)
