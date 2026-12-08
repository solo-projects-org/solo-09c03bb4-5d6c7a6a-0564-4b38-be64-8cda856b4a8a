"""临界值（十进制原值、闭区间）与库内 CSV 恢复、重启后撤回口径的专项测试。

覆盖任务要求：
- 半径/星等差阈值都填 0.3 时，100.1 与 100.4（同纵坐标）恰好距离 0.3 必须连边；
- 三批合格观测星等 15.4~15.7（极差恰 0.3）必须入选；
- 旧批从 batches.raw_csv 恢复原值，核查无需重传；
- 缺原文 / 原文与观测对不上时指出批号并保留现行名单；
- 修复后核查生成的组，服务重启后撤回仍按原参数只重算受影响组（Decimal 精确）；
- 旧组（无 text 原值列）重新核查前沿用基线浮点撤回口径；
- 撤回与名单同事务，失败照旧（test_app.py 已有故障注入，这里补原子性场景）。
"""
import json
import os
import sys
from decimal import Decimal
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import core, db  # noqa: E402

C1 = """x,y,obs_time,mag,qc
100.1,50.0,2026-02-10T20:00:00,15.4,PASS
"""
C2 = """x,y,obs_time,mag,qc
100.4,50.0,2026-02-10T20:01:00,15.7,PASS
"""
C3 = """x,y,obs_time,mag,qc
100.1,50.2,2026-02-10T20:02:00,15.5,PASS
"""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SKY_DB_PATH", str(tmp_path / "test-boundary.db"))
    from app.main import app
    with TestClient(app) as c:
        yield c


def q(sql, args=()):
    conn = db.connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def execute(sql, args=()):
    conn = db.connect()
    try:
        conn.execute(sql, args)
    finally:
        conn.close()


def upload(client, name, text):
    return client.post("/batches", data={"name": name},
                       files={"file": (f"{name}.csv", text, "text/csv")},
                       follow_redirects=False)


def review(client, radius="0.3", thr="0.3"):
    return client.post("/review", data={"radius": radius, "mag_threshold": thr},
                       follow_redirects=False)


def active_groups():
    return q("SELECT * FROM groups WHERE active=1 ORDER BY group_no")


def group_batch_ids(gid):
    return {r["batch_id"] for r in q(
        """SELECT DISTINCT o.batch_id FROM group_members gm
           JOIN observations o ON o.id = gm.observation_id
           WHERE gm.group_id=?""", (gid,))}


def seed_critical(client):
    for name, text in [("临界一", C1), ("临界二", C2), ("临界三", C3)]:
        r = upload(client, name, text)
        assert r.status_code == 303 and "err=" not in unquote(r.headers["location"])


# ------------------------------------------------------------ 纯 Decimal 口径

def test_decimal_boundary_exact_edge_and_range_pass():
    obs = [
        {"id": 1, "batch_id": 1, "x": Decimal("100.1"), "y": Decimal("50.0"),
         "mag": Decimal("15.4"), "qc_pass": True},
        {"id": 2, "batch_id": 2, "x": Decimal("100.4"), "y": Decimal("50.0"),
         "mag": Decimal("15.7"), "qc_pass": True},
        {"id": 3, "batch_id": 3, "x": Decimal("100.1"), "y": Decimal("50.2"),
         "mag": Decimal("15.5"), "qc_pass": True},
    ]
    comps = core.connected_components(obs, Decimal("0.3"))
    assert len(comps) == 1 and len(comps[0]) == 3  # 100.1↔100.4 恰为 0.3 连上
    stats = core.group_stats(comps[0], Decimal("0.3"))
    assert stats["mag_range"] == Decimal("0.3")
    assert stats["selected"] == 1 and stats["n_batches"] == 3


