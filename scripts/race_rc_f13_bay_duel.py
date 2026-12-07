#!/usr/bin/env python
"""resincast-13 · 并发双请求对打固化房位入住（race_rc_f13_bay_duel.py）。

用法：
    python scripts/race_rc_f13_bay_duel.py [--sequential] [--rounds N]

两路拿到各自的连接后同时（barrier 对齐）对 BAY-N2 发起入住：
- 恰好一路成功，另一路收到「固化房位已被占用」；
- 正式入住栏只有一行，加热排只对一张工单通电，指标台在固化数 +1 而非 +2；
- 料桶不被抢房预扣。

默认走真线程（每条线程独立 SQLite 连接）；`--sequential` 退化为顺序双请求，
两条路径都必须满足同样的「一成一败」裁决。退出码 0 = 绿，1 = 红。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import actions_svc  # noqa: E402
from backend.casting import jobs as job_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402

READY = "在浇注"


def _seed(path: Path) -> tuple[int, int]:
    bootstrap(path).close()
    conn = connect(path)
    ids = []
    for code in ("RC-DUEL-A0001", "RC-DUEL-B0002"):
        cur = conn.execute(
            """INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             vacuum_kpa, clamp_ok, created_at, updated_at, operator)
            VALUES (?,1,1,1,?,0,500,92,1,'2025-12-07T00:00:00+00:00',
                    '2025-12-07T00:00:00+00:00','cast01')""",
            (code, READY),
        )
        ids.append(int(cur.lastrowid))
    conn.commit()
    conn.close()
    return ids[0], ids[1]


def _enter(path: Path, job_id: int, barrier: threading.Barrier | None) -> tuple:
    conn = connect(path)
    try:
        if barrier is not None:
            barrier.wait(timeout=5)
        actions_svc.enter_curing(conn, job_id, 2, "cast01")
        return ("ok", job_id)
    except RuleError as e:
        return ("rejected", job_id, str(e))
    except (sqlite3.IntegrityError, sqlite3.OperationalError) as e:
        return ("sqlite-error", job_id, str(e))
    finally:
        conn.close()


def _verify(path: Path, outcomes: list[tuple]) -> list[str]:
    fails: list[str] = []
    oks = [o for o in outcomes if o[0] == "ok"]
    losers = [o for o in outcomes if o[0] != "ok"]
    if len(oks) != 1:
        fails.append(f"期望恰好一路成功，实际 {outcomes}")
    if len(losers) != 1:
        fails.append(f"期望恰好一路被驳回，实际 {outcomes}")
    if not oks:
        return fails
    winner = oks[0][1]
    loser = losers[0][1]

    conn = connect(path)
    bay = dict(conn.execute("SELECT * FROM cure_bays WHERE id=2").fetchone())
    heat = dict(conn.execute("SELECT * FROM heat_rows WHERE zone='北排'").fetchone())
    if bay["status"] != "固化中" or bay["current_job_id"] != winner:
        fails.append(f"正式入住栏未落在赢家：{bay}")
    if heat["active_job_id"] != winner:
        fails.append(f"加热排未对赢家通电：{heat}")
    if conn.execute(
        "SELECT COUNT(*) FROM cure_bays WHERE current_job_id = ?", (winner,)
    ).fetchone()[0] != 1:
        fails.append("赢家占用了多个正式房位")
    loser_job = job_svc.get_job(conn, loser)
    if loser_job["status"] != READY or loser_job["bay_id"] is not None:
        fails.append(f"输家正式行被改动：{loser_job['status']} bay={loser_job['bay_id']}")
    if conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status='固化中' AND bay_id=2"
    ).fetchone()[0] != 1:
        fails.append("BAY-N2 落了两张固化中")
    if job_svc.metrics_buckets(conn)["curing"] != 2:
        fails.append("指标台在固化数一次加二")
    remain = dict(conn.execute("SELECT remain_kg FROM resin_pails WHERE id=1").fetchone())[
        "remain_kg"
    ]
    if abs(remain - 132.5) > 1e-6:
        fails.append(f"料桶被抢房预扣：remain={remain}")
    powered = conn.execute(
        "SELECT detail FROM pour_events WHERE event_type='加热排通电'"
    ).fetchall()
    if len(powered) != 1 or job_svc.get_job(conn, winner)["job_code"] not in powered[0]["detail"]:
        fails.append("加热排通电日志不是唯一且缺工单号")
    conn.close()
    return fails


def run(sequential: bool, rounds: int) -> int:
    all_fails: list[str] = []
    for i in range(rounds):
        tmp = Path(tempfile.mkdtemp(prefix="rc-f13-duel-"))
        path = tmp / "duel.db"
        a, b = _seed(path)
        if sequential:
            outcomes = [_enter(path, a, None), _enter(path, b, None)]
        else:
            barrier = threading.Barrier(2)
            out: list[tuple] = []
            lock = threading.Lock()

            def wrapped(job_id: int) -> None:
                res = _enter(path, job_id, barrier)
                with lock:
                    out.append(res)

            ts = [threading.Thread(target=wrapped, args=(j,)) for j in (a, b)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=10)
            outcomes = out
        fails = _verify(path, outcomes)
        if fails:
            all_fails.extend(f"round {i + 1}: {f}" for f in fails)
        print(f"round {i + 1}: {outcomes} -> {'PASS' if not fails else 'FAIL'}")
    if all_fails:
        print("\n".join(all_fails), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--sequential",
        action="store_true",
        help="顺序双请求（无锁环境退化路径）",
    )
    ap.add_argument("--rounds", type=int, default=3)
    args = ap.parse_args()
    return run(args.sequential, max(1, args.rounds))


if __name__ == "__main__":
    raise SystemExit(main())
