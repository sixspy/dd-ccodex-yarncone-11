"""登录、会话与角色鉴权。

角色口径（yc_f11）：
- ``operator`` 出库/络筒岗：可盖签、提交吐纸回执预填；
- ``printer`` 打印岗：可提交打印机吐纸回执（与出库账号可以不是同一人）；
- ``reader`` 只读巡检：只能读，不能预填/盖签/回执（403）。

会话存内存（与原实现一致）；鉴权过期/伪造令牌一律 401，
且不得用其他已印批的回执顶替（回执归属在校验层强制）。
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import Depends, HTTPException, Request, Response

from backend.config import LOGIN_PASS, LOGIN_USER, SESSION_COOKIE
from backend.db import session

_sessions: dict[str, dict[str, Any]] = {}

# (username, password, display_name, role)
SEED_USERS: list[tuple[str, str, str, str]] = [
    (LOGIN_USER, LOGIN_PASS, "络筒一线", "operator"),
    ("out01", "out01", "出库员·周敏", "operator"),
    ("print01", "print01", "打印岗·老陈", "printer"),
    ("read01", "read01", "只读巡检", "reader"),
]


def ensure_seed_users() -> None:
    """幂等种子化全部账号（含角色）。"""
    with session() as conn:
        for username, password, display_name, role in SEED_USERS:
            row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO users(username,password,display_name,role) VALUES(?,?,?,?)",
                    (username, password, display_name, role),
                )
            else:
                # 旧库升级：补齐角色与展示名，不改动口令
                conn.execute(
                    "UPDATE users SET role=COALESCE(NULLIF(role,''), ?), display_name=? "
                    "WHERE username=?",
                    (role, display_name, username),
                )


def ensure_seed_user() -> None:
    """兼容 seed_loader / 启动钩子的旧入口。"""
    ensure_seed_users()


def login(username: str, password: str, response: Response) -> dict[str, Any]:
    with session() as conn:
        row = conn.execute(
            "SELECT username,password,display_name,role FROM users WHERE username=?",
            (username,),
        ).fetchone()
    if row is None or row["password"] != password:
        raise HTTPException(status_code=401, detail="账号或口令不符")
    token = secrets.token_urlsafe(24)
    _sessions[token] = {
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"] or "operator",
    }
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax")
    return {
        "ok": True,
        "display_name": row["display_name"],
        "role": row["role"] or "operator",
        "username": row["username"],
    }


def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


def current_user(request: Request) -> dict[str, Any]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or token not in _sessions:
        raise HTTPException(status_code=401, detail="请先登录或会话已过期")
    return _sessions[token]


def require_user(request: Request) -> dict[str, Any]:
    return current_user(request)


def require_writer(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """只读账号禁止任何出库写操作（预填/盖签/回执/人工标记）。"""
    if user.get("role") == "reader":
        raise HTTPException(status_code=403, detail="只读账号不能预填或改写出库签")
    return user
