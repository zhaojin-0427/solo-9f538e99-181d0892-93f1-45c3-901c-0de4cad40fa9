"""试釉调配台：Flask + SQLite。

调配流程：建桶 -> 录入釉粉袋 -> 计算方案（整袋、配比正好、总重不超限、增重最少）
-> 逐袋领料 -> 实称上报（重报只算一次）-> 全部报完且实际配比达标 -> 发合格签封桶。
实称有偏差时重新计算方案（补配）。状态全部落库，重启后可继续（含补报）。

分装流程（封桶后）：库管凭合格签给分装台预留整数克数（份额）-> 分装台凭工单号
和实际克数开单（可离线，份额存浏览器本地、各标签页共用，合计不能超领）
-> 回连后关台停开（只传汇总，请求体 ≤ 1 KiB，退回未用克数立即可供别台预留，
重复关台只退一次）-> 关台前开的原单可逐张乱序补账（每单只传正文和凭据，
请求体 ≤ 8 KiB；工单号或克数改过即拒收；重传只入账一次；重启后仍可补账）。
"""

import os
import secrets
import sqlite3
from contextlib import contextmanager

from flask import Flask, g, jsonify, render_template, request

from solver import find_min_weight_subset

MAX_BAGS = 28
MAX_BAG_WEIGHT = 10_000  # 10 千克，单位：克

# 分装约束
MAX_WORK_ORDER_LEN = 64      # 工单号最多 64 个字符
MAX_SLIPS_PER_SHARE = 2048   # 每份额度最多开 2048 张单
CLOSE_BODY_LIMIT = 1024      # 关台请求体不超过 1 KiB（只传汇总）
SLIP_BODY_LIMIT = 8192       # 单据请求体不超过 8 KiB（只传该单正文和凭据）

