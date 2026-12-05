"""塘晒对齐联单：湿吨入塘与晾晒减重同笔对齐。

落库口径（主链路 peatbriq-14）：
- 草稿联单只写 ton_align_drafts / ton_align_lines，正式减重栏 drying_weight_loss
  与入塘对齐账 ton_align_book 在确认前一律不动；
- 确认时在「塘晒对齐锁」内、单一事务里双边原子双写：先入塘侧、后晾晒减重侧，
  任一侧失败整体回滚，两侧都不留半笔，禁止入塘成功减重悬空。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import cut_flow
from backend import store
from backend.mutex import ALIGN_LOCK, acquire, release, traces_for
from backend.policy import PolicyError

# 测试用故障注入点：确认双写过程中、入塘侧已写而减重侧未写时抛错。
# 生产路径恒为 None，仅测试 monkeypatch 后启用。
FAULT_HOOK = None

STATUS_DRAFT = "草稿"
STATUS_CONFIRMED = "已对齐"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_drafts(conn) -> list[dict]:
    return store.fetchall(conn, "SELECT * FROM ton_align_drafts ORDER BY id DESC")


def get_draft(conn, draft_id: int) -> dict | None:
    return store.fetchone(
        conn, "SELECT * FROM ton_align_drafts WHERE id=?", (draft_id,)
    )


def get_lines(conn, draft_id: int) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT al.*, l.ledger_code, l.pit_id, l.status AS ledger_status
        FROM ton_align_lines al
        JOIN cut_ledgers l ON l.id=al.ledger_id
        WHERE al.draft_id=?
        ORDER BY al.id
        """,
        (draft_id,),
    )


