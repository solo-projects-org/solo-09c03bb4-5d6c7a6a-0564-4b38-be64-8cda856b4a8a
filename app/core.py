"""核心业务：CSV 校验、跨批分组（连通分量）、核查、撤回重算、发布快照。

临界值口径（修复点）：
- 连边与入选一律按 CSV / 表单里的**十进制原值**用 :class:`decimal.Decimal` 判定，
  距离 ``<= 半径``、星等极差 ``>= 阈值``，恰好等于阈值也算通过；
  不再用二进制浮点直接比较（``100.4-100.1`` 的浮点误差会把恰为 0.3 的边漏掉，
  ``15.7-15.4`` 同理导致极差 0.3 漏选）。
- 旧批无需重传：核查/撤回时从 ``batches.raw_csv``（上传时入库保存的 CSV 原文）
  恢复十进制原值，并与 observations 表逐行核对；原文缺失或对不上时
  抛 :class:`BatchSourceError`，由网页层提示批号，事务回滚、现行名单照旧。
- 修复后核查产生的组把参数原值保存在 ``groups.radius_text`` /
  ``mag_threshold_text``；服务重启后撤回仍按这些原参数、用同一精确口径只重算受影响组。
  旧组（text 列为 NULL）在重新核查前继续走原来的浮点撤回口径。
"""
import csv
import io
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation

from . import db

# 质检标记视为“合格”的取值（大小写不敏感），其余一律按不合格处理
QC_PASS_VALUES = {"PASS", "OK", "1", "TRUE", "YES"}

COLUMN_ALIASES = {
    "x": {"x"},
    "y": {"y"},
    "obs_time": {"obs_time", "time", "datetime", "timestamp", "observed_at"},
    "mag": {"mag", "magnitude"},
    "qc": {"qc", "qc_flag", "quality", "quality_flag", "flag"},
}
REQUIRED_FIELDS = ["x", "y", "obs_time", "mag", "qc"]


class BatchSourceError(ValueError):
    """库内保存的 CSV 原文缺失/无法解析/与观测记录对不上。

    消息中带批号；调用方应让事务回滚，保证现行名单不被部分更新。
    """


def qc_is_pass(value):
    return value.strip().upper() in QC_PASS_VALUES


# ---------------------------------------------------------------- 十进制原值

def decimal_token(text):
    """把 CSV/表单中的十进制字面量转为 Decimal；非法或非有限值返回 None。"""
    try:
        d = Decimal(str(text).strip())
    except (InvalidOperation, AttributeError):
        return None
    return d if d.is_finite() else None


def parse_param(text, label, *, positive=False, nonnegative=False):
    """解析网页表单里的半径/阈值字符串，保留十进制原值语义。"""
    if text is None or str(text).strip() == "":
        raise ValueError(f"{label}不能为空")
    raw = str(text).strip()
    d = decimal_token(raw)
    if d is None:
        raise ValueError(f"{label}必须是十进制数值（收到 {raw!r}）")
    if positive and d <= 0:
        raise ValueError(f"{label}必须大于 0")
    if nonnegative and d < 0:
        raise ValueError(f"{label}不能为负")
    return d


# ---------------------------------------------------------------- CSV 校验