def test_legacy_float_path_reproduces_original_miss():
    """对照：同一批字面量走 float 比较时，恰为 0.3 的 100.1/100.4 边确实丢失。"""
    obs = [
        {"id": 1, "batch_id": 1, "x": 100.1, "y": 50.0, "mag": 15.4, "qc_pass": True},
        {"id": 2, "batch_id": 2, "x": 100.4, "y": 50.0, "mag": 15.7, "qc_pass": True},
        {"id": 3, "batch_id": 3, "x": 100.1, "y": 50.2, "mag": 15.5, "qc_pass": True},
    ]
    comps = core.connected_components(obs, 0.3)
    assert sorted(len(c) for c in comps) == [2]  # 只剩 {临界一, 临界三}
    stats = core.group_stats(comps[0], 0.3)
    assert stats["selected"] == 0  # 两批且浮点极差 0.2999.../边界不齐


def test_validate_csv_keeps_decimal_originals():
    rows, errors = core.validate_csv(C1)
    assert errors == []
    r = rows[0]
    assert r["x_s"] == "100.1" and r["mag_s"] == "15.4"
    assert r["x_d"] == Decimal("100.1") and r["mag_d"] == Decimal("15.4")
    # 十进制数值相等的不同写法视为批内重复
    dup = "x,y,obs_time,mag,qc\n10.0,0,2026-01-01T00:00:00,15,PASS\n" \
          "10.00,0.0,2026-01-01T00:01:00,15.0,PASS\n"
    _, errs = core.validate_csv(dup)
    assert any("重复" in e for e in errs)


# ------------------------------------------------------------ 网页端到端临界核查

def test_critical_boundary_review_selects_at_exact_threshold(client):
    seed_critical(client)
    r = review(client, "0.3", "0.3")
    loc = unquote(r.headers["location"])
    assert "err=" not in loc
    assert "1 个分组，1 个入选" in loc

    groups = active_groups()
    assert len(groups) == 1
    g = groups[0]
    assert g["group_no"] == 1 and g["selected"] == 1
    assert g["n_batches"] == 3 and g["n_obs"] == 3 and g["has_conflict"] == 0
    assert g["all_qc"] == 1
    assert g["radius_text"] == "0.3"
    assert g["mag_threshold_text"] == "0.3"
    assert g["mag_range_text"] == "0.3"
    assert group_batch_ids(g["id"]) == {1, 2, 3}

    page = client.get(f"/groups/{g['id']}").text
    assert "100.1" in page and "100.4" in page
    assert "15.4" in page and "15.7" in page and "15.5" in page
    assert "原值 0.3" in page and "入选" in page

    home = client.get("/").text
    assert "G0001" in home and "0.3" in home


def test_radius_just_below_boundary_splits(client):
    seed_critical(client)
    review(client, "0.29", "0.3")
    groups = active_groups()
    assert len(groups) == 1  # {临界一(100.1,50) 与 临界三(100.1,50.2)}
    assert group_batch_ids(groups[0]["id"]) == {1, 3}
    assert groups[0]["selected"] == 0


def test_mag_threshold_just_above_range_not_selected_with_reason(client):
    seed_critical(client)
    review(client, "0.3", "0.31")
    g = active_groups()[0]
    assert group_batch_ids(g["id"]) == {1, 2, 3}  # 半径仍恰好 0.3，连通不变
    assert g["selected"] == 0
    assert "星等极差未达阈值" in core.reasons(g)


def test_review_rejects_non_decimal_and_negative_form(client):
    seed_critical(client)
    r = review(client, "abc", "0.3")
    assert "十进制数值" in unquote(r.headers["location"])
    assert q("SELECT COUNT(*) c FROM reviews")[0]["c"] == 0

    r = review(client, "0", "0.3")
    assert "必须大于 0" in unquote(r.headers["location"])
    r = review(client, "0.3", "-0.01")
    assert "不能为负" in unquote(r.headers["location"])
    assert q("SELECT COUNT(*) c FROM reviews")[0]["c"] == 0


# --------------------------------------------- 库内 CSV 恢复 / 原文异常保护

