"""race_pb_f14_align · 塘晒对齐锁并发争用脚本。

独立临时库、每线程独立连接，并发确认同一对齐联单，验证：
- 双对齐不得双成，恰好一次入塘+减重双边落账；
- 落败方只留 lost 痕迹，无半笔、无悬空；
- 锁最终释放，对账口径平衡。

用法：python scripts/race_pb_f14_align.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from backend import align_flow, identity, mutex, store  # noqa: E402


class RaceFailure(RuntimeError):
    pass


def _fresh_db() -> tuple:
    fd, path = tempfile.mkstemp(prefix="race_pb_f14_", suffix=".db")
    os.close(fd)
    conn = store.bootstrap(Path(path))
    identity.ensure_demo_staff(conn)
    conn.commit()
    return conn, path


def _make_draft(conn, code: str, ledger_id: int = 2, wet: float = 42.5, loss: float = 6.5) -> int:
    draft = align_flow.open_draft(
        conn,
        align_code=code,
        lines=[{"ledger_id": ledger_id, "wet_tons": wet, "loss_tons": loss}],
        note="race 脚本",
        actor="briquer",
    )
    return draft["id"]


def race_same_draft(workers: int = 4) -> None:
    """同一联单 N 路并发确认：只准一路成功。"""
    import backend.align_flow as af

    conn, path = _fresh_db()
    draft_id = _make_draft(conn, "RACE-SAME")
    outcomes: list[tuple[str, str]] = []
    start = threading.Barrier(workers)
    lock_visible = threading.Event()
    hold = threading.Event()

    # 撑开持锁窗口：首位工人入塘侧已写、减重侧未写时持锁等待，
    # 迫使其余工人在锁上真实落败，再放行完成原子双写。
    def block_hook(conn, did, line):
        lock_visible.set()
        hold.wait(timeout=10)

    def worker(idx: int) -> None:
        # 每个工人一条独立连接，模拟真实多请求
        wconn = store.open_db(Path(path))
        actor = f"racer-{idx}"
        start.wait()
        if idx != 0:
            # 等首位工人确实持锁后再发起争用，保证走锁冲突路径
            lock_visible.wait(timeout=10)
            time.sleep(0.15)
        try:
            align_flow.confirm_draft(wconn, draft_id, actor)
            outcomes.append((actor, "won"))
        except HTTPException as e:
            outcomes.append((actor, f"locked:{e.status_code}"))
        except Exception as e:  # noqa: BLE001
            outcomes.append((actor, f"err:{type(e).__name__}"))
        finally:
            wconn.close()

    af.FAULT_HOOK = block_hook
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    try:
        for t in threads:
            t.start()
        lock_visible.wait(timeout=10)
        time.sleep(0.2 + 0.15 * workers)  # 等所有落败工人完成争用
        hold.set()
        for t in threads:
            t.join(timeout=15)
    finally:
        af.FAULT_HOOK = None

    wins = [a for a, r in outcomes if r == "won"]
    if len(wins) != 1:
        raise RaceFailure(f"双对齐双成/全败：{outcomes}")
    losses = store.fetchall(conn, "SELECT * FROM drying_weight_loss")
    if len(losses) != 1 or losses[0]["align_id"] != draft_id:
        raise RaceFailure(f"正式减重栏异常：{losses}")
    book = store.fetchall(conn, "SELECT * FROM ton_align_book")
    if {b["side"] for b in book} != {"入塘", "减重", "干吨"} or len(book) != 3:
        raise RaceFailure(f"双边账缺侧或重复：{book}")
    holder = store.fetchone(
        conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (align_flow.ALIGN_LOCK,)
    )
    if holder is not None:
        raise RaceFailure(f"锁残留：{holder}")
    state = align_flow.align_state(conn)
    if not state["balanced"] or state["dangling_loss_align_ids"] or state["dangling_intake_align_ids"]:
        raise RaceFailure(f"对账不平/悬空：{state}")
    lost = [t for t in mutex.traces_for(conn, align_flow.ALIGN_LOCK) if t["outcome"] == "lost"]
    if len(lost) != workers - 1:
        raise RaceFailure(f"落败痕迹数 {len(lost)} ≠ {workers - 1}")
    print(f"[same-draft] {workers} 路争用 → 唯一胜者 {wins[0]}，落败 {workers - 1} 路仅留 lost，双边账平衡")
    conn.close()
    os.unlink(path)


def race_distinct_drafts() -> None:
    """不同联单并发：锁串行化，最终全部对齐且无交叉半笔。"""
    conn, path = _fresh_db()
    specs = [(2, 42.5, 6.5), (3, 28.0, 4.0)]
    ids = [
        _make_draft(conn, f"RACE-DIST-{i}", ledger_id=lid, wet=wet, loss=loss)
        for i, (lid, wet, loss) in enumerate(specs)
    ]
    results: list[tuple[int, str]] = []
    barrier = threading.Barrier(2)

    def worker(idx: int, actor: str) -> None:
        wconn = store.open_db(Path(path))
        barrier.wait()
        try:
            align_flow.confirm_draft(wconn, ids[idx], actor)
            results.append((idx, "won"))
        except Exception as e:  # noqa: BLE001
            results.append((idx, f"err:{type(e).__name__}"))
        finally:
            wconn.close()

    t0 = threading.Thread(target=worker, args=(0, "briquer"))
    t1 = threading.Thread(target=worker, args=(1, "rival"))
    t0.start()
    time.sleep(0.05)
    t1.start()
    t0.join(timeout=15)
    t1.join(timeout=15)

    if sorted(r[1] for r in results) != ["won", "won"]:
        raise RaceFailure(f"串行化后存在失败：{results}")
    state = align_flow.align_state(conn)
    if state["confirmed_count"] != 2 or not state["balanced"]:
        raise RaceFailure(f"联单未全部对齐：{state}")
    if state["dangling_loss_align_ids"] or state["dangling_intake_align_ids"] or state["mismatches"]:
        raise RaceFailure(f"出现悬空/错账：{state}")
    print(f"[distinct] 两张联单经塘晒对齐锁串行，全部双边落账，湿 {state['wet_in_tons']} / 减 {state['loss_tons']} / 干 {state['dry_tons']}")
    conn.close()
    os.unlink(path)


def main() -> int:
    try:
        race_same_draft()
        race_distinct_drafts()
    except RaceFailure as e:
        print(f"RACE-FAIL: {e}", file=sys.stderr)
        return 1
    print("RACE-OK: 塘晒对齐锁争用无双成、无半笔、无悬空")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