def validate_csv(text):
    """返回 (rows, errors)。任何错误都导致整批退回。

    每行同时保留：
    - ``x/y/mag``：float 镜像，写入 observations REAL 列与页面展示；
    - ``x_s/y_s/mag_s``：CSV 中的十进制原文字符串；
    - ``x_d/y_d/mag_d``：Decimal 精确值，分组/入选判定使用。
    """
    try:
        records = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        return None, [f"CSV 解析失败：{exc}"]
    records = [r for r in records if any((c or "").strip() for c in r)]
    if not records:
        return None, ["CSV 文件为空"]

    header = [(h or "").strip().lower() for h in records[0]]
    col = {}
    for field, aliases in COLUMN_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases:
                col[field] = i
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col]
    if missing:
        return None, ["缺少必需列：" + "、".join(missing) + "（需要列：x, y, obs_time, mag, qc）"]

    errors, rows, seen = [], [], {}
    for ln, rec in enumerate(records[1:], start=2):
        if len(rec) != len(header):
            errors.append(f"第{ln}行：字段数 {len(rec)} 与表头 {len(header)} 不一致")
            continue
        val = {f: (rec[i] or "").strip() for f, i in col.items()}
        empty = [f for f in REQUIRED_FIELDS if val[f] == ""]
        if empty:
            errors.append(f"第{ln}行：缺字段 {'、'.join(empty)}")
            continue
        xd, yd = decimal_token(val["x"]), decimal_token(val["y"])
        if xd is None or yd is None:
            errors.append(f"第{ln}行：坐标不是数值（x={val['x']!r}, y={val['y']!r}）")
            continue
        md = decimal_token(val["mag"])
        if md is None:
            errors.append(f"第{ln}行：星等不是数值（{val['mag']!r}）")
            continue
        t = val["obs_time"]
        try:
            datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith("Z") else t)
        except ValueError:
            errors.append(f"第{ln}行：观测时刻无法解析（{t!r}）")
            continue
        # 批内坐标重复按十进制数值相等判定（10.0 与 10.00 视为同一坐标）
        key = (xd, yd)
        if key in seen:
            errors.append(
                f"第{ln}行：坐标 ({float(xd)}, {float(yd)}) 与第{seen[key]}行重复")
            continue
        seen[key] = ln
        rows.append({
            "x": float(xd), "y": float(yd), "mag": float(md),
            "x_s": val["x"], "y_s": val["y"], "mag_s": val["mag"],
            "x_d": xd, "y_d": yd, "mag_d": md,
            "obs_time": t, "qc": val["qc"], "qc_pass": qc_is_pass(val["qc"]),
        })
    if errors:
        return None, errors
    if not rows:
        return None, ["没有数据行"]
    return rows, []


def format_errors(errors, limit=8):
    shown = errors[:limit]
    suffix = f" …共 {len(errors)} 处问题" if len(errors) > limit else ""
    return "；".join(shown) + suffix


# --------------------------------------------- 从库内保存的 CSV 恢复原值

def load_decimal_observations(conn, batch_ids=None):
    """从 ``batches.raw_csv`` 恢复十进制原值观测，并与 observations 表核对。

    返回 dict 列表：``{id, batch_id, row_no, x, y, mag(Decimal), qc, qc_pass, obs_time}``。
    缺原文、CSV 无法解析或与观测记录对不上时抛 :class:`BatchSourceError`，
    消息始终包含批号（batches.id）。
    """
    if batch_ids is not None:
        batch_ids = list(batch_ids)
        if not batch_ids:
            return []
        placeholders = ",".join("?" for _ in batch_ids)
        batches = conn.execute(
            f"SELECT id, name, n_rows, raw_csv FROM batches WHERE id IN ({placeholders})",
            batch_ids).fetchall()
    else:
        batches = conn.execute(
            "SELECT id, name, n_rows, raw_csv FROM batches "
            "WHERE status = 'active' ORDER BY id").fetchall()

    out = []
    for b in batches:
        bid, name = b["id"], b["name"]
        prefix = f"批次「{name}」（批号 {bid}）"
        raw = b["raw_csv"]
        if raw is None or not str(raw).strip():
            raise BatchSourceError(
                f"{prefix}缺少库内保存的 CSV 原文，无法按十进制原值核查；"
                "请重新上传该批次。现行名单已保留，未做任何改动。")
        rows, errors = validate_csv(raw)
        if errors:
            raise BatchSourceError(
                f"{prefix}库内 CSV 原文无法通过校验：{format_errors(errors)}。"
                "请重新上传该批次；现行名单已保留。")
        obs = conn.execute(
            "SELECT id, row_no, x, y, mag, obs_time, qc, qc_pass "
            "FROM observations WHERE batch_id=? ORDER BY row_no", (bid,)).fetchall()
        if len(rows) != b["n_rows"] or len(obs) != len(rows):
            raise BatchSourceError(
                f"{prefix}CSV 原文与观测记录对不上（CSV 数据行 {len(rows)}、"
                f"批次登记 {b['n_rows']}、观测表 {len(obs)} 行）；"
                "请重新上传该批次。现行名单已保留。")
        for i, (r, o) in enumerate(zip(rows, obs), start=1):
            if o["row_no"] != i:
                raise BatchSourceError(
                    f"{prefix}第 {i} 行对应行号异常（观测表 row_no={o['row_no']}）；"
                    "请重新上传该批次。现行名单已保留。")
            if (float(r["x_d"]) != o["x"] or float(r["y_d"]) != o["y"]
                    or float(r["mag_d"]) != o["mag"]):
                raise BatchSourceError(
                    f"{prefix}第 {i} 行坐标/星等与观测记录对不上"
                    f"（CSV 原值 x={r['x_s']}, y={r['y_s']}, mag={r['mag_s']}；"
                    f"库内记录 x={o['x']}, y={o['y']}, mag={o['mag']}）；"
                    "请重新上传该批次。现行名单已保留。")
            if r["obs_time"] != o["obs_time"] or r["qc"] != o["qc"] \
                    or int(r["qc_pass"]) != int(o["qc_pass"]):
                raise BatchSourceError(
                    f"{prefix}第 {i} 行时刻/质检标记与观测记录对不上；"
                    "请重新上传该批次。现行名单已保留。")
            out.append({
                "id": o["id"], "batch_id": bid, "row_no": i,
                "x": r["x_d"], "y": r["y_d"], "mag": r["mag_d"],
                "qc": r["qc"], "qc_pass": bool(o["qc_pass"]),
                "obs_time": r["obs_time"],
            })
    return out


