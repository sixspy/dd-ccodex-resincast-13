"""resincast-13 · 乙写法：未确认入住只留影子条，确认后原子升正。

正确性口径：升正前正式入住栏仍是空房；固化页不得把影子入住误标成已占房。
"""
from __future__ import annotations

import pytest

from backend import actions_svc
from backend.casting import jobs as job_svc
from backend.cure import bays as bay_svc
from backend.cure import telemetry as cure_telemetry
from backend.db import bootstrap
from backend.rules import RuleError


def _fresh(tmp_path):
    return bootstrap(tmp_path / "f13_yi.db")


def _ready(conn, code: str) -> int:
    job = job_svc.create_draft_job(
        conn,
        job_code=code,
        mold_id=1,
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


def test_shadow_hold_keeps_formal_bay_empty(tmp_path):
    """尚未确认的入住只留影子条：房位正式栏仍空，固化页不得标成已占。"""
    conn = _fresh(tmp_path)
    job_id = _ready(conn, "RC-F13-YI-0001")
    hold = actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    assert hold["shadow"] is True
    bay = _bay_row(conn, 2)
    assert bay["status"] == "空闲"
    assert bay["current_job_id"] is None, "升正前正式入住栏仍是空房"

    holds = actions_svc.list_shadow_holds(conn, bay_id=2)
    assert [h["job_id"] for h in holds] == [job_id]

    job = job_svc.get_job(conn, job_id)
    assert job["status"] == "在浇注", "影子入住不得擅自把工单改成固化中"
    assert job["bay_id"] is None

    # 固化页读数口径：空房仍是空房
    bay_view = [b for b in bay_svc.list_bays(conn) if b["id"] == 2][0]
    assert bay_view["status"] == "空闲"
    assert bay_view["current_job_id"] is None
    tele = [t for t in cure_telemetry.all_live(conn) if t["bay_id"] == 2][0]
    assert tele["status"] == "空闲"
    assert _bay_row(conn, 2)["status"] == "空闲"


def test_single_shadow_per_job_and_per_bay(tmp_path):
    conn = _fresh(tmp_path)
    job_id = _ready(conn, "RC-F13-YI-0101")
    first = actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    again = actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    assert again["hold_id"] == first["hold_id"], "同一工单的影子条须幂等"
    assert len(actions_svc.list_shadow_holds(conn, bay_id=2)) == 1


def test_confirm_promotes_atomically_and_only_once(tmp_path):
    """确认留给该工单后原子升正：房位正式栏转占，第二张影子条不得抢升。"""
    conn = _fresh(tmp_path)
    job_id = _ready(conn, "RC-F13-YI-0201")
    other = _ready(conn, "RC-F13-YI-0202")
    actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    # 另一路也留了影子条：升正只能给一张，且加热排只能对一张工单通电
    with pytest.raises(RuleError):
        actions_svc.hold_bay_shadow(
            conn, job_id=other, bay_id=2, operator="cast01", lane="B"
        )

    result = actions_svc.confirm_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01"
    )
    assert result["status"] == "固化中"
    assert int(result["bay_id"]) == 2

    bay = _bay_row(conn, 2)
    assert bay["status"] == "固化中"
    assert bay["current_job_id"] == job_id
    heat = dict(conn.execute("SELECT * FROM heat_rows WHERE zone='北排'").fetchone())
    assert heat["active_job_id"] == job_id

    with pytest.raises(RuleError):
        actions_svc.confirm_bay_shadow(
            conn, job_id=job_id, bay_id=2, operator="cast01"
        )


def test_shadow_visible_flag_does_not_occupy_formal_slot(tmp_path):
    """影子条的存在不得让正式入住栏与非空房判断互相打架。"""
    from backend import reports_svc

    conn = _fresh(tmp_path)
    job_id = _ready(conn, "RC-F13-YI-0301")
    actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    shadow_jobs = {int(h["job_id"]) for h in actions_svc.list_shadow_holds(conn)}
    assert job_id in shadow_jobs

    # 固化页与温控读数口径：影子条≠已占房
    bay_view = [b for b in bay_svc.list_bays(conn) if b["id"] == 2][0]
    assert bay_view["status"] == "空闲"
    assert bay_view["display_status"] == "影子预约"
    tele = [t for t in cure_telemetry.all_live(conn) if t["bay_id"] == 2][0]
    assert tele["status"] == "空闲"
    assert tele["shadow_held"] is True

    # 正式空房口径：BAY-N2 在报表里仍是空房，且固化中件数不因影子条 +1
    bay_heat = [
        b for b in reports_svc.bay_heatmap(conn) if b["bay_code"] == "BAY-N2"
    ][0]
    assert bay_heat["heat"] == 0.2, "空房热度不得因影子条变成已占房"
    metrics = job_svc.metrics_buckets(conn)
    assert metrics["curing"] == 1, "只有种子里已有的 BAY-N1 一张工单在固化"
    assert conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status=? AND bay_id IS NOT NULL",
        ("固化中",),
    ).fetchone()[0] == 1


def test_shadow_does_not_pre_deduct_pail_or_bump_metrics(tmp_path):
    """抢房（含影子预约）不预扣料桶，指标台也不得把一间房算成两件固化。"""
    from backend import reports_svc

    conn = _fresh(tmp_path)
    job_id = _ready(conn, "RC-F13-YI-0401")
    before = dict(
        conn.execute("SELECT remain_kg, status FROM resin_pails WHERE id=1").fetchone()
    )
    before_curing = job_svc.metrics_buckets(conn)["curing"]
    actions_svc.hold_bay_shadow(
        conn, job_id=job_id, bay_id=2, operator="cast01", lane="A"
    )
    assert dict(
        conn.execute("SELECT remain_kg, status FROM resin_pails WHERE id=1").fetchone()
    ) == before
    assert job_svc.metrics_buckets(conn)["curing"] == before_curing
    # 报表服务不得把 BAY-N2 一格算成两件在固化
    report = reports_svc.compose_shift_report(conn)
    assert report["summary"]["buckets"]["curing"] == before_curing
    n2 = [b for b in report["bays"] if b["bay_code"] == "BAY-N2"][0]
    assert n2["heat"] != 1.0
