#!/usr/bin/env python3
"""续洗服务演示（仅用标准库，可直接 `python scripts/demo.py`）。

流程：
1. 开单：槽内已有染料 B，换水额度 1 次；两块布。
2. 按 safe_actions 清单执行换水/开洗。
3. 用同一份开单数据创建两单，分别回报同一块布的两种不同出槽结果，
   对应在 /docs 页面上手工试不同结果的玩法。
4. 计数格式：单种染料 100 万份，开单、换水、开洗、回报全程按份数
   （`format=counts`），响应只返回整数份数，不逐份展开。
5. 同一单混用：计数格式开单，先用旧名称列表回报一块布，再用计数映射回报另一块布。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
MILLION = 1_000_000


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, status, state):
    print(f"\n== {title} [{status}] ==")
    if isinstance(state, dict) and "safe_actions" in state:
        print(json.dumps({
            "order_id": state["order_id"],
            "status": state["status"],
            "tank_dyes": state["tank_dyes"],
            "water_changes_left": state["water_changes_left"],
            "pending_piece": state["pending_piece"],
            "safe_actions": state["safe_actions"],
            "blocked_reason": state["blocked_reason"],
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(state, ensure_ascii=False, indent=2))


ORDER = {
    "initial_tank": {"B": 1},
    "water_changes": 1,
    "pieces": [
        {"piece_id": "p1", "compatible_dyes": ["A"],
         "outcome_groups": [[], ["A"]]},
        {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [[]]},
    ],
}

COUNTS_ORDER = {
    "initial_tank": {"B": 1},
    "water_changes": 1,
    "pieces": [
        {"piece_id": "p1", "compatible_dyes": ["A"],
         "outcome_groups": [{"A": MILLION}, {"A": MILLION - 1}]},
        {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [{}]},
    ],
}

MIXED_ORDER = {
    "initial_tank": {"B": 1},
    "water_changes": 1,
    "pieces": [
        {"piece_id": "p1", "compatible_dyes": ["A"],
         "outcome_groups": [["A", "A"], ["A"]]},
        {"piece_id": "p2", "compatible_dyes": ["A"],
         "outcome_groups": [{"A": 3}]},
    ],
}


def run(outcome):
    status, state = call("POST", "/orders", ORDER)
    assert status == 201, state
    oid = state["order_id"]
    show(f"开单（计划回报 {outcome}）", status, state)

    # 清单驱动：有什么安全动作就做什么，直到 done 或无路可走
    while state["status"] != "done":
        if state["blocked_reason"]:
            print(">>", state["blocked_reason"])
            break
        actions = state["safe_actions"]
        if not actions:
            print(">> 无路可走，停洗")
            break
        first = actions[0]
        if first["type"] == "change":
            status, state = call("POST", f"/orders/{oid}/change")
            show("换水", status, state)
        elif first["type"] == "wash":
            pid = first["piece_id"]
            status, state = call("POST", f"/orders/{oid}/wash",
                                 {"piece_id": pid})
            show(f"开洗 {pid}（入槽暂停）", status, state)
            if state["status"] == "awaiting_report":
                # p1 用本次演示指定的出槽结果；其余布按其预填的第一组回报
                piece = next(p for p in state["pieces"]
                             if p["piece_id"] == pid)
                added = outcome if pid == "p1" else piece["outcome_groups"][0]
                status, state = call("POST", f"/orders/{oid}/report",
                                     {"piece_id": pid, "added_dyes": added})
                show(f"回报 {pid} 出槽结果 {added}", status, state)
                if status >= 400:
                    print(">> 回报被拒收，结束演示")
                    return state
    return state


def run_counts():
    """100 万份：计数格式开单，按份数回报。"""
    status, state = call("POST", "/orders?format=counts", COUNTS_ORDER)
    assert status == 201, state
    oid = state["order_id"]
    show("计数格式开单（单种 1,000,000 份）", status, state)
    assert state["tank_dyes"] == {"B": 1}
    assert state["pieces"][0]["outcome_groups"] == [
        {"A": MILLION}, {"A": MILLION - 1}]

    status, state = call("POST", f"/orders/{oid}/change?format=counts")
    show("计数格式换水", status, state)

    status, state = call("POST", f"/orders/{oid}/wash?format=counts",
                         {"piece_id": "p1"})
    show("计数格式开洗 p1", status, state)

    # 错量回报应被退回（预填 100 万 / 99 万 9999）
    status, state = call("POST", f"/orders/{oid}/report?format=counts",
                         {"piece_id": "p1",
                          "added_dyes": {"A": MILLION - 2}})
    show("错量回报（应被拒收）", status, state)
    assert status == 422, state

    status, state = call("POST", f"/orders/{oid}/report?format=counts",
                         {"piece_id": "p1", "added_dyes": {"A": MILLION}})
    show("计数格式回报 p1：1,000,000 份", status, state)

    status, state = call("POST", f"/orders/{oid}/wash?format=counts",
                         {"piece_id": "p2"})
    show("计数格式开洗 p2", status, state)
    status, state = call("POST", f"/orders/{oid}/report?format=counts",
                         {"piece_id": "p2", "added_dyes": {}})
    show("计数格式回报 p2：无新增", status, state)
    assert state["status"] == "done"
    assert state["tank_dyes"] == {"A": MILLION}
    return state


def run_mixed():
    """同一单：计数开单 → 旧列表回报 → 计数映射回报。"""
    status, state = call("POST", "/orders?format=counts", MIXED_ORDER)
    assert status == 201, state
    oid = state["order_id"]
    show("混用格式开单", status, state)

    status, state = call("POST", f"/orders/{oid}/change")
    show("换水（默认格式）", status, state)

    status, state = call("POST", f"/orders/{oid}/wash",
                         {"piece_id": "p1"})
    show("开洗 p1（旧格式）", status, state)
    # 旧列表回报 2 份 A，与预填的计数组 {} 无关；p1 预填的是 ["A","A"] / ["A"]
    status, state = call("POST", f"/orders/{oid}/report",
                         {"piece_id": "p1", "added_dyes": ["A", "A"]})
    show("旧列表回报 p1：['A','A']", status, state)
    assert state["tank_dyes"] == ["A", "A"]

    status, state = call("POST", f"/orders/{oid}/wash",
                         {"piece_id": "p2", "format": "counts"})
    show("开洗 p2（请求体选计数格式）", status, state)
    status, state = call("POST", f"/orders/{oid}/report?format=counts",
                         {"piece_id": "p2", "added_dyes": {"A": 3}})
    show("计数映射回报 p2：{'A': 3}", status, state)
    assert state["status"] == "done"
    assert state["tank_dyes"] == {"A": 5}  # 2 份 + 3 份
    return state


def main():
    # 健康检查
    status, body = call("GET", "/healthz")
    if status != 200:
        print(f"服务不可达：{status} {body}", file=sys.stderr)
        sys.exit(1)
    print("healthz:", body)

    state_a = run([])       # p1 出槽不新增染料
    state_b = run(["A"])    # 同一块布 p1 的另一种出槽结果
    assert state_a["status"] == "done" and state_b["status"] == "done"
    print("\n两种出槽结果均在额度内洗完，演示完成。")

    run_counts()
    run_mixed()
    print("\n计数格式与新旧格式混用演示完成。")


if __name__ == "__main__":
    main()