# ---------------------------------------------------------------- 分组

def connected_components(obs, radius):
    """跨批观测距离不超过半径则直接相连；间接相连归为一组（并查集）。
    仅保留规模 >= 2 的组；同批观测之间不直接连边。

    比较为 ``距离平方 <= 半径平方`` 的闭区间：传入 Decimal 观测与 Decimal
    半径时按十进制原值精确判定（恰好临界也算）；传入 float（旧组撤回口径）
    时保持基线的浮点行为。
    """
    parent = {o["id"]: o["id"] for o in obs}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    r2 = radius * radius
    n = len(obs)
    for i in range(n):
        oi = obs[i]
        for j in range(i + 1, n):
            oj = obs[j]
            if oi["batch_id"] == oj["batch_id"]:
                continue  # 同批不直接相连
            dx = oi["x"] - oj["x"]
            dy = oi["y"] - oj["y"]
            if dx * dx + dy * dy <= r2:  # 闭区间：恰好等于半径也算连边
                union(oi["id"], oj["id"])

    comps = {}
    for o in obs:
        comps.setdefault(find(o["id"]), []).append(o)
    return [members for members in comps.values() if len(members) >= 2]


def group_stats(members, mag_threshold):
    counts = Counter(m["batch_id"] for m in members)
    n_batches = len(counts)
    has_conflict = any(v > 1 for v in counts.values())
    all_qc = all(m["qc_pass"] for m in members)
    mags = [m["mag"] for m in members]
    mag_range = max(mags) - min(mags)
    selected = (n_batches >= 3 and not has_conflict and all_qc
                and mag_range >= mag_threshold)  # 闭区间：极差恰好等于阈值也算入选
    return {
        "n_obs": len(members),
        "n_batches": n_batches,
        "has_conflict": int(has_conflict),
        "all_qc": int(all_qc),
        "mag_range": mag_range,
        "selected": int(selected),
    }


def _real(value):
    return float(value) if isinstance(value, Decimal) else value


