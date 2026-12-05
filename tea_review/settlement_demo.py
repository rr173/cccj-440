"""Runnable end-to-end call example for the consignment settlement feature.

Starts the real HTTP server on an ephemeral port with a throwaway database,
drives the complete existing review -> production workflow to obtain a formal
production batch, then walks through the settlement headline process:

    sale -> multi-workshop payment instruction -> source correction while the
    instruction is in transit -> partial bank receipt -> reconciliation and
    restart-style re-reading.

Every HTTP call is printed (method + path + request body) together with the
key response fields, and the script asserts the accounting invariants.

Run:
    python3 -m tea_review.settlement_demo
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request

from tea_review.app.server import build_server


BASE = ""


def call(method: str, path: str, body=None, token: str | None = None,
          request_id: str | None = None, *, quiet: bool = False):
    url = BASE + path
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        payload = dict(body)
        if request_id is not None:
            payload.setdefault("request_id", request_id)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        status = e.code
        parsed = json.loads(e.read().decode("utf-8"))
    if not quiet:
        print(f"\n>>> {method} {path}")
        if body is not None:
            print("    request : " + json.dumps(body, ensure_ascii=False))
        snippet = json.dumps(parsed, ensure_ascii=False, default=str)
        if len(snippet) > 1400:
            snippet = snippet[:1400] + " …"
        print(f"    {status} response: {snippet}")
    if status != 200:
        raise SystemExit(f"call failed: {method} {path} -> {status} {parsed}")
    return parsed["data"]


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def login(username: str, password: str) -> str:
    return call("POST", "/auth/login",
                {"username": username, "password": password},
                quiet=True)["token"]


def bootstrap_formal_batch(admin: str, prod: str, revs: list[str]):
    """Create a 1000 g blended formal batch: 600 g RA (S01 甲山) +
    400 g RB (S02 乙山), exactly matching the production input ratio."""
    line("0. 准备正式生产批（复用既有 评审→揭盲→授权→投料 流程）")
    ra = call("POST", "/raw-batches", {
        "code": "RA-DEMO", "submitter_id": 1, "initial_weight_g": 1200,
        "description": "甲山春茶 600g 投料配方"}, token=admin)
    rb = call("POST", "/raw-batches", {
        "code": "RB-DEMO", "submitter_id": 2, "initial_weight_g": 800,
        "description": "乙山夏茶 400g 投料配方"}, token=admin)
    rid = call("POST", "/rounds", {"code": "R-SETTLE-DEMO"},
               token=admin)["id"]
    sample = call("POST", f"/rounds/{rid}/samples/mix", {
        "recipe": [{"batch_id": ra["id"], "weight_g": 600},
                   {"batch_id": rb["id"], "weight_g": 400}],
        "drinkable_note": "85℃ 3 分钟"}, token=admin)
    sid = sample["id"]
    for i in range(1, 5):
        g = call("POST", f"/rounds/{rid}/groups",
                 {"name": f"第{i}组"}, token=admin)
        call("POST", f"/groups/{g['id']}/members",
             {"user_id": i + 1}, token=admin)  # rev1..rev4 = users 2..5
    for i, score in enumerate([80, 82, 85, 90]):
        call("POST", f"/samples/{sid}/scores", {"score": score}, token=revs[i])
    call("POST", f"/rounds/{rid}/seal", token=admin)
    call("POST", f"/rounds/{rid}/unblind", token=admin)
    call("POST", f"/rounds/{rid}/authorize", token=admin)
    plist = call("GET", "/production/list", token=prod)
    auth_id = next(a["authorization_id"] for a in plist
                   if a["round_id"] == rid and a["status"] == "active")
    pb = call("POST", f"/authorizations/{auth_id}/produce", {
        "code": "PB-DEMO-SETTLE", "total_weight_g": 1000}, token=prod)
    print(f"    正式生产批: {pb['code']} id={pb['id']}，投料: "
          + ", ".join(f"{i['batch_code']}={i['weight_g']}g"
                      f"(提交者快照 {i['submitter_id_snapshot']})"
                      for i in pb["inputs"]))
    return pb["id"], ra["id"]


def main() -> None:
    global BASE
    db_dir = tempfile.mkdtemp(prefix="tea_settle_demo_")
    db_path = os.path.join(db_dir, "settle_demo.db")
    server = build_server("127.0.0.1", 0, db_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)
    BASE = f"http://127.0.0.1:{port}/api/v1"
    print(f"settlement demo server: {BASE} (db={db_path})")
    try:
        admin = login("admin", "admin123")
        prod = login("prod1", "prod123")
        revs = [login(f"rev{i}", "review123") for i in range(1, 5)]
        sub1 = login("sub1", "sub123")
        sub3 = login("sub3", "sub123")

        pb_id, ra_id = bootstrap_formal_batch(admin, prod, revs)

        line("1. 站务登记代销销售：单号 SL-DEMO-1，售出整批 1000g，实收 100.00 元")
        sale = call("POST", "/consignment/sales", {
            "sale_no": "SL-DEMO-1",
            "production_batch_id": pb_id,
            "sold_weight_g": 1000,
            "received_cents": 10000,
            "note": "拼配茶整批代销"}, token=admin,
            request_id="demo-sale-1")
        print("    逐笔分账（按实际投料重量占比，最大余数法）:")
        for l in sale["allocation"]:
            print(f"      {l['batch_code']} -> {l['submitter_name']} "
                  f"({l['submitter_code']}): {l['amount_cents']/100:.2f} 元")

        line("2. 同一请求编号重送相同内容 -> 返回原结果（幂等）")
        replay = call("POST", "/consignment/sales", {
            "sale_no": "SL-DEMO-1",
            "production_batch_id": pb_id,
            "sold_weight_g": 1000,
            "received_cents": 10000,
            "note": "拼配茶整批代销"}, token=admin,
            request_id="demo-sale-1")
        assert replay["id"] == sale["id"]
        print(f"    重放返回同一销售 id={replay['id']}，未产生重复单据")

        line("3. 站务一次向财务发出含两家作坊的付款指令 PI-DEMO-1")
        inst = call("POST", "/payment-instructions", {
            "instruction_no": "PI-DEMO-1",
            "note": "11月拼配茶代销货款",
            "items": [
                {"submitter_id": 1, "amount_cents": 6000},  # 甲山 RA 60%
                {"submitter_id": 2, "amount_cents": 4000},  # 乙山 RB 40%
            ]}, token=admin, request_id="demo-pi-1")
        item_s01 = next(i for i in inst["items"] if i["submitter_id"] == 1)
        item_s02 = next(i for i in inst["items"] if i["submitter_id"] == 2)

        line("4. 付款途中发生原料来源更正：RA-DEMO 由甲山 S01 更正为丙山 S03")
        call("POST", f"/raw-batches/{ra_id}/correct-source", {
            "new_submitter_id": 3, "reason": "批次标签溯源纠错（演示）"},
            token=admin, request_id="demo-correction-1")
        detail = call("GET", f"/consignment/sales/{sale['id']}", token=admin)
        print(f"    销售分账已重算到第 {detail['allocation_version']} 版：")
        for l in detail["allocation"]:
            print(f"      {l['batch_code']} -> 现归属 "
                  f"{l['submitter_name']} ({l['submitter_code']}): "
                  f"{l['amount_cents']/100:.2f} 元")

        line("5. 后来收到部分银行回单：原指令 S01 行到账 20.00 元（仍记原收款人）")
        call("POST", "/bank-receipts", {
            "receipt_no": "BR-DEMO-1",
            "item_id": item_s01["item_id"],
            "amount_cents": 2000,
            "note": "银行回单（部分到账）"}, token=admin,
            request_id="demo-br-1")
        call("POST", "/bank-receipts", {
            "receipt_no": "BR-DEMO-2",
            "item_id": item_s02["item_id"],
            "amount_cents": 4000}, token=admin, request_id="demo-br-2")

        line("6. 按作坊核对：应得 / 已到账 / 指令未结 / 扣减后余额")
        recon = call("GET", "/settlement/workshops", token=admin, quiet=True)
        for w in recon:
            print(f"    {w['code']} {w['name']}: 应得 {w['earned_cents']/100:7.2f} "
                  f"| 已到账 {w['received_cents']/100:7.2f} "
                  f"| 指令未结 {w['instruction_open_cents']/100:7.2f} "
                  f"| 扣减后余额 {w['balance_cents']/100:7.2f} 元")

        line("7. 提交者视角：sub1（甲山）与 sub3（丙山）查自己的结算")
        mine1 = call("GET", "/my/settlement", token=sub1, quiet=True)
        print(f"    sub1 甲山: 余额 {mine1['account']['balance_cents']/100:.2f} 元 "
              f"（更正后应得已转出；原指令回单仍记甲山，负余额抵扣后续收入）")
        mine3 = call("GET", "/my/settlement", token=sub3, quiet=True)
        print(f"    sub3 丙山: 应得 {mine3['account']['earned_cents']/100:.2f} 元，"
              f"销售单 {[s['sale_no'] for s in mine3['sales']]}")

        # ---- invariants asserted by the demo itself ----
        r = {w["code"]: w for w in recon}
        assert r["S01"]["earned_cents"] == 0
        assert r["S01"]["received_cents"] == 2000
        assert r["S01"]["instruction_open_cents"] == 4000
        assert r["S01"]["balance_cents"] == -6000
        assert r["S02"]["received_cents"] == 4000
        assert r["S02"]["balance_cents"] == 0
        assert r["S03"]["earned_cents"] == 6000
        assert mine1["account"]["balance_cents"] == -6000
        assert mine3["account"]["earned_cents"] == 6000

        line("完成：全部断言通过。数据库文件保留在 " + db_path)
        print("    可继续用 examples/settlement_curl.sh 对照手工调用。")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == "__main__":
    main()
