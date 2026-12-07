"""resincast-13 · 甲写法：房位入住与加热排通电同事务，占房则整单驳回。

正确性口径：入住账只认固化房位的正式入住行；第二路被驳回后，
浇注工单服务不得留下「固化中」或 bay_id 的半截写入。
"""
from __future__ import annotations

import pytest

from backend import actions_svc
from backend.casting import jobs as job_svc
from backend.db import bootstrap
from backend.rules import RuleError


def _fresh(tmp_path):
    return bootstrap(tmp_path / "f13_jia.db")


def _ready(conn, code: str, mold_id: int = 1) -> int:
    job = job_svc.create_draft_job(
        conn,
        job_code=code,
        mold_id=mold_id,
        recipe_id=1,
        pail_id=1,
        is_trial=False,
        operator="cast01",
    )
    conn.execute(
        "UPDATE casting_jobs SET status='在浇注', pour_weight_g=500, vacuum_kpa=92, clamp_ok=1 WHERE id=?",
        (job["id"],),
    )
    conn.commit()
    return int(job["id"])


def _bay_row(conn, bay_id: int) -> dict:
    return dict(conn.execute("SELECT * FROM cure_bays WHERE id=?", (bay_id,)).fetchone())


def _heat_row(conn, zone: str) -> dict:
    row = conn.execute("SELECT * FROM heat_rows WHERE zone=?", (zone,)).fetchone()
    assert row is not None, f"缺少 {zone} 加热排"
    return dict(row)


def test_second_lane_rejected_with_zero_formal_write(tmp_path):
    """BAY-N2 空闲时两路抢同一北排房位：只有一路入住，另一路正式行零改。"""
    conn = _fresh(tmp_path)
    lane_a = _ready(conn, "RC-F13-JIA-0001")
    lane_b = _ready(conn, "RC-F13-JIA-0002")
    before_b = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_b,),
        ).fetchone()
    )
    assert _bay_row(conn, 2)["status"] == "空闲"

    job_a = actions_svc.enter_curing(conn, lane_a, 2, "cast01")
    assert job_a["status"] == "固化中"
    assert int(job_a["bay_id"]) == 2
    assert _bay_row(conn, 2)["current_job_id"] == lane_a

    heat = _heat_row(conn, "北排")
    assert heat["active_job_id"] == lane_a, "房位入住与加热排通电须同事务落账"
    job_a_code = job_svc.get_job(conn, lane_a)["job_code"]
    powered = [
        r
        for r in conn.execute(
            "SELECT * FROM pour_events WHERE event_type='加热排通电'"
        ).fetchall()
    ]
    assert any(job_a_code in r["detail"] for r in powered), "通电日志须留下工单号"

    with pytest.raises(RuleError) as err:
        actions_svc.enter_curing(conn, lane_b, 2, "cast01")
    assert "占用" in str(err.value)

    after_b = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_b,),
        ).fetchone()
    )
    assert after_b["status"] == before_b["status"] == "在浇注"
    assert after_b["bay_id"] is None
    assert after_b["updated_at"] == before_b["updated_at"]

    assert _bay_row(conn, 2)["current_job_id"] == lane_a
    assert _heat_row(conn, "北排")["active_job_id"] == lane_a
    assert not conn.execute(
        "SELECT id FROM pour_events WHERE job_id=? AND event_type IN ('固化入房','加热排通电')",
        (lane_b,),
    ).fetchall()
    phases = [t["phase"] for t in job_svc.timeline(conn, lane_b)]
    assert "固化" not in phases


def test_heat_row_conflict_rolls_back_entire_entry(tmp_path):
    """加热排已对别的工单通电时，北排空房也不得再接纳第二张入住。"""
    conn = _fresh(tmp_path)
    lane_a = _ready(conn, "RC-F13-JIA-0101")
    conn.execute("UPDATE heat_rows SET active_job_id=3 WHERE zone='北排'")
    conn.commit()
    before_bay = _bay_row(conn, 2)
    before_job = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_a,),
        ).fetchone()
    )

    with pytest.raises(RuleError) as err:
        actions_svc.enter_curing(conn, lane_a, 2, "cast01")
    assert "加热排" in str(err.value) or "通电" in str(err.value)

    assert _bay_row(conn, 2) == before_bay
    after_job = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_a,),
        ).fetchone()
    )
    assert after_job == before_job


def test_broken_south_probe_never_substitutes(tmp_path):
    """南排探头失效的那间不许拿来顶替北排空房。"""
    conn = _fresh(tmp_path)
    lane_a = _ready(conn, "RC-F13-JIA-0201")
    before_job = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_a,),
        ).fetchone()
    )
    with pytest.raises(RuleError) as err:
        actions_svc.enter_curing(conn, lane_a, 3, "cast01")
    assert "探头" in str(err.value)
    assert _bay_row(conn, 3)["status"] == "空闲"
    assert _bay_row(conn, 3)["current_job_id"] is None
    after_job = dict(
        conn.execute(
            "SELECT status, bay_id, updated_at FROM casting_jobs WHERE id=?",
            (lane_a,),
        ).fetchone()
    )
    assert after_job == before_job