def insert_group(conn, review_id, origin, radius, mag_threshold, members, now,
                 radius_text=None, mag_threshold_text=None):
    """落一个分组。radius/mag_threshold 可为 Decimal（修复后口径）或 float（旧口径）。

    十进制口径下额外把参数原值与极差精确文本入库，供重启后的撤回按原参数重算。
    """
    stats = group_stats(members, mag_threshold)
    group_no = db.next_seq(conn, "group")

    range_value = stats["mag_range"]
    range_text = str(range_value) if isinstance(range_value, Decimal) else None
    if isinstance(radius, Decimal) and radius_text is None:
        radius_text = str(radius)
    if isinstance(mag_threshold, Decimal) and mag_threshold_text is None:
        mag_threshold_text = str(mag_threshold)

    cur = conn.execute(
        """INSERT INTO groups(
               group_no, review_id, origin, radius, mag_threshold,
               radius_text, mag_threshold_text, mag_range_text,
               n_obs, n_batches, has_conflict, all_qc, mag_range,
               selected, active, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
        (group_no, review_id, origin, _real(radius), _real(mag_threshold),
         radius_text, mag_threshold_text, range_text,
         stats["n_obs"], stats["n_batches"], stats["has_conflict"],
         stats["all_qc"], _real(range_value), stats["selected"], now))
    gid = cur.lastrowid
    conn.executemany(
        "INSERT INTO group_members(group_id, observation_id) VALUES (?,?)",
        [(gid, m["id"]) for m in members])
    return gid


def _row_decimal(row, text_key, real_key):
    """优先用入库的十进制原值文本，旧行回退到 REAL 的最短十进制表示。"""
    try:
        text = row[text_key]
    except (IndexError, KeyError):
        text = None
    if text:
        return Decimal(text)
    return Decimal(str(row[real_key]))


def reasons(group):
    """未入选原因（用于页面展示）。临界比较与判定同口径（Decimal 闭区间）。"""
    out = []
    if group["has_conflict"]:
        out.append("同批冲突")
    if group["n_batches"] < 3:
        out.append("批次不足3个")
    if not group["all_qc"]:
        out.append("有质检不合格行")
    mag_range = _row_decimal(group, "mag_range_text", "mag_range")
    threshold = _row_decimal(group, "mag_threshold_text", "mag_threshold")
    if mag_range < threshold:
        out.append("星等极差未达阈值")
    return out


# ---------------------------------------------------------------- 批次

def create_batch(conn, name, filename, text, now):
    rows, errors = validate_csv(text)
    if errors:
        raise ValueError(format_errors(errors))
    cur = conn.execute(
        "INSERT INTO batches(name, filename, n_rows, status, uploaded_at, raw_csv)"
        " VALUES (?,?,?,'active',?,?)",
        (name, filename, len(rows), now, text))
    bid = cur.lastrowid
    conn.executemany(
        "INSERT INTO observations(batch_id,row_no,x,y,obs_time,mag,qc,qc_pass)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [(bid, i + 1, r["x"], r["y"], r["obs_time"], r["mag"], r["qc"],
          1 if r["qc_pass"] else 0) for i, r in enumerate(rows)])
    return bid, len(rows)


# ---------------------------------------------------------------- 核查

def run_review(conn, radius, mag_threshold, radius_text=None, mag_threshold_text=None):
    """全量重算：现行分组全部作废，对所有在用批次按库内 CSV 原值重新分组。

    先恢复并核对全部观测原文（失败即抛 BatchSourceError，尚未改动任何分组），
    再作废旧组、写核查记录与新组。
    """
    # 兼容直接以 float 调用的场景：统一成十进制口径（float 经最短表示还原字面量）
    r_d = radius if isinstance(radius, Decimal) else Decimal(str(radius))
    t_d = mag_threshold if isinstance(mag_threshold, Decimal) else Decimal(str(mag_threshold))
    r_text = radius_text or str(r_d)
    t_text = mag_threshold_text or str(t_d)

    # 关键：任何原文缺失/对不上都在这里抛出，现行名单保持不动
    obs = load_decimal_observations(conn)

    now = db.utcnow()
    conn.execute(
        "UPDATE groups SET active=0, superseded_at=?, superseded_reason='被新核查取代'"
        " WHERE active=1", (now,))
    cur = conn.execute(
        """INSERT INTO reviews(created_at, radius, mag_threshold,
                               radius_text, mag_threshold_text)
           VALUES (?,?,?,?,?)""",
        (now, float(r_d), float(t_d), r_text, t_text))
    review_id = cur.lastrowid
    n_selected = 0
    comps = connected_components(obs, r_d)
    for members in comps:
        gid = insert_group(conn, review_id, "review", r_d, t_d, members, now,
                           radius_text=r_text, mag_threshold_text=t_text)
        n_selected += conn.execute("SELECT selected FROM groups WHERE id=?",
                                   (gid,)).fetchone()["selected"]
    return review_id, len(comps), n_selected


# ---------------------------------------------------------------- 撤回

def _affected_groups(conn, batch_id):
    return conn.execute(
        """SELECT DISTINCT g.* FROM groups g
           JOIN group_members gm ON gm.group_id = g.id
           JOIN observations o ON o.id = gm.observation_id
           WHERE g.active = 1 AND o.batch_id = ?
           ORDER BY g.group_no""", (batch_id,)).fetchall()


def _group_member_rows(conn, group_id):
    return conn.execute(
        """SELECT gm.observation_id AS oid, o.batch_id AS bid
           FROM group_members gm
           JOIN observations o ON o.id = gm.observation_id
           WHERE gm.group_id = ?
           ORDER BY o.batch_id, o.row_no""", (group_id,)).fetchall()


def withdraw_batch(conn, batch_id):
    """撤回一批：按原参数只重算该批原来所在的各组，其余组保留原结果和编号。
    与现行名单更新在同一事务内生效；任何失败整体回滚。

    - 修复后核查生成的组（radius_text 非空）：从库内 CSV 恢复十进制原值，
      按组内保存的原参数精确重算；服务重启后行为不变。
    - 旧组（text 为空）：沿用基线浮点口径，直接用 observations 表与组内
      REAL 参数重算，直到下次全量核查取代它们。
    """
    now = db.utcnow()
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise ValueError(f"批次 {batch_id} 不存在")
    if batch["status"] != "active":
        raise ValueError(f"批次「{batch['name']}」已是撤回状态，不能重复撤回")

    affected = _affected_groups(conn, batch_id)
    members_by_gid = {g["id"]: _group_member_rows(conn, g["id"]) for g in affected}

    # 只要存在修复后口径的受影响组，就一次性恢复相关批次的 CSV 十进制原值
    exact_gids = [g["id"] for g in affected if g["radius_text"]]
    dec_by_id = {}
    if exact_gids:
        needed_bids = {mr["bid"] for gid in exact_gids
                       for mr in members_by_gid[gid]}
        dec_obs = load_decimal_observations(conn, batch_ids=needed_bids)
        dec_by_id = {o["id"]: o for o in dec_obs}

    new_group_ids = []
    for g in affected:
        mrows = members_by_gid[g["id"]]
        if g["radius_text"]:
            # ---- 修复后口径：Decimal 原值 + 组内原参数（重启后同样如此）----
            r_d = Decimal(g["radius_text"])
            t_d = Decimal(g["mag_threshold_text"]) if g["mag_threshold_text"] \
                else Decimal(str(g["mag_threshold"]))
            remaining = []
            for mr in mrows:
                if mr["bid"] == batch_id:
                    continue
                o = dec_by_id.get(mr["oid"])
                if o is None:
                    raise BatchSourceError(
                        f"批号 {mr['bid']} 的 CSV 原文或观测记录缺失，"
                        "无法按原参数重算受影响组；撤回与现行名单均未改动。")
                remaining.append(o)
            for members in connected_components(remaining, r_d):
                gid = insert_group(conn, g["review_id"], "withdrawal",
                                   r_d, t_d, members, now,
                                   radius_text=g["radius_text"],
                                   mag_threshold_text=g["mag_threshold_text"])
                new_group_ids.append(gid)
        else:
            # ---- 旧组原撤回口径：浮点观测 + REAL 原参数，行为与基线一致 ----
            remaining = conn.execute(
                """SELECT o.* FROM group_members gm
                   JOIN observations o ON o.id = gm.observation_id
                   WHERE gm.group_id = ? AND o.batch_id <> ?""",
                (g["id"], batch_id)).fetchall()
            # 按该组原参数重算；剩余观测可能拆成多组，也可能不再成组
            for members in connected_components(remaining, g["radius"]):
                gid = insert_group(conn, g["review_id"], "withdrawal",
                                   g["radius"], g["mag_threshold"], members, now)
                new_group_ids.append(gid)
        conn.execute(
            "UPDATE groups SET active=0, superseded_at=?, superseded_reason=?"
            " WHERE id=?",
            (now, f"批次「{batch['name']}」撤回后重算", g["id"]))

    conn.execute("UPDATE batches SET status='withdrawn', withdrawn_at=? WHERE id=?",
                 (now, batch_id))
    conn.execute(
        "INSERT INTO withdrawals(batch_id, created_at, affected_group_ids, new_group_ids)"
        " VALUES (?,?,?,?)",
        (batch_id, now,
         json.dumps([g["id"] for g in affected]), json.dumps(new_group_ids)))
    return {
        "batch_name": batch["name"],
        "n_affected": len(affected),
        "n_new": len(new_group_ids),
    }


# ---------------------------------------------------------------- 发布

def publish(conn):
    """把现行入选名单固化为一份发布快照，返回 (发布号, 条目数)。"""
    now = db.utcnow()
    no = f"PUB-{db.next_seq(conn, 'publish'):04d}"
    selected = conn.execute(
        "SELECT * FROM groups WHERE active=1 AND selected=1 ORDER BY group_no").fetchall()
    cur = conn.execute(
        "INSERT INTO publications(publish_no, created_at, n_items) VALUES (?,?,?)",
        (no, now, len(selected)))
    pid = cur.lastrowid
    conn.executemany(
        """INSERT INTO publication_items(publication_id, group_id, group_no,
                                         n_obs, n_batches, mag_range)
           VALUES (?,?,?,?,?,?)""",
        [(pid, g["id"], g["group_no"], g["n_obs"], g["n_batches"], g["mag_range"])
         for g in selected])
    return no, len(selected)
