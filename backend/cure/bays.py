"""固化房位占用、加热排通电、影子入住与计时。

入住账口径：正式入住只认 `cure_bays.current_job_id` 这一行；
未确认的入住只落 `bay_shadow_holds`，正式栏保持空房。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from backend.config import JOB_STATUS_CURING, JOB_STATUS_POURING
from backend.db import row_to_dict, utc_now
from backend.rules import RuleError


def list_bays(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT b.*, j.job_code,
               h.active_job_id AS heat_job_id
        FROM cure_bays b
        LEFT JOIN casting_jobs j ON j.id = b.current_job_id
        LEFT JOIN heat_rows h ON h.bay_id = b.id
        ORDER BY b.bay_code
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        row = row_to_dict(r)
        # 固化页口径：正式入住栏空着就是空房；影子条只标「影子预约」，不得标成已占
        if row["status"] == "固化中" and row.get("current_job_id"):
            row["display_status"] = "固化中"
        elif _shadow_for_bay(conn, int(row["id"])):
            row["display_status"] = "影子预约"
        else:
            row["display_status"] = "空闲"
        out.append(row)
    return out


def _shadow_for_bay(conn: sqlite3.Connection, bay_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM bay_shadow_holds WHERE bay_id = ? AND active = 1", (bay_id,)
    ).fetchone()
    return row_to_dict(row)


def bay_detail(conn: sqlite3.Connection, bay_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM cure_bays WHERE id = ?", (bay_id,)).fetchone()
    if not row:
        raise RuleError("固化房位不存在")
    return row_to_dict(row)  # type: ignore[return-value]


def list_heat_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM heat_rows ORDER BY id").fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """单写事务：房位入住、加热排通电与工单状态必须同进同退。"""
    if conn.in_transaction:
        raise RuleError("入住写口不可嵌套事务")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM casting_jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise RuleError("工单不存在")
    return row_to_dict(row)  # type: ignore[return-value]


def _log(conn: sqlite3.Connection, job_id: int, event_type: str, detail: str, operator: str) -> None:
    conn.execute(
        """INSERT INTO pour_events (job_id, event_type, detail, recorded_at, operator)
        VALUES (?,?,?,?,?)""",
        (job_id, event_type, detail, utc_now(), operator),
    )


def _claim_formal_slot(
    conn: sqlite3.Connection,
    *,
    bay: dict[str, Any],
    job: dict[str, Any],
    operator: str,
    lane: str,
    event_type: str = "固化入房",
) -> None:
    """占正式房位 + 加热排通电，调用方须已开启单写事务。

    条件更新是唯一裁决者：并发两路只有一路能把空房写成自己。
    """
    bay_id = int(bay["id"])
    job_id = int(job["id"])
    if not int(bay["probe_ok"]):
        raise RuleError("温控探头异常，禁止开固化计时")
    if bay["status"] != "空闲" or bay.get("current_job_id"):
        raise RuleError("固化房位已被占用")
    cur = conn.execute(
        """UPDATE cure_bays SET status = '固化中', current_job_id = ?
        WHERE id = ? AND status = '空闲' AND current_job_id IS NULL""",
        (job_id, bay_id),
    )
    if cur.rowcount != 1:
        raise RuleError("固化房位已被占用")
    cur = conn.execute(
        """UPDATE heat_rows SET active_job_id = ?, bay_id = ?, powered_at = ?
        WHERE zone = ? AND active_job_id IS NULL""",
        (job_id, bay_id, utc_now(), bay["zone"]),
    )
    if cur.rowcount != 1:
        raise RuleError("同一加热排不得同时接纳两张入住：加热排已对别的工单通电")
    now = utc_now()
    conn.execute(
        "UPDATE casting_jobs SET status = ?, bay_id = ?, updated_at = ?, operator = ? WHERE id = ?",
        (JOB_STATUS_CURING, bay_id, now, operator, job_id),
    )
    from backend.casting import jobs as job_svc

    job_svc.append_timeline(conn, job_id, "固化", f"进入固化计时：{bay['bay_code']}")
    _log(conn, job_id, event_type, f"房位 {bay['bay_code']} 车道 {lane}", operator)
    _log(conn, job_id, "加热排通电", f"加热排 {bay['zone']} 通电 工单号 {job['job_code']}", operator)


def assign_job_to_bay(
    conn: sqlite3.Connection,
    *,
    bay_id: int,
    job_id: int,
    operator: str,
    lane: str = "A",
) -> dict[str, Any]:
    """正式入住：房位占用、加热排通电与工单转固化中在同一事务内落账。

    房位已被占用则整单驳回，工单状态与时间线零改。
    """
    bay = bay_detail(conn, bay_id)
    job = _job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("须先完成浇注段")
    if float(job["pour_weight_g"]) <= 0:
        raise RuleError("缺少浇注重量")
    with _immediate(conn):
        # 事务内重读，条件更新兜底并发
        bay = bay_detail(conn, bay_id)
        job = _job(conn, job_id)
        if job["status"] != JOB_STATUS_POURING:
            raise RuleError("须先完成浇注段")
        _claim_formal_slot(conn, bay=bay, job=job, operator=operator, lane=lane)
    return get_job_view(conn, job_id)


def get_job_view(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    from backend.casting import jobs as job_svc

    return job_svc.get_job(conn, job_id)


def hold_bay_shadow(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    bay_id: int,
    operator: str,
    lane: str = "A",
) -> dict[str, Any]:
    """未确认入住只留影子条；正式入住栏保持空房，料桶与工单状态不动。"""
    bay = bay_detail(conn, bay_id)
    job = _job(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("仅浇注段工单可预约固化房位")
    if not int(bay["probe_ok"]):
        raise RuleError("温控探头异常，禁止预约固化房位")
    if bay["status"] != "空闲" or bay.get("current_job_id"):
        raise RuleError("固化房位已被占用")

    with _immediate(conn):
        own = conn.execute(
            "SELECT * FROM bay_shadow_holds WHERE bay_id = ? AND job_id = ? AND active = 1",
            (bay_id, job_id),
        ).fetchone()
        if own:
            hold_id = int(own["id"])
        else:
            taken = conn.execute(
                "SELECT id FROM bay_shadow_holds WHERE bay_id = ? AND active = 1",
                (bay_id,),
            ).fetchone()
            if taken:
                raise RuleError("固化房位已有影子入住，禁止双留")
            in_use = conn.execute(
                "SELECT id FROM casting_jobs WHERE bay_id = ? AND id <> ? AND status = ?",
                (bay_id, job_id, JOB_STATUS_CURING),
            ).fetchone()
            if in_use:
                raise RuleError("固化房位已被占用")
            other = conn.execute(
                "SELECT id FROM bay_shadow_holds WHERE job_id = ? AND active = 1 AND bay_id <> ?",
                (job_id, bay_id),
            ).fetchone()
            if other:
                raise RuleError("同工单已在另一房位留影子条")
            cur = conn.execute(
                """INSERT INTO bay_shadow_holds (bay_id, job_id, lane, operator, held_at, active)
                VALUES (?,?,?,?,?,1)""",
                (bay_id, job_id, lane, operator, utc_now()),
            )
            hold_id = int(cur.lastrowid)
    return {"shadow": True, "hold_id": hold_id}


def list_shadow_holds(
    conn: sqlite3.Connection, bay_id: int | None = None
) -> list[dict[str, Any]]:
    if bay_id is None:
        rows = conn.execute(
            "SELECT * FROM bay_shadow_holds WHERE active = 1 ORDER BY id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM bay_shadow_holds WHERE bay_id = ? AND active = 1 ORDER BY id",
            (bay_id,),
        ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def confirm_bay_shadow(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    bay_id: int,
    operator: str,
) -> dict[str, Any]:
    """影子条原子升正：同一事务内占房、通电、转固化中并作废影子条。"""
    bay = bay_detail(conn, bay_id)
    job = _job(conn, job_id)
    with _immediate(conn):
        bay = bay_detail(conn, bay_id)
        job = _job(conn, job_id)
        hold = conn.execute(
            "SELECT * FROM bay_shadow_holds WHERE bay_id = ? AND job_id = ? AND active = 1",
            (bay_id, job_id),
        ).fetchone()
        if not hold:
            raise RuleError("该工单没有可升正的影子入住")
        if job["status"] == JOB_STATUS_CURING and job.get("bay_id") is not None:
            raise RuleError("固化房位已被占用")
        if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
            raise RuleError("工单状态不允许升正入住")
        if float(job["pour_weight_g"]) <= 0:
            raise RuleError("缺少浇注重量")
        _claim_formal_slot(
            conn,
            bay=bay,
            job=job,
            operator=operator,
            lane=str(hold["lane"]),
            event_type="影子升正",
        )
        conn.execute(
            "UPDATE bay_shadow_holds SET active = 0, confirmed_at = ? WHERE id = ?",
            (utc_now(), int(hold["id"])),
        )
    return get_job_view(conn, job_id)


def release_bay(conn: sqlite3.Connection, bay_id: int, operator: str) -> dict[str, Any]:
    bay = bay_detail(conn, bay_id)
    job_id = bay.get("current_job_id")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "UPDATE cure_bays SET status = '空闲', current_job_id = NULL WHERE id = ?",
        (bay_id,),
    )
    conn.execute(
        "UPDATE heat_rows SET active_job_id = NULL, bay_id = NULL, powered_at = '' "
        "WHERE bay_id = ?",
        (bay_id,),
    )
    if job_id:
        conn.execute(
            """INSERT INTO pour_events (job_id, event_type, detail, recorded_at, operator)
            VALUES (?, '固化出房', ?, ?, ?)""",
            (job_id, f"释放房位 {bay['bay_code']}", utc_now(), operator),
        )
    conn.commit()
    return bay_detail(conn, bay_id)
