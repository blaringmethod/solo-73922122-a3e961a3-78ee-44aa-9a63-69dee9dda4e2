"""计数格式端到端测试：开单/回报按份数处理、响应格式、混用与兼容旧库。"""

import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

MILLION = 1_000_000


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DYE_DB_PATH", str(db_file))
    from app.main import app
    with TestClient(app) as c:
        yield c


def _order(tank, quota, pieces):
    return {"initial_tank": tank, "water_changes": quota, "pieces": pieces}


def _state(client, oid, counts=True):
    r = client.get(f"/orders/{oid}" + ("?format=counts" if counts else ""))
    assert r.status_code == 200, r.text
    return r.json()


def test_create_with_count_format_echoes_counts(client):
    body = _order(
        {"B": 3}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [{"A": MILLION}, {"A": 999_999}]}])
    r = client.post("/orders?format=counts", json=body)
    assert r.status_code == 201
    s = r.json()
    # 槽况、预填组、清单都按份数返回，不逐份展开
    assert s["tank_dyes"] == {"B": 3}
    assert s["pieces"][0]["outcome_groups"] == [{"A": MILLION}, {"A": 999_999}]
    assert s["safe_actions"] == [{"type": "change"}]
    assert s["events"][0]["detail"]["initial_tank"] == {"B": 3}

    # 同一单后续动作默认仍是旧格式，加 format=counts 即计数格式
    s_default = _state(client, s["order_id"], counts=False)
    assert s_default["tank_dyes"] == ["B", "B", "B"]
    assert s_default["pieces"][0]["outcome_groups"][0] == ["A"] * MILLION
    assert s_default["safe_actions"] == [{"type": "change"}]

    # 换水后开洗：清单里出槽组保持计数
    r = client.post(f"/orders/{s['order_id']}/change?format=counts")
    assert r.status_code == 200
    s = r.json()
    assert s["tank_dyes"] == {}
    assert s["events"][-1]["detail"]["cleared_dyes"] == {"B": 3}
    assert s["safe_actions"][0]["possible_outcomes"] == [{"A": MILLION}, {"A": 999_999}]

    r = client.post(f"/orders/{s['order_id']}/wash?format=counts",
                    json={"piece_id": "p1"})
    assert r.status_code == 200
    s = r.json()
    assert s["status"] == "awaiting_report"
    assert s["events"][-1]["detail"]["tank_before"] == {}

    # 百万份回报：按份数命中预填组，不展开
    r = client.post(f"/orders/{s['order_id']}/report?format=counts",
                    json={"piece_id": "p1", "added_dyes": {"A": MILLION}})
    assert r.status_code == 200
    s = r.json()
    assert s["status"] == "done"
    assert s["tank_dyes"] == {"A": MILLION}
    assert s["events"][-1]["detail"] == {
        "piece_id": "p1", "added_dyes": {"A": MILLION},
        "tank_after": {"A": MILLION}}

    # 落库也只有整数，没有逐份数组
    conn = sqlite3.connect(os.environ["DYE_DB_PATH"])
    tank_json = conn.execute(
        "SELECT tank_json FROM orders WHERE order_id = ?", (s["order_id"],)).fetchone()[0]
    assert json.loads(tank_json) == {"A": MILLION}
    groups_json = conn.execute(
        "SELECT groups_json FROM pieces WHERE order_id = ? AND piece_id = 'p1'",
        (s["order_id"],)).fetchone()[0]
    assert json.loads(groups_json) == [{"A": MILLION}, {"A": 999_999}]
    conn.close()


def test_quantity_mismatch_is_rejected_and_progress_unchanged(client):
    body = _order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [{"A": 5}, {"A": 3}]}])
    oid = client.post("/orders?format=counts", json=body).json()["order_id"]
    client.post(f"/orders/{oid}/wash?format=counts", json={"piece_id": "p1"})

    # 4 份不是预填的 5 或 3：退回，暂停与进度不变
    r = client.post(f"/orders/{oid}/report?format=counts",
                    json={"piece_id": "p1", "added_dyes": {"A": 4}})
    assert r.status_code == 422
    assert "4" in str(r.json()["detail"])
    s = _state(client, oid)
    assert s["status"] == "awaiting_report"
    assert s["tank_dyes"] == {}
    assert s["pieces"][0]["washed"] is False

    # 掉到 3 份才收下
    r = client.post(f"/orders/{oid}/report?format=counts",
                    json={"piece_id": "p1", "added_dyes": {"A": 3}})
    assert r.status_code == 200
    assert r.json()["tank_dyes"] == {"A": 3}


