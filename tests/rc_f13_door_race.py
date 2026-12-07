"""resincast-13 · 争用：双路无锁抢同一北排房位，须一成一败且不双写。

甲/乙两种写法各自独立，入住账不混用；此文件只按「双路恰好一成一败」验收争用面。

默认走真并发（两线程 barrier 对打同一 SQLite 库）；被环境拦截 sqlite 跨线程
连接时退化为顺序双请求——两条路径都得断言「一成一败且不双写」。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from backend import actions_svc
from backend.casting import jobs as job_svc
from backend.db import bootstrap, connect
from backend.rules import RuleError


def _fresh(tmp_path, name: str) -> Path:
    p = tmp_path / name
    conn = bootstrap(p)
    conn.close()
    return p


def _seed_two_ready(path: Path) -> tuple[int, int]:
    conn = connect(path)
    ids = []
    for code in ("RC-F13-RACE-0001", "RC-F13-RACE-0002"):
        cur = conn.execute(
            """INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             vacuum_kpa, clamp_ok, created_at, updated_at, operator)
            VALUES (?,1,1,1,'在浇注',0,500,92,1,
                    '2025-12-07T00:00:00+00:00','2025-12-07T00:00:00+00:00','cast01')""",
            (code,),
        )
        ids.append(int(cur.lastrowid))
    conn.commit()
    conn.close()
    return ids[0], ids[1]


def _enter_in_thread(path: Path, job_id: int, barrier, out: list):
    conn = connect(path)
    try:
        barrier.wait(timeout=5)
        actions_svc.enter_curing(conn, job_id, 2, "cast01")
        out.append(("ok", job_id))
    except RuleError as e:
        out.append(("rule", job_id, str(e)))
    except (sqlite3.IntegrityError, sqlite3.OperationalError) as e:
        out.append(("sqlite", job_id, str(e)))
    finally:
        conn.close()


def _assert_single_winner(path: Path, out: list):
    oks = [o for o in out if o[0] == "ok"]
    losers = [o for o in out if o[0] != "ok"]
    assert len(oks) == 1, f"同房位不得双入住：{out}"
    assert len(losers) == 1, f"另一路须明确驳回：{out}"
    winner, loser = oks[0][1], losers[0][1]

    conn = connect(path)
    bay = dict(conn.execute("SELECT * FROM cure_bays WHERE id=2").fetchone())
    assert bay["status"] == "固化中"
    assert bay["current_job_id"] == winner
    heat = dict(conn.execute("SELECT * FROM heat_rows WHERE zone='北排'").fetchone())
    assert heat["active_job_id"] == winner
    assert job_svc.get_job(conn, winner)["status"] == "固化中"
    loser_job = job_svc.get_job(conn, loser)
    assert loser_job["status"] == "在浇注"
    assert loser_job["bay_id"] is None
    assert conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status='固化中' AND bay_id=2"
    ).fetchone()[0] == 1
    # 料桶不因抢房预扣
    assert dict(conn.execute("SELECT remain_kg FROM resin_pails WHERE id=1").fetchone())[
        "remain_kg"
    ] == pytest.approx(132.5)
    # 指标台在固化数不得一次加二：种子 1 张 + 赢家 1 张
    assert job_svc.metrics_buckets(conn)["curing"] == 2
    conn.close()


def test_dual_lane_race_widened_window(tmp_path, monkeypatch):
    """把「查空房 → 写入住」的窗口放大：旧写法两路都会成功，修复后只许一成一败。"""
    from backend.cure import bays as bay_svc

    real_detail = bay_svc.bay_detail

    def slow_detail(conn, bay_id):
        row = real_detail(conn, bay_id)
        import time

        time.sleep(0.05)
        return row

    monkeypatch.setattr(bay_svc, "bay_detail", slow_detail)

    path = _fresh(tmp_path, "wide.db")
    a, b = _seed_two_ready(path)
    import threading

    barrier = threading.Barrier(2)
    out: list = []
    t1 = threading.Thread(target=_enter_in_thread, args=(path, a, barrier, out))
    t2 = threading.Thread(target=_enter_in_thread, args=(path, b, barrier, out))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert len(out) == 2, f"两路都须返回：{out}"
    _assert_single_winner(path, out)


def test_dual_lane_race_single_winner(tmp_path):
    """两路对打同一北排房位：恰好一路成功，另一路被驳回，正式行零改。"""
    path = _fresh(tmp_path, "race.db")
    a, b = _seed_two_ready(path)
    out: list = []

    use_threads = os.environ.get("RESINCAST_F13_THREADS", "1") != "0"
    if use_threads:
        import threading

        barrier = threading.Barrier(2)
        t1 = threading.Thread(target=_enter_in_thread, args=(path, a, barrier, out))
        t2 = threading.Thread(target=_enter_in_thread, args=(path, b, barrier, out))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        if len(out) == 2 and all(o[0] != "sqlite" for o in out):
            _assert_single_winner(path, out)
            return
        pytest.fail(f"真并发路径未返回两路结果：{out}")

    out.append(_seq_enter(path, a))
    out.append(_seq_enter(path, b))
    _assert_single_winner(path, out)


def _seq_enter(path: Path, job_id: int):
    conn = connect(path)
    try:
        actions_svc.enter_curing(conn, job_id, 2, "cast01")
        return ("ok", job_id)
    except RuleError as e:
        return ("rule", job_id, str(e))
    finally:
        conn.close()


def test_heat_row_accepts_only_one_job(tmp_path):
    """同一加热排只能对一张工单通电，通电日志须留工单号。"""
    conn = bootstrap(tmp_path / "heat.db")
    job_id = int(
        conn.execute(
            """INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             vacuum_kpa, clamp_ok, created_at, updated_at, operator)
            VALUES ('RC-F13-RACE-0101',1,1,1,'在浇注',0,500,92,1,
                    '2025-12-07T00:00:00+00:00','2025-12-07T00:00:00+00:00','cast01')""",
        ).lastrowid
    )
    other = int(
        conn.execute(
            """INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             vacuum_kpa, clamp_ok, created_at, updated_at, operator)
            VALUES ('RC-F13-RACE-0102',1,1,1,'在浇注',0,500,92,1,
                    '2025-12-07T00:00:00+00:00','2025-12-07T00:00:00+00:00','cast01')""",
        ).lastrowid
    )
    conn.commit()
    actions_svc.enter_curing(conn, job_id, 2, "cast01")
    with pytest.raises(RuleError):
        actions_svc.enter_curing(conn, other, 2, "cast01")
    powered = conn.execute(
        "SELECT detail FROM pour_events WHERE event_type='加热排通电'"
    ).fetchall()
    assert len(powered) == 1
    job_a = job_svc.get_job(conn, job_id)["job_code"]
    assert job_a in powered[0]["detail"]
    conn.close()