def list_losses(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT w.*, l.ledger_code
        FROM drying_weight_loss w
        JOIN cut_ledgers l ON l.id=w.ledger_id
        ORDER BY w.id DESC
        """,
    )


def _validate_lines(conn, lines: list[dict]) -> list[dict]:
    if not lines:
        raise PolicyError("对齐联单须至少一行入塘/减重明细")
    seen: set[int] = set()
    norm: list[dict] = []
    for raw in lines:
        ledger_id = int(raw.get("ledger_id"))
        if ledger_id in seen:
            raise PolicyError(f"采掘单 {ledger_id} 在同一联单内重复")
        seen.add(ledger_id)
        ledger = cut_flow.get_ledger(conn, ledger_id)
        if not ledger:
            raise LookupError(f"采掘单不存在: {ledger_id}")
        wet = float(raw.get("wet_tons"))
        loss = float(raw.get("loss_tons"))
        if wet <= 0:
            raise PolicyError("入塘湿吨须为正")
        if loss < 0:
            raise PolicyError("晾晒减重不得为负")
        if loss > wet + 1e-9:
            raise PolicyError("晾晒减重不得超过入塘湿吨")
        if abs(wet - float(ledger["wet_tons"])) > 1e-6:
            raise PolicyError(
                f"联单湿吨 {wet} 与采掘单 {ledger['ledger_code']} 湿吨 "
                f"{ledger['wet_tons']} 对不上"
            )
        if ledger["status"] != "在塘":
            raise PolicyError(
                f"采掘单 {ledger['ledger_code']} 状态为{ledger['status']}，须在塘方可入塘对齐"
            )
        norm.append(
            {
                "ledger_id": ledger_id,
                "wet_tons": round(wet, 6),
                "loss_tons": round(loss, 6),
                "dry_tons": round(wet - loss, 6),
            }
        )
    return norm


def open_draft(
    conn,
    *,
    align_code: str,
    lines: list[dict],
    note: str,
    actor: str,
) -> dict:
    norm = _validate_lines(conn, lines)
    dup = store.fetchone(
        conn, "SELECT id FROM ton_align_drafts WHERE align_code=?", (align_code,)
    )
    if dup:
        raise PolicyError("对齐联单号已存在")
    now = _now()
    cur = conn.execute(
        """INSERT INTO ton_align_drafts(align_code, status, confirmed_at, operator, note, created_at)
           VALUES (?,?,?,?,?,?)""",
        (align_code, STATUS_DRAFT, "", actor, note, now),
    )
    draft_id = cur.lastrowid
    for ln in norm:
        conn.execute(
            """INSERT INTO ton_align_lines(draft_id, ledger_id, wet_tons, loss_tons, dry_tons)
               VALUES (?,?,?,?,?)""",
            (draft_id, ln["ledger_id"], ln["wet_tons"], ln["loss_tons"], ln["dry_tons"]),
        )
    store.write_journal(
        conn,
        actor,
        "align.draft",
        f"align_draft:{draft_id}",
        {"align_code": align_code, "lines": len(norm)},
    )
    conn.commit()
    return get_draft(conn, draft_id)


def _write_intake_side(conn, *, align_id: int, ln: dict, actor: str, now: str) -> None:
    """入塘侧：采掘单状态转「已入塘」，入塘对齐账记湿吨行。"""
    conn.execute(
        "UPDATE cut_ledgers SET status='已入塘' WHERE id=? AND status='在塘'",
        (ln["ledger_id"],),
    )
    moved = store.fetchone(
        conn, "SELECT status FROM cut_ledgers WHERE id=?", (ln["ledger_id"],)
    )
    if not moved or moved["status"] != "已入塘":
        raise PolicyError("入塘侧记账失败：采掘单状态未翻转")
    conn.execute(
        """INSERT INTO ton_align_book(align_id, ledger_id, side, tons, operator, created_at)
           VALUES (?,?, '入塘', ?, ?, ?)""",
        (align_id, ln["ledger_id"], ln["wet_tons"], actor, now),
    )


def _write_loss_side(conn, *, align_id: int, ln: dict, actor: str, now: str) -> None:
    """晾晒减重侧：正式减重栏落账，入塘对齐账记减重/干吨行。"""
    conn.execute(
        """INSERT INTO drying_weight_loss(
             align_id, ledger_id, wet_tons, loss_tons, dry_tons, operator, created_at
           ) VALUES (?,?,?,?,?,?,?)""",
        (
            align_id,
            ln["ledger_id"],
            ln["wet_tons"],
            ln["loss_tons"],
            ln["dry_tons"],
            actor,
            now,
        ),
    )
    conn.execute(
        """INSERT INTO ton_align_book(align_id, ledger_id, side, tons, operator, created_at)
           VALUES (?, ?, '减重', ?, ?, ?)""",
        (align_id, ln["ledger_id"], -ln["loss_tons"], actor, now),
    )
    conn.execute(
        """INSERT INTO ton_align_book(align_id, ledger_id, side, tons, operator, created_at)
           VALUES (?, ?, '干吨', ?, ?, ?)""",
        (align_id, ln["ledger_id"], ln["dry_tons"], actor, now),
    )


def confirm_draft(conn, draft_id: int, actor: str) -> dict:
    draft = get_draft(conn, draft_id)
    if not draft:
        raise LookupError("对齐联单不存在")
    if draft["status"] != STATUS_DRAFT:
        raise PolicyError("联单已确认，禁止重复对齐")
    lines = get_lines(conn, draft_id)

    # 先争「塘晒对齐锁」，再在锁内复核：并发确认的落败方拿到明确的 409，
    # 不会走到任何业务写口，也就不可能留下半笔。
    acquire(conn, ALIGN_LOCK, actor)
    try:
        held = get_draft(conn, draft_id)
        if not held or held["status"] != STATUS_DRAFT:
            raise PolicyError("联单状态已变化，禁止重复对齐")
        # 确认前再校验一次，防止草稿期间采掘单被改动。
        _validate_lines(
            conn,
            [
                {
                    "ledger_id": ln["ledger_id"],
                    "wet_tons": ln["wet_tons"],
                    "loss_tons": ln["loss_tons"],
                }
                for ln in lines
            ],
        )
        now = _now()
        for ln in lines:
            _write_intake_side(
                conn,
                align_id=draft_id,
                ln=ln,
                actor=actor,
                now=now,
            )
            if FAULT_HOOK is not None:
                FAULT_HOOK(conn, draft_id, ln)
            _write_loss_side(
                conn,
                align_id=draft_id,
                ln=ln,
                actor=actor,
                now=now,
            )
        conn.execute(
            "UPDATE ton_align_drafts SET status=?, confirmed_at=?, operator=? WHERE id=?",
            (STATUS_CONFIRMED, now, actor, draft_id),
        )
        store.write_journal(
            conn,
            actor,
            "align.confirm",
            f"align_draft:{draft_id}",
            {"align_code": draft["align_code"], "lines": len(lines)},
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        # 锁获取即时落库、独立于业务事务；业务回滚不留半笔，锁由持锁人释放。
        release(conn, ALIGN_LOCK, actor)
    return get_draft(conn, draft_id)


def align_state(conn) -> dict:
    """对账页口径：草稿/正式双边账与悬空检查。"""
    drafts = list_drafts(conn)
    losses = list_losses(conn)
    book = store.fetchall(conn, "SELECT * FROM ton_align_book ORDER BY id")
    confirmed = [d for d in drafts if d["status"] == STATUS_CONFIRMED]
    pending = [d for d in drafts if d["status"] == STATUS_DRAFT]

    aligned_ids = {d["id"] for d in confirmed}
    loss_align_ids = {w["align_id"] for w in losses}
    intake_align_ids = {
        b["align_id"] for b in book if b["side"] == "入塘"
    }

    # 悬空口径：
    # - 减重栏有行、联单却没确认 → 假已减重；
    # - 入塘账有行、正式减重栏缺行 → 入塘成功减重悬空（页面显示已对齐实则减重未落）。
    dangling_loss = sorted(loss_align_ids - aligned_ids)
    dangling_intake = sorted(intake_align_ids - loss_align_ids)
    unbacked_confirmed = sorted(
        aid for aid in aligned_ids if aid not in loss_align_ids or aid not in intake_align_ids
    )

    wet_in = sum(
        float(b["tons"]) for b in book if b["side"] == "入塘"
    )
    loss_out = sum(
        -float(b["tons"]) for b in book if b["side"] == "减重"
    )
    dry_keep = sum(
        float(b["tons"]) for b in book if b["side"] == "干吨"
    )
    balanced = abs((wet_in - loss_out) - dry_keep) < 1e-6

    mismatches: list[dict] = []
    for aid in sorted(aligned_ids):
        rows = [b for b in book if b["align_id"] == aid]
        sides = {r["side"] for r in rows}
        if not {"入塘", "减重", "干吨"}.issubset(sides):
            mismatches.append({"align_id": aid, "reason": "双边账缺侧", "sides": sorted(sides)})
            continue
        w = sum(float(r["tons"]) for r in rows if r["side"] == "入塘")
        lo = sum(-float(r["tons"]) for r in rows if r["side"] == "减重")
        dr = sum(float(r["tons"]) for r in rows if r["side"] == "干吨")
        if abs((w - lo) - dr) > 1e-6:
            mismatches.append(
                {"align_id": aid, "reason": "湿吨-减重≠干吨", "wet": w, "loss": lo, "dry": dr}
            )

    return {
        "drafts": drafts,
        "lines": {d["id"]: get_lines(conn, d["id"]) for d in drafts},
        "losses": losses,
        "book": book[-80:],
        "pending_count": len(pending),
        "confirmed_count": len(confirmed),
        "wet_in_tons": round(wet_in, 3),
        "loss_tons": round(loss_out, 3),
        "dry_tons": round(dry_keep, 3),
        "balanced": balanced,
        "dangling_loss_align_ids": dangling_loss,
        "dangling_intake_align_ids": dangling_intake,
        "unbacked_confirmed_align_ids": unbacked_confirmed,
        "mismatches": mismatches,
        "lock_traces": traces_for(conn, ALIGN_LOCK),
    }


def align_board(conn) -> dict:
    state = align_state(conn)
    return {
        "pending_count": state["pending_count"],
        "confirmed_count": state["confirmed_count"],
        "wet_in_tons": state["wet_in_tons"],
        "loss_tons": state["loss_tons"],
        "dry_tons": state["dry_tons"],
        "balanced": state["balanced"],
        "dangling_count": len(state["dangling_loss_align_ids"])
        + len(state["dangling_intake_align_ids"])
        + len(state["unbacked_confirmed_align_ids"]),
    }
