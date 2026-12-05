"""peatbriq-14 · 海市蜃楼对齐：假已入塘、假已减重、假联单齐分红。

对账页口径必须戳破三类假象：
1. 减重栏有行但联单未确认（假已减重 / 入塘成功减重悬空的镜像）；
2. 联单显示已对齐但缺任一侧正式栏（假联单、入塘页显示已对齐实则减重未落）；
3. 湿吨-减重≠干吨 的假双边账。
"""
from __future__ import annotations

from datetime import datetime, timezone


def _conn(client):
    import app as app_mod

    return app_mod.db()


def _seed_confirmed(client, auth, code="AL-M1", ledger_id=2, wet=42.5, loss=6.5):
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": code,
            "lines": [{"ledger_id": ledger_id, "wet_tons": wet, "loss_tons": loss}],
        },
    )
    assert r.status_code == 200, r.text
    draft_id = r.json()["id"]
    assert client.post(
        f"/api/align/drafts/{draft_id}/confirm", headers=auth
    ).status_code == 200
    return draft_id


def test_clean_state_has_no_mirage(client, auth):
    _seed_confirmed(client, auth)
    state = client.get("/api/align/state", headers=auth).json()
    assert state["balanced"] is True
    assert state["mismatches"] == []
    assert state["dangling_loss_align_ids"] == []
    assert state["dangling_intake_align_ids"] == []
    assert state["unbacked_confirmed_align_ids"] == []
    board = client.get("/api/dashboard", headers=auth).json()["align"]
    assert board["balanced"] is True
    assert board["dangling_count"] == 0


def test_fabricated_loss_without_confirm_is_flagged(client, auth):
    """假已减重：直插正式减重栏，但联单仍是草稿 —— 对账必须报悬空减重。"""
    draft = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-GHOST-LOSS",
            "lines": [{"ledger_id": 2, "wet_tons": 42.5, "loss_tons": 6.5}],
        },
    ).json()
    conn = _conn(client)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO drying_weight_loss(
             align_id, ledger_id, wet_tons, loss_tons, dry_tons, operator, created_at
           ) VALUES (?,?,?,?,?,?,?)""",
        (draft["id"], 2, 42.5, 6.5, 36.0, "ghost", now),
    )
    conn.commit()

    state = client.get("/api/align/state", headers=auth).json()
    assert draft["id"] in state["dangling_loss_align_ids"]
    board = client.get("/api/dashboard", headers=auth).json()["align"]
    assert board["dangling_count"] >= 1
    # 草稿联单不得计入已对齐
    assert draft["id"] not in [d["id"] for d in state["drafts"] if d["status"] == "已对齐"]


def test_confirmed_draft_without_formal_sides_is_flagged(client, auth):
    """假联单齐分红：联单被改成已对齐，却没有入塘账与减重栏。"""
    draft = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-GHOST-DRAFT",
            "lines": [{"ledger_id": 2, "wet_tons": 42.5, "loss_tons": 6.5}],
        },
    ).json()
    conn = _conn(client)
    conn.execute(
        "UPDATE ton_align_drafts SET status=?, confirmed_at=? WHERE id=?",
        ("已对齐", datetime.now(timezone.utc).isoformat(), draft["id"]),
    )
    conn.commit()

    state = client.get("/api/align/state", headers=auth).json()
    assert draft["id"] in state["unbacked_confirmed_align_ids"]
    mismatch_ids = [m["align_id"] for m in state["mismatches"]]
    assert draft["id"] in mismatch_ids


def test_intake_side_only_is_flagged_as_mirage(client, auth):
    """入塘页显示已对齐实则减重未落：只有入塘账，没有正式减重栏。"""
    draft_id = _seed_confirmed(client, auth, code="AL-KEEP", ledger_id=2)
    conn = _conn(client)
    # 再人为造一笔只有入塘侧的「半笔对齐」
    draft2 = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-HALF",
            "lines": [{"ledger_id": 3, "wet_tons": 28.0, "loss_tons": 4.0}],
        },
    ).json()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE ton_align_drafts SET status='已对齐', confirmed_at=? WHERE id=?",
        (now, draft2["id"]),
    )
    conn.execute(
        """INSERT INTO ton_align_book(align_id, ledger_id, side, tons, operator, created_at)
           VALUES (?, ?, '入塘', ?, ?, ?)""",
        (draft2["id"], 3, 28.0, "ghost", now),
    )
    conn.commit()

    state = client.get("/api/align/state", headers=auth).json()
    assert draft2["id"] in state["dangling_intake_align_ids"]
    assert draft2["id"] in state["unbacked_confirmed_align_ids"]
    # 正常联单不受牵连
    losses = [w for w in state["losses"] if w["align_id"] == draft_id]
    assert len(losses) == 1


def test_unbalanced_double_entry_is_flagged(client, auth):
    """假双边账：两侧行都在，但湿吨-减重≠干吨。"""
    draft_id = _seed_confirmed(client, auth, code="AL-SUM", ledger_id=2)
    conn = _conn(client)
    conn.execute(
        "UPDATE drying_weight_loss SET dry_tons=999.0 WHERE align_id=?",
        (draft_id,),
    )
    # 同步把账上干吨行改坏，制造对不上的同笔
    conn.execute(
        "UPDATE ton_align_book SET tons=999.0 WHERE align_id=? AND side='干吨'",
        (draft_id,),
    )
    conn.commit()

    state = client.get("/api/align/state", headers=auth).json()
    hit = next(m for m in state["mismatches"] if m["align_id"] == draft_id)
    assert hit["reason"] == "湿吨-减重≠干吨"
    assert state["balanced"] is False


def test_draft_lines_always_match_ledger_wet_tons(client, auth):
    """假已入塘防护：联单行湿吨与采掘单湿吨对不上时拒绝建草稿。"""
    r = client.post(
        "/api/align/drafts",
        headers=auth,
        json={
            "align_code": "AL-FAKE-WET",
            "lines": [{"ledger_id": 2, "wet_tons": 1.0, "loss_tons": 0.1}],
        },
    )
    assert r.status_code == 400
    assert "对不上" in r.json()["detail"]


def test_journal_records_draft_and_confirm_as_same_chain(client, auth):
    """留痕：草稿与确认事件可按同一联单主体串起来。"""
    draft_id = _seed_confirmed(client, auth, code="AL-AUDIT")
    journal = client.get("/api/journal", headers=auth).json()
    subjects = {j["subject"]: j["verb"] for j in journal}
    assert subjects.get(f"align_draft:{draft_id}") == "align.draft"
    assert subjects.get(f"align_draft:{draft_id}")
    verbs = [j["verb"] for j in journal if j["subject"] == f"align_draft:{draft_id}"]
    assert verbs == ["align.confirm", "align.draft"]