def test_same_order_mixes_both_formats(client):
    # p1 预填计数，p2 预填旧列表；同一单里开单计数、回报旧格式、再回报计数
    body = _order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": [], "outcome_groups": [{"A": 2}]},
         {"piece_id": "p2", "compatible_dyes": ["A"],
          "outcome_groups": [["A", "A"], ["A", "A", "A"]]}])
    oid = client.post("/orders?format=counts", json=body).json()["order_id"]
    # 需要先换水清掉 B
    client.post(f"/orders/{oid}/change?format=counts")

    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    # 旧列表格式回报 2 份 A，与计数预填组等价
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A", "A"]})
    assert r.status_code == 200
    assert r.json()["tank_dyes"] == ["A", "A"]  # 默认响应仍是旧格式

    client.post(f"/orders/{oid}/wash?format=counts", json={"piece_id": "p2"})
    # 计数格式回报 3 份，命中 p2 的第二个预填组
    r = client.post(f"/orders/{oid}/report?format=counts",
                    json={"piece_id": "p2", "added_dyes": {"A": 3}})
    assert r.status_code == 200
    s = r.json()
    assert s["status"] == "done"
    assert s["tank_dyes"] == {"A": 5}  # 2 份 + 3 份，按种累加
    # 默认格式读同一单：账目展开为 5 个 A
    s = _state(client, oid, counts=False)
    assert s["tank_dyes"] == ["A"] * 5
    # 流水按默认格式逐份展开，按计数格式则为份数
    assert s["events"][-1]["detail"]["added_dyes"] == ["A", "A", "A"]
    s = _state(client, oid, counts=True)
    assert s["events"][-1]["detail"]["added_dyes"] == {"A": 3}


def test_legacy_order_rows_still_readable(client):
    """旧库里的订单（槽况/预填组存成逐份名称数组）照常查询与续洗。"""
    # 先按旧格式建一单，并把库内表示改写成旧版数组形态
    body = _order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}])
    r = client.post("/orders", json=body)
    oid = r.json()["order_id"]
    conn = sqlite3.connect(os.environ["DYE_DB_PATH"])
    conn.execute("UPDATE orders SET tank_json = ? WHERE order_id = ?",
                 (json.dumps(["B"]), oid))
    conn.execute("UPDATE pieces SET groups_json = ? WHERE order_id = ?",
                 (json.dumps([[], ["A"]]), oid))
    conn.commit()
    conn.close()

    s = _state(client, oid, counts=True)
    assert s["tank_dyes"] == {"B": 1}
    assert s["pieces"][0]["outcome_groups"] == [{}, {"A": 1}]
    assert s["safe_actions"] == [{"type": "change"}]
    s = _state(client, oid, counts=False)
    assert s["tank_dyes"] == ["B"]
    assert s["pieces"][0]["outcome_groups"] == [[], ["A"]]

    # 旧单照常开洗、按旧格式回报
    client.post(f"/orders/{oid}/change")
    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A"]})
    assert r.status_code == 200
    assert r.json()["tank_dyes"] == ["A"]
    # 新写入落到计数对象，旧单从此也按种存储
    conn = sqlite3.connect(os.environ["DYE_DB_PATH"])
    tank_json = conn.execute(
        "SELECT tank_json FROM orders WHERE order_id = ?", (oid,)).fetchone()[0]
    conn.close()
    assert json.loads(tank_json) == {"A": 1}


def test_count_validation(client):
    # 负数、小数、字符串份数都拒收
    for bad in ({"A": -1}, {"A": 1.5}, {"A": "10"}):
        r = client.post("/orders", json=_order(
            bad, 0, [{"compatible_dyes": [], "outcome_groups": [[]]}]))
        assert r.status_code == 422, bad
    # 单种染料至少支持 100 万份
    r = client.post("/orders?format=counts", json=_order(
        {}, 0,
        [{"compatible_dyes": ["A"], "outcome_groups": [{"A": MILLION}]}]))
    assert r.status_code == 201
    # 超过 3 种染料（计数格式同样受限）
    r = client.post("/orders", json=_order(
        {"A": 1}, 0,
        [{"compatible_dyes": ["B", "C", "D"], "outcome_groups": [{"E": 1}]}]))
    assert r.status_code == 422


def test_wash_and_change_rules_unchanged_with_counts(client):
    # 槽内 B、无额度、布只能接触 A → 停洗，与旧行为一致
    r = client.post("/orders?format=counts", json=_order(
        {"B": 2}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [{}]}]))
    s = r.json()
    assert s["safe_actions"] == []
    assert "停洗" in s["blocked_reason"]
    # 有额度则唯一安全动作是换水
    r = client.post("/orders?format=counts", json=_order(
        {"B": 2}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [{}]}]))
    s = r.json()
    assert [a["type"] for a in s["safe_actions"]] == ["change"]
    oid = s["order_id"]
    assert client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"}).status_code == 422
    assert client.get(f"/orders/{oid}?format=counts").json()["tank_dyes"] == {"B": 2}


def test_counts_body_field_selects_response_format(client):
    # 请求体里的 format 也算数（/docs 里不用改 URL 即可试）
    r = client.post("/orders", params={"format": "counts"}, json=_order(
        {"A": 2}, 0, [{"compatible_dyes": ["A"], "outcome_groups": [{}]}]))
    assert r.status_code == 201
    assert r.json()["tank_dyes"] == {"A": 2}

    oid = r.json()["order_id"]
    r = client.post(f"/orders/{oid}/wash",
                    json={"piece_id": "p1", "format": "counts"})
    assert r.status_code == 200
    assert r.json()["tank_dyes"] == {"A": 2}
    # 请求体字段优先于查询参数
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": {},
                          "format": "counts"})
    assert r.status_code == 200
    assert r.json()["tank_dyes"] == {"A": 2}


def test_openapi_documents_both_formats(client):
    spec = client.get("/openapi.json").json()
    order_schema = spec["components"]["schemas"]["OrderIn"]["properties"]["initial_tank"]
    assert "anyOf" in order_schema or "oneOf" in order_schema
    # 计数参数在 /docs 里可见
    params = spec["paths"]["/orders"]["post"].get("parameters", [])
    assert any(p["name"] == "format" for p in params)
