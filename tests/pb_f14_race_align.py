"""peatbriq-14 · 塘晒对齐锁争用：双对齐不得双成。

同一张草稿联单的确认是双边原子写，并发两次确认至多一次成功：
- 持锁方完成入塘+减重双写；
- 落败方只记 lost 痕迹，不得留下任何半笔，不得翻状态。
"""
from __future__ import annotations

import threading
import time

import pytest

from backend import align_flow, mutex, store


def _conn(client):
    import app as app_mod

    return app_mod.db()


def _draft(client, auth, code="AL-RACE", ledger_id=2, wet=42.5, loss=6.5):
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": code,
            "lines": [{"ledger_id": ledger_id, "wet_tons": wet, "loss_tons": loss}],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


class _Blocker:
    """在持锁事务中段卡住，给第二个工人争锁窗口。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()


def test_parallel_confirm_only_one_wins(client, auth):
    conn = _conn(client)
    draft_id = _draft(client, auth)
    blocker = _Blocker()
    outcomes: list[tuple[str, object]] = []

    def hook(conn, did, line):
        blocker.entered.set()
        blocker.release.wait(timeout=5)

    def worker_a():
        import backend.align_flow as af

        af.FAULT_HOOK = hook
        try:
            af.confirm_draft(conn, draft_id, "briquer")
            outcomes.append(("a", "ok"))
        except Exception as e:  # noqa: BLE001 - 争用结果需要原样记录
            outcomes.append(("a", type(e).__name__))
        finally:
            af.FAULT_HOOK = None

    def worker_b():
        # 等 A 持锁并进入双写中段再争
        blocker.entered.wait(timeout=5)
        try:
            align_flow.confirm_draft(conn, draft_id, "rival")
            outcomes.append(("b", "ok"))
        except Exception as e:  # noqa: BLE001
            outcomes.append(("b", type(e).__name__))
        finally:
            blocker.release.set()

    t1 = threading.Thread(target=worker_a)
    t2 = threading.Thread(target=worker_b)
    t1.start()
    time.sleep(0.1)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(outcomes) == 2
    result = dict(outcomes)
    oks = [k for k, v in outcomes if v == "ok"]
    assert len(oks) == 1, f"双对齐双成: {outcomes}"
    # 落败方拿到的是 409 互斥冲突（HTTPException）
    assert set(result.values()) & {"HTTPException"}

    # 只落一套双边账
    losses = store.fetchall(conn, "SELECT * FROM drying_weight_loss")
    assert len(losses) == 1
    assert losses[0]["align_id"] == draft_id
    book = store.fetchall(conn, "SELECT * FROM ton_align_book")
    sides = {b["side"] for b in book}
    assert sides == {"入塘", "干吨", "减重"}
    assert len(book) == 3

    draft = store.fetchone(conn, "SELECT * FROM ton_align_drafts WHERE id=?", (draft_id,))
    assert draft["status"] == "已对齐"
    ledger = store.fetchone(conn, "SELECT * FROM cut_ledgers WHERE id=2")
    assert ledger["status"] == "已入塘"

    # 锁痕迹：一 won 一 lost，且锁最终释放
    traces = mutex.traces_for(conn, align_flow.ALIGN_LOCK)
    trace_outcomes = {t["outcome"] for t in traces}
    assert "won" in trace_outcomes
    assert "lost" in trace_outcomes
    assert (
        store.fetchone(
            conn,
            "SELECT * FROM mutex_holders WHERE lock_name=?",
            (align_flow.ALIGN_LOCK,),
        )
        is None
    )


def test_lock_serializes_two_distinct_drafts(client, auth):
    """两张联单串行争同一把锁：持锁期间第二张被挡，放锁后顺序成功，无交叉半笔。"""
    conn = _conn(client)
    d1 = _draft(client, auth, code="AL-S1", ledger_id=2)
    d2 = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-S2",
            "lines": [{"ledger_id": 3, "wet_tons": 28.0, "loss_tons": 4.0}],
        },
    ).json()["id"]

    # 工人 A 持锁未放：B 对另一张联单的确认也必须被锁挡下
    mutex.acquire(conn, align_flow.ALIGN_LOCK, "briquer")
    conn.commit()
    blocked: list[str] = []
    t = threading.Thread(
        target=lambda: _attempt(blocked, conn, d2, "rival")
    )
    t.start()
    t.join(timeout=10)
    assert blocked == ["HTTPException"], blocked
    # 被挡期间没有任何业务行
    assert store.fetchall(conn, "SELECT * FROM drying_weight_loss") == []
    assert store.fetchall(conn, "SELECT * FROM ton_align_book") == []

    mutex.release(conn, align_flow.ALIGN_LOCK, "briquer")
    conn.commit()

    # 放锁后两张联单按顺序确认，双边账齐全
    assert align_flow.confirm_draft(conn, d1, "briquer")["status"] == "已对齐"
    assert align_flow.confirm_draft(conn, d2, "rival")["status"] == "已对齐"

    state = client.get("/api/align/state", headers=auth).json()
    assert state["balanced"] is True
    assert state["confirmed_count"] == 2
    assert state["dangling_loss_align_ids"] == []
    assert len(state["losses"]) == 2
    traces = mutex.traces_for(conn, align_flow.ALIGN_LOCK)
    assert any(x["outcome"] == "lost" and x["actor"] == "rival" for x in traces)


def _attempt(sink, conn, draft_id, actor):
    try:
        align_flow.confirm_draft(conn, draft_id, actor)
        sink.append("ok")
    except Exception as e:  # noqa: BLE001
        sink.append(type(e).__name__)


def test_lost_race_writes_no_business_rows(client, auth):
    """落败工人除 lost 痕迹外不得有任何业务写入。"""
    conn = _conn(client)
    draft_id = _draft(client, auth, code="AL-LOST")
    before_book = len(store.fetchall(conn, "SELECT * FROM ton_align_book"))
    before_loss = len(store.fetchall(conn, "SELECT * FROM drying_weight_loss"))

    # rival 先抢锁，briquer 再确认必败
    mutex.acquire(conn, align_flow.ALIGN_LOCK, "rival")
    conn.commit()
    with pytest.raises(Exception):
        align_flow.confirm_draft(conn, draft_id, "briquer")

    assert len(store.fetchall(conn, "SELECT * FROM ton_align_book")) == before_book
    assert len(store.fetchall(conn, "SELECT * FROM drying_weight_loss")) == before_loss
    draft = store.fetchone(conn, "SELECT * FROM ton_align_drafts WHERE id=?", (draft_id,))
    assert draft["status"] == "草稿"
    lost = [
        t
        for t in mutex.traces_for(conn, align_flow.ALIGN_LOCK)
        if t["actor"] == "briquer" and t["outcome"] == "lost"
    ]
    assert lost, "落败争用必须留 lost 痕迹"

    #  rival 放锁后原联单仍可正常确认
    mutex.release(conn, align_flow.ALIGN_LOCK, "rival")
    conn.commit()
    ok = client.post(f"/api/align/drafts/{draft_id}/confirm", headers=auth)
    assert ok.status_code == 200, ok.text
