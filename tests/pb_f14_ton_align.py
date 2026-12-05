"""peatbriq-14 · 湿吨入塘与晾晒减重同笔对齐（吨账落库）。

夹具「入塘成功减重悬空」：
- 甲：单侧成功留半笔 —— 故障注入减重侧失败，两侧都不得留痕；
- 乙：入塘页显示已对齐实则减重未落 —— 任何时刻状态口径必须与正式栏一致。
"""
from __future__ import annotations

import pytest

from backend import align_flow, store


def _make_draft(client, auth, code="AL-T1", ledger_id=2, wet=42.5, loss=6.5):
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": code,
            "note": "抽查切口",
            "lines": [{"ledger_id": ledger_id, "wet_tons": wet, "loss_tons": loss}],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _raw_conn(client):
    import app as app_mod

    return app_mod.db()


def test_draft_touches_no_formal_columns(client, auth):
    """方案乙：草稿联单期间正式减重栏与入塘账一律不动。"""
    draft = _make_draft(client, auth)
    conn = _raw_conn(client)
    assert store.fetchall(conn, "SELECT * FROM drying_weight_loss") == []
    assert store.fetchall(conn, "SELECT * FROM ton_align_book") == []
    ledger = next(
        l for l in client.get("/api/ledgers", headers=auth).json() if l["id"] == 2
    )
    assert ledger["status"] == "在塘"
    assert draft["status"] == "草稿"


def test_confirm_double_writes_both_sides_atomically(client, auth):
    """正常确认：入塘侧与晾晒减重侧同笔对齐，湿吨-减重=干吨。"""
    draft = _make_draft(client, auth)
    r = client.post(f"/api/align/drafts/{draft['id']}/confirm", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "已对齐"

    state = client.get("/api/align/state", headers=auth).json()
    assert state["balanced"] is True
    assert state["wet_in_tons"] == pytest.approx(42.5)
    assert state["loss_tons"] == pytest.approx(6.5)
    assert state["dry_tons"] == pytest.approx(36.0)
    assert state["dangling_loss_align_ids"] == []
    assert state["dangling_intake_align_ids"] == []
    assert state["unbacked_confirmed_align_ids"] == []
    assert state["mismatches"] == []

    losses = client.get("/api/align/losses", headers=auth).json()
    assert len(losses) == 1
    assert losses[0]["align_id"] == draft["id"]
    assert losses[0]["loss_tons"] == pytest.approx(6.5)

    ledger = next(
        l for l in client.get("/api/ledgers", headers=auth).json() if l["id"] == 2
    )
    assert ledger["status"] == "已入塘"


def test_fault_on_loss_side_leaves_no_half_entry(client, auth, monkeypatch):
    """夹具甲：入塘侧已写、减重侧引爆 —— 必须整体回滚，不留半笔。"""
    draft = _make_draft(client, auth, code="AL-FAULT")
    conn = _raw_conn(client)

    def boom(conn, draft_id, line):
        raise RuntimeError("减重侧落库故障")

    monkeypatch.setattr(align_flow, "FAULT_HOOK", boom)
    with pytest.raises(RuntimeError, match="减重侧"):
        align_flow.confirm_draft(conn, draft["id"], "briquer")

    # 两侧正式栏都为空：无悬空减重，也无悬空入塘
    assert store.fetchall(conn, "SELECT * FROM drying_weight_loss") == []
    assert store.fetchall(conn, "SELECT * FROM ton_align_book") == []
    ledger = store.fetchone(conn, "SELECT * FROM cut_ledgers WHERE id=2")
    assert ledger["status"] == "在塘"
    draft_row = store.fetchone(
        conn, "SELECT * FROM ton_align_drafts WHERE id=?", (draft["id"],)
    )
    assert draft_row["status"] == "草稿"
    # 锁已释放，未留持锁残痕
    assert (
        store.fetchone(
            conn,
            "SELECT * FROM mutex_holders WHERE lock_name=?",
            (align_flow.ALIGN_LOCK,),
        )
        is None
    )

    # 故障恢复后同一张联单仍可正常确认（没有半笔挡路）
    monkeypatch.setattr(align_flow, "FAULT_HOOK", None)
    ok = client.post(f"/api/align/drafts/{draft['id']}/confirm", headers=auth)
    assert ok.status_code == 200, ok.text
    state = client.get("/api/align/state", headers=auth).json()
    assert state["balanced"] is True
    assert state["dangling_loss_align_ids"] == []


def test_no_dangling_even_when_intake_validation_fails(client, auth):
    """减重/湿吨对不上采掘单时拒单，正式栏不动。"""
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-BAD",
            "lines": [{"ledger_id": 2, "wet_tons": 99.9, "loss_tons": 1.0}],
        },
    )
    assert r.status_code == 400
    assert "对不上" in r.json()["detail"]
    conn = _raw_conn(client)
    assert store.fetchall(conn, "SELECT * FROM ton_align_drafts") == []
    assert store.fetchall(conn, "SELECT * FROM drying_weight_loss") == []


def test_loss_cannot_exceed_wet_tons(client, auth):
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-BIGLOSS",
            "lines": [{"ledger_id": 2, "wet_tons": 42.5, "loss_tons": 50.0}],
        },
    )
    assert r.status_code == 400
    assert "减重" in r.json()["detail"]


def test_confirmed_align_cannot_be_reused_for_second_intake(client, auth):
    """已入塘对齐的采掘单不得二次入塘，防止假已入塘重复记账。"""
    draft = _make_draft(client, auth, code="AL-ONCE")
    assert client.post(f"/api/align/drafts/{draft['id']}/confirm", headers=auth).status_code == 200
    again = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-TWICE",
            "lines": [{"ledger_id": 2, "wet_tons": 42.5, "loss_tons": 1.0}],
        },
    )
    assert again.status_code == 400
    assert "在塘" in again.json()["detail"]


def test_multi_line_draft_is_all_or_nothing(client, auth):
    """联单多行：任一行减重侧失败，整张联单两侧都不落。"""
    draft = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-MULTI",
            "lines": [
                {"ledger_id": 2, "wet_tons": 42.5, "loss_tons": 6.5},
                {"ledger_id": 3, "wet_tons": 28.0, "loss_tons": 4.0},
            ],
        },
    )
    assert draft.status_code == 200, draft.text
    conn = _raw_conn(client)
    calls = {"n": 0}

    def boom_on_second(conn, draft_id, line):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("第二行减重侧故障")

    import backend.align_flow as af

    af.FAULT_HOOK = boom_on_second
    try:
        with pytest.raises(RuntimeError, match="第二行"):
            af.confirm_draft(conn, draft.json()["id"], "briquer")
    finally:
        af.FAULT_HOOK = None

    assert store.fetchall(conn, "SELECT * FROM drying_weight_loss") == []
    assert store.fetchall(conn, "SELECT * FROM ton_align_book") == []
    statuses = {
        r["id"]: r["status"]
        for r in store.fetchall(conn, "SELECT id, status FROM cut_ledgers WHERE id IN (2,3)")
    }
    assert statuses == {2: "在塘", 3: "在塘"}


def test_viewer_cannot_confirm(client, auth):
    draft = _make_draft(client, auth, code="AL-RO")
    vt = client.post(
        "/api/login", json={"login_name": "viewer", "password": "peat-demo"}
    ).json()["token"]
    r = client.post(
        f"/api/align/drafts/{draft['id']}/confirm",
        headers={"Authorization": f"Bearer {vt}"},
    )
    assert r.status_code == 401
    state = client.get("/api/align/state", headers=auth).json()
    assert state["confirmed_count"] == 0