def test_review_uses_stored_raw_csv_without_reupload(client):
    seed_critical(client)
    review(client, "0.3", "0.3")
    # 核查所需的十进制原值全部来自 batches.raw_csv；删掉内存/文件侧概念后，
    # 仅靠库即可再次核查（这里再跑一次全量核查验证可重复、无需重传）
    r = review(client, "0.3", "0.3")
    assert "1 个分组，1 个入选" in unquote(r.headers["location"])
    assert len(active_groups()) == 1
    assert q("SELECT COUNT(*) c FROM batches")[0]["c"] == 3


def test_missing_raw_csv_names_batch_and_keeps_current_list(client):
    seed_critical(client)
    review(client, "0.3", "0.3")
    before = [(g["id"], g["group_no"]) for g in active_groups()]
    reviews_before = q("SELECT COUNT(*) c FROM reviews")[0]["c"]

    execute("UPDATE batches SET raw_csv=NULL WHERE id=2")
    r = review(client, "0.3", "0.3")
    loc = unquote(r.headers["location"])
    assert "err=" in loc
    assert "批号 2" in loc and "临界二" in loc
    assert "现行名单保留" in loc

    assert [(g["id"], g["group_no"]) for g in active_groups()] == before
    assert q("SELECT COUNT(*) c FROM reviews")[0]["c"] == reviews_before
    home = client.get(r.headers["location"]).text  # 跟随 303 后的 ?err= 页面
    assert "批号 2" in home and "现行名单保留" in home


def test_mismatched_observations_names_batch_and_keeps_list(client):
    seed_critical(client)
    review(client, "0.3", "0.3")
    before = [(g["id"], g["group_no"]) for g in active_groups()]

    # 库内观测被改动、与保存的 CSV 原值对不上
    execute("UPDATE observations SET x=999.0 WHERE batch_id=1 AND row_no=1")
    r = review(client, "0.3", "0.3")
    loc = unquote(r.headers["location"])
    assert "err=" in loc
    assert "批号 1" in loc and "对不上" in loc
    assert [(g["id"], g["group_no"]) for g in active_groups()] == before


# --------------------------------------------- 重启后撤回：原参数 + 只算受影响组

def test_restart_then_withdraw_uses_original_decimal_params(client):
    seed_critical(client)
    review(client, "0.3", "0.3")
    g1 = active_groups()[0]
    assert g1["group_no"] == 1 and g1["selected"] == 1

    # 模拟服务重启：重新建表/迁移（幂等）并以新的应用实例启动 TestClient，
    # 数据库文件（含 groups.radius_text 等原值列）保持不变。
    db.init_db()
    from app.main import app
    with TestClient(app) as c2:
        r = c2.post("/batches/3/withdraw", follow_redirects=False)
    loc = unquote(r.headers["location"])
    assert r.status_code == 303 and "err=" not in loc, loc
    assert "按原参数重算 1 个原分组，产生 1 个新分组" in loc

    # 撤回临界三后，剩余临界一(100.1) 与临界二(100.4) 恰距 0.3：
    # Decimal 原参数口径下必须仍连成一个 2 批新组；旧浮点口径此处会断成无组。
    groups = active_groups()
    assert len(groups) == 1
    g2 = groups[0]
    assert g2["group_no"] == 2 and g2["id"] != g1["id"]
    assert g2["origin"] == "withdrawal" and g2["active"] == 1
    assert g2["review_id"] == g1["review_id"]
    assert g2["radius_text"] == "0.3" and g2["mag_threshold_text"] == "0.3"
    assert g2["mag_range_text"] == "0.3"
    assert g2["n_batches"] == 2 and g2["selected"] == 0
    assert group_batch_ids(g2["id"]) == {1, 2}

    assert q("SELECT status FROM batches WHERE id=3")[0]["status"] == "withdrawn"
    w = q("SELECT * FROM withdrawals")[0]
    assert json.loads(w["affected_group_ids"]) == [g1["id"]]
    assert json.loads(w["new_group_ids"]) == [g2["id"]]
    # 旧组已失效但行与编号保留（既有发布仍可查）
    old = q("SELECT active, superseded_reason FROM groups WHERE id=?", (g1["id"],))[0]
    assert old["active"] == 0 and "撤回后重算" in old["superseded_reason"]


