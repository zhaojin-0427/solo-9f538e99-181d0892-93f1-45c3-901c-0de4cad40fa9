import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "glaze.db")


@pytest.fixture()
def client(db_path):
    return create_app({"DATABASE": db_path, "TESTING": True}).test_client()


# ---------- 小助手 ----------

def sealed_barrel(c, total=1000, colorant=100, cap=2000, target=10):
    """建一只已在目标配比的桶并直接封桶，返回合格签。"""
    r = c.post("/api/barrel", json={
        "total_weight": total, "colorant_weight": colorant,
        "weight_cap": cap, "target_percent": target})
    assert r.status_code == 200, r.get_json()
    assert c.post("/api/plan", json={}).get_json()["ok"]
    r = c.post("/api/seal", json={})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["seal_token"]


def reserve(c, seal, grams):
    return c.post("/api/reserve", json={"seal_token": seal, "grams": grams})


def make_share(c, seal, grams):
    r = reserve(c, seal, grams)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["share_token"]


def close(c, token, count, total):
    return c.post("/api/dispense/close", json={
        "share_token": token, "slip_count": count, "total_grams": total})


def post_slip(c, token, ref, seq, work_order, grams):
    return c.post("/api/dispense/slip", json={
        "share_token": token, "ref": ref, "seq": seq,
        "work_order": work_order, "grams": grams})


def dispense_state(c, barrel_id=1):
    st = c.get("/api/state").get_json()
    for b in st["dispense"]:
        if b["barrel_id"] == barrel_id:
            return b
    return None


# ---------- 预留 ----------

def test_reserve_and_available(client):
    seal = sealed_barrel(client)  # 桶实重 1000 克
    t1 = make_share(client, seal, 400)
    assert t1.startswith("FS-")
    b = dispense_state(client)
    assert b["available"] == 600 and b["reserved_open"] == 400
    make_share(client, seal, 600)  # 余量全部留给别台
    assert dispense_state(client)["available"] == 0
    r = reserve(client, seal, 1)
    assert r.status_code == 409 and "可预留不足" in r.get_json()["error"]


def test_reserve_validation(client):
    seal = sealed_barrel(client)
    assert reserve(client, "QG-9999-XXXXXX", 10).status_code == 404  # 合格签不存在
    assert reserve(client, seal, 0).status_code == 400               # 克数须为正整数
    assert reserve(client, seal, 10.5).status_code == 400            # 须整数克
    # 未封桶的桶没有合格签，凭任何签都预留不到它
    c2 = client.post("/api/barrel", json={
        "total_weight": 100, "colorant_weight": 10, "weight_cap": 500, "target_percent": 10})
    assert c2.status_code == 200  # 封桶后可开新桶，旧桶份额不受影响
    assert dispense_state(client)["available"] == 1000


# ---------- 关台 ----------

def test_close_refund_and_duplicate_only_once(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 400)
    r = close(client, token, 2, 150)
    assert r.status_code == 200 and r.get_json()["returned_grams"] == 250
    b = dispense_state(client)
    assert b["available"] == 850 and b["issued"] == 150 and b["pending_post"] == 150

    # 重复关台（同汇总）：只退一次，可预留不再变
    r = close(client, token, 2, 150)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert r.get_json()["returned_grams"] == 250
    assert dispense_state(client)["available"] == 850

    # 重复关台（汇总不一致）：拒收
    assert close(client, token, 3, 150).status_code == 409
    assert close(client, token, 2, 151).status_code == 409

    # 退回的 250 克立即可供别台预留
    t2 = make_share(client, seal, 850)
    assert dispense_state(client)["available"] == 0
    assert t2


def test_close_validation(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 100)
    assert close(client, token, 1, 101).status_code == 409      # 汇总超预留
    assert close(client, token, 2049, 0).status_code == 400     # 单数超 2048
    assert close(client, token, -1, 0).status_code == 400       # 负数
    assert close(client, "FS-9999-XXXX", 0, 0).status_code == 404


def test_close_body_limit_1kib(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 100)
    big = b'{"share_token": "' + token.encode() + b'", "slip_count": 0, "total_grams": 0, "pad": "' \
        + b"x" * 2000 + b'"}'
    r = client.post("/api/dispense/close", data=big, content_type="application/json")
    assert r.status_code == 413 and "1024" in r.get_json()["error"]
    # 正常汇总请求体远小于 1 KiB，不受影响
    assert close(client, token, 0, 0).status_code == 200