SCHEMA = """
CREATE TABLE IF NOT EXISTS barrels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    total_weight    INTEGER NOT NULL,           -- 桶内总重（克，实称累计）
    colorant_weight INTEGER NOT NULL,           -- 桶内色料重（克，实称累计）
    weight_cap      INTEGER NOT NULL,           -- 总重上限（克）
    target_percent  INTEGER NOT NULL,           -- 目标色料百分比（整数）
    bags_version    INTEGER NOT NULL DEFAULT 0, -- 袋目录版本，增删袋即变
    status          TEXT NOT NULL DEFAULT 'OPEN',
    seal_token      TEXT,
    sealed_at       TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS bags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    code            TEXT NOT NULL,              -- 袋号
    total_weight    INTEGER NOT NULL,           -- 标称总重（克）
    colorant_weight INTEGER NOT NULL,           -- 标称色料重（克）
    state           TEXT NOT NULL DEFAULT 'available', -- available/planned/picked/reported
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (barrel_id, code)
);
CREATE TABLE IF NOT EXISTS plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    status          TEXT NOT NULL DEFAULT 'active',    -- active/superseded/completed
    base_total      INTEGER NOT NULL,           -- 计算时桶内总重快照
    base_colorant   INTEGER NOT NULL,           -- 计算时桶内色料重快照
    bags_version    INTEGER NOT NULL,           -- 计算时袋目录版本快照
    added_weight    INTEGER NOT NULL,           -- 方案增重（标称）
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS plan_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id          INTEGER NOT NULL REFERENCES plans(id),
    bag_id           INTEGER NOT NULL REFERENCES bags(id),
    seq              INTEGER NOT NULL,
    state            TEXT NOT NULL DEFAULT 'waiting',  -- waiting/picked/reported
    picked_at        TEXT,
    actual_total     INTEGER,                   -- 实称总重（克）
    actual_colorant  INTEGER,                   -- 实称色料重（克）
    reported_at      TEXT
);
CREATE TABLE IF NOT EXISTS shares (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    token           TEXT NOT NULL UNIQUE,       -- 份额凭据（库管预留时签发）
    grams           INTEGER NOT NULL,           -- 预留克数（整数）
    status          TEXT NOT NULL DEFAULT 'OPEN', -- OPEN/CLOSED
    slip_count      INTEGER,                    -- 关台汇总：开单张数
    issued_grams    INTEGER,                    -- 关台汇总：实发总克数
    returned_grams  INTEGER,                    -- 关台退回克数（立即可供别台预留）
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at       TEXT
);
CREATE TABLE IF NOT EXISTS slips (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id        INTEGER NOT NULL REFERENCES shares(id),
    ref             TEXT NOT NULL,              -- 单据凭据（客户端生成，幂等键）
    seq             INTEGER NOT NULL,           -- 客户端序号（从 1 起）
    work_order      TEXT NOT NULL,              -- 工单号（≤64 字符）
    grams           INTEGER NOT NULL,           -- 实际克数（整数）
    posted_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (share_id, ref)
);
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def create_app(test_config=None):
    app = Flask(__name__)
    db_path = os.environ.get("DATABASE", os.path.join(os.path.dirname(__file__), "data", "glaze.db"))
    app.config["DATABASE"] = db_path
    if test_config:
        app.config.update(test_config)

    db_dir = os.path.dirname(os.path.abspath(app.config["DATABASE"]))
    os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(app.config["DATABASE"]) as conn:
        conn.executescript(SCHEMA)

    # ---------- 基础设施 ----------

    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA busy_timeout = 5000")
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @contextmanager
    def tx(db):
        """写事务：BEGIN IMMEDIATE 串行化并发写，异常即回滚。"""
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            db.execute("ROLLBACK")
            raise
        else:
            db.execute("COMMIT")

    @app.errorhandler(ApiError)
    def handle_api_error(err):
        return jsonify(ok=False, error=err.message), err.status

    # ---------- 查询助手 ----------

    def current_barrel(db):
        return db.execute("SELECT * FROM barrels ORDER BY id DESC LIMIT 1").fetchone()

    def require_open_barrel(db):
        barrel = current_barrel(db)
        if barrel is None:
            raise ApiError(409, "尚未建桶，请先填写桶况")
        if barrel["status"] != "OPEN":
            raise ApiError(409, "桶已封存，操作被拒绝")
        return barrel

    def active_plan(db, barrel_id):
        return db.execute(
            "SELECT * FROM plans WHERE barrel_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (barrel_id,),
        ).fetchone()

    def pending_item(db, barrel_id):
        """有待报（已领未报）的方案条目。"""
        return db.execute(
            """
            SELECT pi.*, b.code AS bag_code FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state = 'picked'
            ORDER BY pi.id DESC LIMIT 1
            """,
            (barrel_id,),
        ).fetchone()

    def reported_sums(db, plan_id):
        row = db.execute(
            "SELECT COALESCE(SUM(actual_total), 0) AS t, COALESCE(SUM(actual_colorant), 0) AS c "
            "FROM plan_items WHERE plan_id = ? AND state = 'reported'",
            (plan_id,),
        ).fetchone()
        return row["t"], row["c"]

    def parse_int(data, key, lo=None, hi=None):
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, f"{key} 必须为整数（克）")
        if lo is not None and v < lo:
            raise ApiError(400, f"{key} 不能小于 {lo}")
        if hi is not None and v > hi:
            raise ApiError(400, f"{key} 不能大于 {hi}")
        return v

    # ---------- 分装查询助手 ----------

    def limited_json(max_bytes, label):
        """读取 JSON 并强制请求体上限（按实际字节数，而非声明的 Content-Length）。"""
        body = request.get_data(cache=True)
        if len(body) > max_bytes:
            raise ApiError(413, f"{label}请求体 {len(body)} 字节，超过 {max_bytes} 字节上限")
        return request.get_json(silent=True) or {}

    def share_by_token(db, token):
        share = db.execute("SELECT * FROM shares WHERE token = ?", (token,)).fetchone()
        if share is None:
            raise ApiError(404, "份额凭据不存在")
        return share

    def posted_stats(db, share_id):
        """已入账（补账成功）的单据张数与克数合计。"""
        row = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(grams), 0) AS s FROM slips WHERE share_id = ?",
            (share_id,),
        ).fetchone()
        return row["n"], row["s"]

    def barrel_dispense(db, barrel):
        """某桶的分装账目：可预留克数、关台后待补克数、各份额明细。"""
        shares = db.execute(
            "SELECT * FROM shares WHERE barrel_id = ? ORDER BY id", (barrel["id"],)
        ).fetchall()
        reserved_open = 0    # 未关台份额的预留克数
        issued_closed = 0    # 已关台份额的实发克数（釉料已离桶）
        pending_post = 0     # 关台后待补克数 = 实发 − 已入账
        share_json = []
        for s in shares:
            n, posted = posted_stats(db, s["id"])
            pending = 0
            if s["status"] == "OPEN":
                reserved_open += s["grams"]
            else:
                issued_closed += s["issued_grams"]
                pending = s["issued_grams"] - posted
                pending_post += pending
            share_json.append({
                "id": s["id"], "token": s["token"], "grams": s["grams"],
                "status": s["status"], "slip_count": s["slip_count"],
                "issued_grams": s["issued_grams"], "returned_grams": s["returned_grams"],
                "posted_count": n, "posted_grams": posted, "pending_grams": pending,
                "created_at": s["created_at"], "closed_at": s["closed_at"],
            })
        available = barrel["total_weight"] - reserved_open - issued_closed
        return {
            "barrel_id": barrel["id"], "seal_token": barrel["seal_token"],
            "total_weight": barrel["total_weight"],
            "reserved_open": reserved_open, "issued": issued_closed,
            "available": available, "pending_post": pending_post,
            "shares": share_json,
        }

    # ---------- 页面 ----------

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/sw.js")
    def service_worker():
        # Service Worker 须从根路径下发才能控制整站（离线开单依赖它缓存页面）
        resp = app.send_static_file("sw.js")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # ---------- 状态 ----------

    @app.get("/api/state")
    def api_state():
        db = get_db()
        barrel = current_barrel(db)
        if barrel is None:
            return jsonify(ok=True, barrel=None, dispense=[])

        bags = [dict(r) for r in db.execute(
            "SELECT id, code, total_weight, colorant_weight, state FROM bags WHERE barrel_id = ? ORDER BY code",
            (barrel["id"],),
        )]
        plan = active_plan(db, barrel["id"])
        plan_json = None
        if plan is not None:
            items = [dict(r) for r in db.execute(
                """
                SELECT pi.id AS item_id, pi.seq, pi.state, pi.actual_total, pi.actual_colorant,
                       b.code, b.total_weight, b.colorant_weight
                FROM plan_items pi JOIN bags b ON b.id = pi.bag_id
                WHERE pi.plan_id = ? ORDER BY pi.seq
                """,
                (plan["id"],),
            )]
            plan_json = {
                "id": plan["id"], "status": plan["status"], "added_weight": plan["added_weight"],
                "base_total": plan["base_total"], "base_colorant": plan["base_colorant"],
                "items": items,
            }
        pend = pending_item(db, barrel["id"])
        pend_json = None
        if pend is not None:
            pend_json = {"item_id": pend["id"], "code": pend["bag_code"]}
        log = [dict(r) for r in db.execute(
            """
            SELECT b.code, pi.actual_total, pi.actual_colorant, pi.reported_at
            FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state = 'reported'
            ORDER BY pi.reported_at, pi.id
            """,
            (barrel["id"],),
        )]
        ratio_ok = 100 * barrel["colorant_weight"] == barrel["target_percent"] * barrel["total_weight"]
        dispense = [barrel_dispense(db, b) for b in db.execute(
            "SELECT * FROM barrels WHERE status = 'SEALED' ORDER BY id"
        )]
        return jsonify(ok=True, barrel={
            "id": barrel["id"],
            "total_weight": barrel["total_weight"],
            "colorant_weight": barrel["colorant_weight"],
            "weight_cap": barrel["weight_cap"],
            "target_percent": barrel["target_percent"],
            "status": barrel["status"],
            "seal_token": barrel["seal_token"],
            "sealed_at": barrel["sealed_at"],
            "ratio_ok": ratio_ok,
            "current_percent": round(100.0 * barrel["colorant_weight"] / barrel["total_weight"], 3)
            if barrel["total_weight"] else None,
        }, bags=bags, bag_count=len(bags),
            bag_weight_sum=sum(b["total_weight"] for b in bags),
            plan=plan_json, pending=pend_json, reported_log=log, dispense=dispense)

    # ---------- 建桶 ----------

    @app.post("/api/barrel")
    def api_create_barrel():
        data = request.get_json(silent=True) or {}
        total = parse_int(data, "total_weight", 0)
        colorant = parse_int(data, "colorant_weight", 0)
        cap = parse_int(data, "weight_cap", 1)
        target = parse_int(data, "target_percent", 0, 100)
        if colorant > total:
            raise ApiError(400, "色料重不能超过桶内总重")
        if total > cap:
            raise ApiError(400, "桶内总重已超过总重上限")
        db = get_db()
        with tx(db):
            existing = current_barrel(db)
            if existing is not None and existing["status"] == "OPEN":
                raise ApiError(409, "已有进行中的桶，请先封桶")
            cur = db.execute(
                "INSERT INTO barrels (total_weight, colorant_weight, weight_cap, target_percent) "
                "VALUES (?, ?, ?, ?)",
                (total, colorant, cap, target),
            )
        return jsonify(ok=True, barrel_id=cur.lastrowid)

    # ---------- 录袋 / 删袋 ----------

    @app.post("/api/bags")
    def api_add_bag():
        data = request.get_json(silent=True) or {}
        code = str(data.get("code", "")).strip()
        if not code or len(code) > 32:
            raise ApiError(400, "袋号必填且不超过 32 字符")
        total = parse_int(data, "total_weight", 1)
        colorant = parse_int(data, "colorant_weight", 0)
        if colorant > total:
            raise ApiError(400, "色料重不能超过标称总重")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(total_weight), 0) AS s FROM bags WHERE barrel_id = ?",
                (barrel["id"],),
            ).fetchone()
            if row["n"] >= MAX_BAGS:
                raise ApiError(409, f"最多录入 {MAX_BAGS} 袋")
            if row["s"] + total > MAX_BAG_WEIGHT:
                raise ApiError(409, f"釉粉合计不能超过 {MAX_BAG_WEIGHT} 克（10 千克）")
            try:
                db.execute(
                    "INSERT INTO bags (barrel_id, code, total_weight, colorant_weight) VALUES (?, ?, ?, ?)",
                    (barrel["id"], code, total, colorant),
                )
            except sqlite3.IntegrityError:
                raise ApiError(409, f"袋号 {code} 已存在")
            db.execute("UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?", (barrel["id"],))
        return jsonify(ok=True)

    @app.post("/api/bags/<int:bag_id>/delete")
    def api_delete_bag(bag_id):
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            bag = db.execute(
                "SELECT * FROM bags WHERE id = ? AND barrel_id = ?", (bag_id, barrel["id"])
            ).fetchone()
            if bag is None:
                raise ApiError(404, "袋不存在")
            if bag["state"] != "available":
                raise ApiError(409, "该袋已入方案或已领用，不能删除")
            db.execute("DELETE FROM bags WHERE id = ?", (bag_id,))
            db.execute("UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?", (barrel["id"],))
        return jsonify(ok=True)

    # ---------- 计算方案 ----------

    @app.post("/api/plan")
    def api_make_plan():
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，请先实称上报再重算")
            bags = db.execute(
                "SELECT id, code, total_weight, colorant_weight FROM bags "
                "WHERE barrel_id = ? AND state = 'available' ORDER BY code",
                (barrel["id"],),
            ).fetchall()
            capacity = barrel["weight_cap"] - barrel["total_weight"]
            result = find_min_weight_subset(
                [(b["id"], b["total_weight"], b["colorant_weight"]) for b in bags],
                barrel["target_percent"],
                barrel["total_weight"],
                barrel["colorant_weight"],
                capacity,
            )
            if result is None:
                return jsonify(ok=False, error="无解：现有余袋配不到目标比例或总重超限"), 200
            chosen_ids, added = result

            old = active_plan(db, barrel["id"])
            if old is not None:
                db.execute("UPDATE plans SET status = 'superseded' WHERE id = ?", (old["id"],))
                db.execute(
                    "UPDATE bags SET state = 'available' WHERE state = 'planned' AND id IN "
                    "(SELECT bag_id FROM plan_items WHERE plan_id = ? AND state = 'waiting')",
                    (old["id"],),
                )
                db.execute("DELETE FROM plan_items WHERE plan_id = ? AND state = 'waiting'", (old["id"],))

            cur = db.execute(
                "INSERT INTO plans (barrel_id, base_total, base_colorant, bags_version, added_weight, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (barrel["id"], barrel["total_weight"], barrel["colorant_weight"],
                 barrel["bags_version"], added,
                 "completed" if not chosen_ids else "active"),
            )
            plan_id = cur.lastrowid
            by_id = {b["id"]: b for b in bags}
            codes = []
            for seq, bag_id in enumerate(sorted(chosen_ids, key=lambda i: by_id[i]["code"]), start=1):
                db.execute(
                    "INSERT INTO plan_items (plan_id, bag_id, seq) VALUES (?, ?, ?)",
                    (plan_id, bag_id, seq),
                )
                db.execute("UPDATE bags SET state = 'planned' WHERE id = ?", (bag_id,))
                codes.append(by_id[bag_id]["code"])
        return jsonify(ok=True, plan_id=plan_id, added_weight=added, bag_codes=codes)

    # ---------- 领一袋 ----------

    @app.post("/api/pick")
    def api_pick():
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，请先实称上报后再领")
            plan = active_plan(db, barrel["id"])
            if plan is None:
                raise ApiError(409, "请先计算方案")
            rep_t, rep_c = reported_sums(db, plan["id"])
            if (barrel["total_weight"] != plan["base_total"] + rep_t
                    or barrel["colorant_weight"] != plan["base_colorant"] + rep_c):
                raise ApiError(409, "桶况已变化，拒领，请重新计算方案")
            if barrel["bags_version"] != plan["bags_version"]:
                raise ApiError(409, "余袋已变化，拒领，请重新计算方案")
            item = db.execute(
                "SELECT pi.*, b.code AS bag_code, b.total_weight AS nom_t, b.colorant_weight AS nom_c "
                "FROM plan_items pi JOIN bags b ON b.id = pi.bag_id "
                "WHERE pi.plan_id = ? AND pi.state = 'waiting' ORDER BY pi.seq LIMIT 1",
                (plan["id"],),
            ).fetchone()
            if item is None:
                raise ApiError(409, "方案袋已领完")
            db.execute(
                "UPDATE plan_items SET state = 'picked', picked_at = datetime('now') WHERE id = ?",
                (item["id"],),
            )
            db.execute("UPDATE bags SET state = 'picked' WHERE id = ?", (item["bag_id"],))
        return jsonify(ok=True, item_id=item["id"], code=item["bag_code"],
                       nominal_total=item["nom_t"], nominal_colorant=item["nom_c"])

    # ---------- 实称上报（重报只算一次） ----------

    @app.post("/api/report")
    def api_report():
        data = request.get_json(silent=True) or {}
        item_id = parse_int(data, "item_id", 1)
        actual_total = parse_int(data, "actual_total", 1)
        actual_colorant = parse_int(data, "actual_colorant", 0)
        if actual_colorant > actual_total:
            raise ApiError(400, "实称色料重不能超过实称总重")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            item = db.execute(
                "SELECT pi.*, b.code AS bag_code FROM plan_items pi "
                "JOIN plans p ON p.id = pi.plan_id JOIN bags b ON b.id = pi.bag_id "
                "WHERE pi.id = ? AND p.barrel_id = ?",
                (item_id, barrel["id"]),
            ).fetchone()
            if item is None:
                raise ApiError(404, "方案条目不存在")
            if item["state"] == "reported":
                if item["actual_total"] == actual_total and item["actual_colorant"] == actual_colorant:
                    return jsonify(ok=True, duplicate=True,
                                   message="重报已忽略，只记账一次",
                                   total_weight=barrel["total_weight"],
                                   colorant_weight=barrel["colorant_weight"])
                raise ApiError(409, "该袋已上报，重报数值不一致，已拒绝")
            if item["state"] != "picked":
                raise ApiError(409, "该袋尚未领用，不能上报")
            db.execute(
                "UPDATE plan_items SET state = 'reported', actual_total = ?, actual_colorant = ?, "
                "reported_at = datetime('now') WHERE id = ?",
                (actual_total, actual_colorant, item_id),
            )
            db.execute("UPDATE bags SET state = 'reported' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE barrels SET total_weight = total_weight + ?, colorant_weight = colorant_weight + ? "
                "WHERE id = ?",
                (actual_total, actual_colorant, barrel["id"]),
            )
            left = db.execute(
                "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                (item["plan_id"],),
            ).fetchone()["n"]
            if left == 0:
                db.execute("UPDATE plans SET status = 'completed' WHERE id = ?", (item["plan_id"],))
            new_total = barrel["total_weight"] + actual_total
            new_color = barrel["colorant_weight"] + actual_colorant
        return jsonify(ok=True, duplicate=False, total_weight=new_total, colorant_weight=new_color)

    # ---------- 封桶 ----------

    @app.post("/api/seal")
    def api_seal():
        db = get_db()
        with tx(db):
            barrel = current_barrel(db)
            if barrel is None:
                raise ApiError(409, "尚未建桶")
            if barrel["status"] == "SEALED":
                return jsonify(ok=True, seal_token=barrel["seal_token"],
                               sealed_at=barrel["sealed_at"], duplicate=True)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，不能封桶")
            plan = active_plan(db, barrel["id"])
            if plan is not None:
                waiting = db.execute(
                    "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                    (plan["id"],),
                ).fetchone()["n"]
                if waiting:
                    raise ApiError(409, "方案尚未领完，不能封桶")
            if 100 * barrel["colorant_weight"] != barrel["target_percent"] * barrel["total_weight"]:
                raise ApiError(409, "实际配比未达标，请补配（重新计算方案）")
            if barrel["total_weight"] > barrel["weight_cap"]:
                raise ApiError(409, "总重超限，不能封桶")
            token = f"QG-{barrel['id']:04d}-{secrets.token_hex(3).upper()}"
            db.execute(
                "UPDATE barrels SET status = 'SEALED', seal_token = ?, sealed_at = datetime('now') WHERE id = ?",
                (token, barrel["id"]),
            )
        return jsonify(ok=True, seal_token=token)

    # ---------- 分装：预留份额（库管凭合格签） ----------

    @app.post("/api/reserve")
    def api_reserve():
        data = request.get_json(silent=True) or {}
        seal = str(data.get("seal_token", "")).strip()
        grams = parse_int(data, "grams", 1)
        db = get_db()
        with tx(db):
            barrel = db.execute(
                "SELECT * FROM barrels WHERE seal_token = ?", (seal,)
            ).fetchone()
            if barrel is None:
                raise ApiError(404, "合格签不存在")
            if barrel["status"] != "SEALED":
                raise ApiError(409, "桶未封存，不能预留")
            available = barrel_dispense(db, barrel)["available"]
            if grams > available:
                raise ApiError(409, f"可预留不足：桶内未发且未预留仅剩 {available} 克")
            token = f"FS-{barrel['id']:04d}-{secrets.token_hex(4).upper()}"
            cur = db.execute(
                "INSERT INTO shares (barrel_id, token, grams) VALUES (?, ?, ?)",
                (barrel["id"], token, grams),
            )
        return jsonify(ok=True, share_id=cur.lastrowid, share_token=token,
                       barrel_id=barrel["id"], grams=grams)

    # ---------- 分装：关台停开（只传汇总，≤1 KiB，重复关台只退一次） ----------

    @app.post("/api/dispense/close")
    def api_close_share():
        data = limited_json(CLOSE_BODY_LIMIT, "关台")
        token = str(data.get("share_token", "")).strip()
        slip_count = parse_int(data, "slip_count", 0, MAX_SLIPS_PER_SHARE)
        total = parse_int(data, "total_grams", 0)
        db = get_db()
        with tx(db):
            share = share_by_token(db, token)
            if share["status"] == "CLOSED":
                if share["slip_count"] == slip_count and share["issued_grams"] == total:
                    return jsonify(ok=True, duplicate=True,
                                   returned_grams=share["returned_grams"],
                                   message="重复关台已忽略，未用克数只退一次")
                raise ApiError(409, "该份额已关台，汇总与首次关台不一致，拒收")
            if total > share["grams"]:
                raise ApiError(409, f"汇总实发 {total} 克超过预留 {share['grams']} 克，拒收")
            posted_n, posted_g = posted_stats(db, share["id"])
            if slip_count < posted_n or total < posted_g:
                raise ApiError(409, "汇总小于已入账单据，拒收")
            returned = share["grams"] - total
            db.execute(
                "UPDATE shares SET status = 'CLOSED', slip_count = ?, issued_grams = ?, "
                "returned_grams = ?, closed_at = datetime('now') WHERE id = ?",
                (slip_count, total, returned, share["id"]),
            )
        return jsonify(ok=True, duplicate=False, returned_grams=returned)

    # ---------- 分装：逐张补账（只传该单正文和凭据，≤8 KiB，重传只入账一次） ----------

    @app.post("/api/dispense/slip")
    def api_post_slip():
        data = limited_json(SLIP_BODY_LIMIT, "单据")
        token = str(data.get("share_token", "")).strip()
        ref = str(data.get("ref", "")).strip()
        if not ref or len(ref) > 64:
            raise ApiError(400, "单据凭据必填且不超过 64 字符")
        work_order = str(data.get("work_order", "")).strip()
        if not work_order or len(work_order) > MAX_WORK_ORDER_LEN:
            raise ApiError(400, f"工单号必填且不超过 {MAX_WORK_ORDER_LEN} 个字符")
        grams = parse_int(data, "grams", 1)
        seq = parse_int(data, "seq", 1, MAX_SLIPS_PER_SHARE)
        db = get_db()
        with tx(db):
            share = share_by_token(db, token)
            existing = db.execute(
                "SELECT * FROM slips WHERE share_id = ? AND ref = ?", (share["id"], ref)
            ).fetchone()
            if existing is not None:
                if (existing["work_order"] == work_order and existing["grams"] == grams
                        and existing["seq"] == seq):
                    return jsonify(ok=True, duplicate=True, message="重传已忽略，只入账一次")
                raise ApiError(409, "该凭据已入账，工单号或克数被改动，拒收")
            posted_n, posted_g = posted_stats(db, share["id"])
            if share["status"] == "CLOSED":
                if seq > share["slip_count"] or posted_n >= share["slip_count"]:
                    raise ApiError(409, "已关台停开，该单超出关台汇总单数，拒收")
                if posted_g + grams > share["issued_grams"]:
                    raise ApiError(409, "该单超出关台汇总实发克数，拒收")
            else:
                if posted_n >= MAX_SLIPS_PER_SHARE:
                    raise ApiError(409, f"每份额度最多开 {MAX_SLIPS_PER_SHARE} 张单")
                if posted_g + grams > share["grams"]:
                    raise ApiError(409, "合计超领：入账后将超过预留克数，拒收")
            db.execute(
                "INSERT INTO slips (share_id, ref, seq, work_order, grams) VALUES (?, ?, ?, ?, ?)",
                (share["id"], ref, seq, work_order, grams),
            )
        return jsonify(ok=True, duplicate=False, posted_count=posted_n + 1,
                       posted_grams=posted_g + grams)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
