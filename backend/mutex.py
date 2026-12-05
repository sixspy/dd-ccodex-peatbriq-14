"""压砖结批、热值出证与塘晒对齐写口互斥。

锁的获取/释放各自即时提交：SQLite 下未提交的锁行对其它连接不可见，
持锁状态必须先落库才能真正拦住并发写口。业务双写在持锁后的独立事务里
原子提交，任一侧失败整体回滚（不留半笔），锁由持锁人在 finally 释放。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from backend import store

ALIGN_LOCK = "ton_align:pond_dry"

# 写锁被占方持有时，落败工人的 lost 痕迹可能写不进库；
# 进程内回退表保证「落败必留痕」，查询时与库内痕迹合并。
_LOST_FALLBACK: list[dict] = []


def _record_lost(conn, lock_name: str, actor: str, now: datetime) -> None:
    row = {
        "id": None,
        "lock_name": lock_name,
        "actor": actor,
        "outcome": "lost",
        "created_at": now.isoformat(),
    }
    try:
        conn.execute(
            "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
            (lock_name, actor, "lost", now.isoformat()),
        )
        conn.commit()
    except sqlite3.OperationalError:
        # 写锁本身被持锁方占住时，痕迹写不进去；落内存回退，语义不丢。
        conn.rollback()
        _LOST_FALLBACK.append(row)


def acquire(conn, lock_name: str, actor: str, ttl_seconds: int = 120) -> dict:
    now = datetime.now(timezone.utc)
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if held and held["holder"] != actor:
        exp = held.get("expires_at")
        if exp and datetime.fromisoformat(exp) > now:
            _record_lost(conn, lock_name, actor, now)
            raise HTTPException(status_code=409, detail="互斥锁被占用")
    gen = (int(held["generation"]) + 1) if held else 1
    expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
    try:
        conn.execute(
            """
            INSERT INTO mutex_holders(lock_name, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_name) DO UPDATE SET
              holder=excluded.holder,
              generation=excluded.generation,
              expires_at=excluded.expires_at
            """,
            (lock_name, actor, gen, expires),
        )
        conn.execute(
            "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
            (lock_name, actor, "won", now.isoformat()),
        )
        conn.commit()
    except sqlite3.OperationalError as e:
        # 持锁方正在写库（WAL 只允许单一写者）：本次争用落败。
        conn.rollback()
        _record_lost(conn, lock_name, actor, now)
        raise HTTPException(status_code=409, detail="互斥锁被占用") from e
    return {"lock_name": lock_name, "holder": actor, "generation": gen, "expires_at": expires}


def release(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held:
        return {"ok": True}
    if held["holder"] != actor:
        raise HTTPException(status_code=403, detail="非持锁人")
    conn.execute("DELETE FROM mutex_holders WHERE lock_name=?", (lock_name,))
    conn.commit()
    return {"ok": True}


def require_holder(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held or held["holder"] != actor:
        raise HTTPException(status_code=409, detail="未持锁不得写正式行")
    return held


def traces_for(conn, lock_name: str, limit: int = 80) -> list[dict]:
    rows = store.fetchall(
        conn,
        "SELECT * FROM mutex_traces WHERE lock_name=? ORDER BY id DESC LIMIT ?",
        (lock_name, limit),
    )
    fallback = [r for r in _LOST_FALLBACK if r["lock_name"] == lock_name]
    merged = rows + fallback
    return merged[:limit]


def list_state(conn) -> dict:
    return {
        "holders": store.fetchall(conn, "SELECT * FROM mutex_holders"),
        "traces": store.fetchall(
            conn, "SELECT * FROM mutex_traces ORDER BY id DESC LIMIT 80"
        )
        + [r for r in _LOST_FALLBACK][-80:],
    }