def test_withdraw_failure_keeps_list_and_batch(client, monkeypatch):
    """撤回重算中途失败：批次状态与现行名单都照旧（Decimal 路径）。

    撤回临界三后剩余 100.1/100.4 恰能成一个新组，insert_group 第一次被调用
    即注入故障，事务必须整体回滚。
    """
    seed_critical(client)
    review(client, "0.3", "0.3")
    before = [(g["id"], g["group_no"]) for g in active_groups()]

    def boom(*args, **kwargs):
        raise RuntimeError("模拟重算故障")

    monkeypatch.setattr(core, "insert_group", boom)
    r = client.post("/batches/3/withdraw", follow_redirects=False)
    loc = unquote(r.headers["location"])
    assert "err=" in loc and "均未改动" in loc
    assert q("SELECT status FROM batches WHERE id=3")[0]["status"] == "active"
    assert [(g["id"], g["group_no"]) for g in active_groups()] == before
    assert q("SELECT COUNT(*) c FROM withdrawals")[0]["c"] == 0


# --------------------------------------------- 旧组沿用原撤回口径

def test_legacy_group_without_decimal_text_keeps_float_withdraw_caliber(client):
    """基线版本留下的活跃组（text 列为 NULL）：重新核查前撤回仍走浮点口径。

    构造一个含三个临界批观测的旧组（参数 REAL 0.3），撤回临界三后，
    剩余 100.1/100.4 在浮点比较下恰为临界边但不通过 -> 不产生新组；
    若误用 Decimal 新口径则会产生 {1,2} 新组（见 restart 测试的对照）。
    """
    seed_critical(client)
    conn = db.connect()
    try:
        rid = conn.execute(
            "INSERT INTO reviews(created_at, radius, mag_threshold) VALUES (?,?,?)",
            (db.utcnow(), 0.3, 0.3)).lastrowid
        no = db.next_seq(conn, "group")
        gid = conn.execute(
            """INSERT INTO groups(group_no, review_id, origin, radius, mag_threshold,
                   n_obs, n_batches, has_conflict, all_qc, mag_range, selected,
                   active, created_at)
               VALUES (?,?, 'review', 0.3, 0.3, 3, 3, 0, 1, 0.3, 0, 1, ?)""",
            (no, rid, db.utcnow())).lastrowid
        obs_ids = [r["id"] for r in conn.execute("SELECT id FROM observations ORDER BY id")]
        assert len(obs_ids) == 3
        conn.executemany(
            "INSERT INTO group_members(group_id, observation_id) VALUES (?,?)",
            [(gid, oid) for oid in obs_ids])
    finally:
        conn.close()

    r = client.post("/batches/3/withdraw", follow_redirects=False)
    loc = unquote(r.headers["location"])
    assert r.status_code == 303 and "err=" not in loc, loc
    assert "产生 0 个新分组" in loc

    assert active_groups() == []  # 旧组失效，浮点重算无成组
    assert q("SELECT status FROM batches WHERE id=3")[0]["status"] == "withdrawn"
    w = q("SELECT new_group_ids FROM withdrawals")[0]
    assert json.loads(w["new_group_ids"]) == []


# --------------------------------------------- 随仓库交付的演示数据

def test_shipped_critical_demo_csvs_drive_boundary_review(client):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for i, cn in ((1, "一"), (2, "二"), (3, "三")):
        path = os.path.join(root, "demo", f"critical_batch{i}.csv")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        rows, errors = core.validate_csv(text)
        assert not errors, errors
        assert len(rows) == 1
        r = upload(client, f"临界{cn}", text)
        assert r.status_code == 303 and "err=" not in unquote(r.headers["location"])
    review(client, "0.3", "0.3")
    g = active_groups()[0]
    assert g["selected"] == 1 and g["n_batches"] == 3
    assert group_batch_ids(g["id"]) == {1, 2, 3}
