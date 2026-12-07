"""resincast-13 · API 面：五页打开 + 双路 HTTP 入住对打。

页面：固化 / 料桶 / 工单 / 指标台 / 须知。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from backend.casting import jobs as job_svc
from backend.db import bootstrap
import backend.main as main_mod


@pytest.fixture()
def api(tmp_path, monkeypatch):
    path = tmp_path / "api_f13.db"
    conn = bootstrap(path)
    monkeypatch.setattr(main_mod, "_conn", conn)
    with TestClient(main_mod.app) as client:
        yield client, conn


def _login(client: TestClient) -> dict:
    r = client.post("/api/login", json={"username": "cast01", "password": "cast01"})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _ready_job(conn, code: str) -> int:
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


PAGES = [
    ("固化", "/api/cure/bays"),
    ("料桶", "/api/inventory/pails"),
    ("工单", "/api/jobs"),
    ("指标台", "/api/metrics/summary"),
    ("须知", "/api/handbook"),
]


@pytest.mark.parametrize("label,url", PAGES, ids=[p[0] for p in PAGES])
def test_five_pages_open(api, label, url):
    client, _ = api
    r = client.get(url, headers=_login(client))
    assert r.status_code == 200, (label, r.text)
    body = r.json()
    assert body["ok"] is True


def test_dual_http_leaves_one_winner(api):
    client, conn = api
    h = _login(client)
    a = _ready_job(conn, "RC-F13-API-0001")
    b = _ready_job(conn, "RC-F13-API-0002")
    results: dict[str, dict] = {}

    def call(tag: str, job_id: int) -> None:
        resp = client.post(
            "/api/actions/enter-cure",
            headers=h,
            json={"job_id": job_id, "bay_id": 2},
        )
        results[tag] = {"status": resp.status_code, "body": resp.json()}

    t1 = threading.Thread(target=call, args=("a", a))
    t2 = threading.Thread(target=call, args=("b", b))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    codes = sorted(r["status"] for r in results.values())
    assert codes == [200, 400], results
    winner = next(k for k, r in results.items() if r["status"] == 200)
    loser = next(k for k, r in results.items() if r["status"] == 400)
    assert "占用" in results[loser]["body"]["error"]

    bays = client.get("/api/cure/bays", headers=h).json()["items"]
    bay2 = [x for x in bays if x["bay_code"] == "BAY-N2"][0]
    assert bay2["status"] == "固化中"
    assert bay2["current_job_id"] == (a if winner == "a" else b)

    jobs = client.get("/api/jobs", headers=h).json()["items"]
    loser_job = [j for j in jobs if j["id"] == (b if loser == "b" else a)][0]
    assert loser_job["status"] == "在浇注"
    assert loser_job["bay_id"] is None

    metrics = client.get("/api/metrics/summary", headers=h).json()
    assert metrics["tiles"]["固化中"] == 2  # 种子 1 + 赢家 1

    pails = client.get("/api/inventory/pails", headers=h).json()["items"]
    pail1 = [p for p in pails if p["pail_code"] == "PAIL-A01"][0]
    assert pail1["remain_kg"] == pytest.approx(132.5)