def test_close_less_than_posted_rejected(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    assert post_slip(client, token, "r1", 1, "WO-1", 100).status_code == 200
    assert post_slip(client, token, "r2", 2, "WO-2", 100).status_code == 200
    assert close(client, token, 1, 200).status_code == 409   # 单数小于已入账
    assert close(client, token, 2, 150).status_code == 409   # 克数小于已入账
    assert close(client, token, 2, 200).status_code == 200


# ---------- 补账 ----------

def test_slip_out_of_order_after_close(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    assert close(client, token, 3, 300).status_code == 200
    # 乱序补账：2 -> 3 -> 1
    assert post_slip(client, token, "r2", 2, "WO-2", 100).status_code == 200
    assert dispense_state(client)["pending_post"] == 200
    assert post_slip(client, token, "r3", 3, "WO-3", 120).status_code == 200
    assert dispense_state(client)["pending_post"] == 80
    assert post_slip(client, token, "r1", 1, "WO-1", 80).status_code == 200
    b = dispense_state(client)
    assert b["pending_post"] == 0
    share = b["shares"][0]
    assert share["posted_count"] == 3 and share["posted_grams"] == 300


def test_slip_idempotent_and_tamper_rejected(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    close(client, token, 2, 300)
    assert post_slip(client, token, "r1", 1, "WO-1", 100).status_code == 200
    # 重传同一张：只入账一次
    r = post_slip(client, token, "r1", 1, "WO-1", 100)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert dispense_state(client)["shares"][0]["posted_grams"] == 100
    # 工单号或克数改过：拒收
    assert post_slip(client, token, "r1", 1, "WO-1", 101).status_code == 409
    assert post_slip(client, token, "r1", 1, "WO-9", 100).status_code == 409
    assert dispense_state(client)["shares"][0]["posted_grams"] == 100


def test_slip_validation(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    assert post_slip(client, token, "r1", 1, "W" * 64, 10).status_code == 200   # 64 字符可行
    assert post_slip(client, token, "r2", 2, "W" * 65, 10).status_code == 400   # 65 拒收
    assert post_slip(client, token, "r3", 3, "", 10).status_code == 400         # 工单号必填
    assert post_slip(client, token, "r4", 4, "WO", 0).status_code == 400        # 克数须正整数
    assert post_slip(client, token, "r5", 5, "WO", 10.5).status_code == 400     # 须整数
    assert post_slip(client, token, "", 6, "WO", 10).status_code == 400         # 凭据必填
    assert post_slip(client, token, "r7", 0, "WO", 10).status_code == 400       # 序号从 1 起
    assert post_slip(client, token, "r8", 2049, "WO", 10).status_code == 400    # 序号超 2048


def test_slip_body_limit_8kib(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    big = b'{"share_token": "' + token.encode() + b'", "ref": "r1", "seq": 1, "work_order": "WO", ' \
        + b'"grams": 10, "pad": "' + b"x" * 9000 + b'"}'
    r = client.post("/api/dispense/slip", data=big, content_type="application/json")
    assert r.status_code == 413 and "8192" in r.get_json()["error"]


def test_slip_exceeds_close_summary_rejected(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 500)
    close(client, token, 1, 100)
    assert post_slip(client, token, "r1", 1, "WO-1", 101).status_code == 409  # 超汇总克数
    assert post_slip(client, token, "r1", 1, "WO-1", 100).status_code == 200
    assert post_slip(client, token, "r2", 2, "WO-2", 10).status_code == 409   # 超汇总单数（关台停开）


def test_open_share_server_side_cap(client):
    seal = sealed_barrel(client)
    token = make_share(client, seal, 100)
    assert post_slip(client, token, "r1", 1, "WO-1", 60).status_code == 200
    r = post_slip(client, token, "r2", 2, "WO-2", 50)
    assert r.status_code == 409 and "超领" in r.get_json()["error"]  # 合计不能超领
    assert post_slip(client, token, "r2", 2, "WO-2", 40).status_code == 200
    r = close(client, token, 2, 100)
    assert r.status_code == 200 and r.get_json()["returned_grams"] == 0


# ---------- 重启后仍可补账 ----------

def test_restart_allows_late_posting(db_path):
    c1 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    seal = sealed_barrel(c1)
    token = make_share(c1, seal, 500)
    close(c1, token, 2, 300)
    assert post_slip(c1, token, "r1", 1, "WO-1", 100).status_code == 200

    # 模拟服务重启：同一数据库文件新建应用实例
    c2 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    assert dispense_state(c2)["pending_post"] == 200
    assert post_slip(c2, token, "r2", 2, "WO-2", 200).status_code == 200
    assert dispense_state(c2)["pending_post"] == 0
    # 重启后重复关台仍只退一次（桶 1000 - 实发 300 = 可预留 700，退回的 200 已在其中）
    r = close(c2, token, 2, 300)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert dispense_state(c2)["available"] == 700


# ---------- 多桶/多份额账目 ----------

def test_multi_barrel_dispense_state(client):
    seal1 = sealed_barrel(client, total=1000, colorant=100)
    t1 = make_share(client, seal1, 300)
    close(client, t1, 1, 200)  # 桶1：退 100，待补 200

    seal2 = sealed_barrel(client, total=500, colorant=50)  # 第二只桶
    make_share(client, seal2, 120)

    st = client.get("/api/state").get_json()
    assert len(st["dispense"]) == 2
    b1, b2 = st["dispense"]
    assert (b1["available"], b1["pending_post"], b1["issued"]) == (800, 200, 200)
    assert (b2["available"], b2["reserved_open"]) == (380, 120)
