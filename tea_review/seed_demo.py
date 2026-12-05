"""End-to-end demonstration of the full station workflow.

Runs entirely against the service layer with a throwaway database and
prints every role-specific view.  Usage:

    python -m tea_review.seed_demo
"""
from __future__ import annotations

import json
import os
import tempfile

from tea_review.app import db
from tea_review.app.services import Service
from tea_review.tests.helpers import batch, sub_id, uid, user


def line(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def show(label: str, obj) -> None:
    print(f"\n-- {label} --")
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    db_path = os.path.join(tempfile.mkdtemp(prefix="tea_demo_"), "demo.db")
    conn = db.connect(db_path)
    db.seed_data(conn)
    s = Service(conn)

    admin = user(s, "admin")
    prod = user(s, "prod1")
    reviewers = [user(s, f"rev{i}") for i in range(1, 5)]

    line("1. 原茶批入库（提交者重量入账）")
    s.create_raw_batch(admin, "T-A", sub_id(s, "S01"), 1000, "头春")
    s.create_raw_batch(admin, "T-B", sub_id(s, "S02"), 800, "二春")
    show("原批账户", s.list_raw_batches(admin))

    line("2. 开评审轮次，按配方称量混成盲样")
    rid = s.create_round(admin, "DEMO-R1")["id"]
    s1 = s.mix_sample(admin, rid, [
        {"batch_id": batch(s, "T-A")["id"], "weight_g": 300},
        {"batch_id": batch(s, "T-B")["id"], "weight_g": 100},
    ], drinkable_note="85℃水，3分钟")
    s2 = s.mix_sample(admin, rid, [
        {"batch_id": batch(s, "T-B")["id"], "weight_g": 200},
    ], drinkable_note="90℃水，4分钟")
    show("盲样 B001（管理员可见来源）", s.sample_detail(
        s._get("samples", s1["id"]), admin))

    line("3. 按比例分装，再把剩余按同一比例回收回原批账")
    s.portion_sample(admin, s1["id"], 1, 2, purpose="评审杯")
    s.recover_sample(admin, s1["id"], 80, note="试后回收")
    show("回收后原批账户", s.list_raw_batches(admin))

    line("4. 建互相独立的评审组，每组一人")
    for i, rv in enumerate(reviewers, start=1):
        g = s.add_group(admin, rid, f"第{i}组")
        s.add_group_member(admin, g["id"], rv["id"])

    line("5. 评审人员封定前的盲评视图（只有盲号与可饮条件）")
    show("rev1 盲评视图", s.blind_view(reviewers[0], rid))

    line("6. 利益关系：rev1 与 T-B 冲突，其评分保留但不用于含 T-B 的样")
    s.declare_conflict(admin, reviewers[0]["id"],
                       batch(s, "T-B")["id"], rid)
    flagged = s.submit_score(reviewers[0], s2["id"], 95)  # 含 T-B
    show("被标记保留的冲突评分", flagged)
    s.submit_score(reviewers[0], s1["id"], 82)             # 不含 T-B
    for i, rv in enumerate(reviewers[1:], start=2):
        s.submit_score(rv, s1["id"], 80 + i)
        s.submit_score(rv, s2["id"], 70 + i)

    line("7. 封定：合格组整数分中位数排序，偶数取平均，同分看盲序")
    s.seal_round(admin, rid)
    show("封定排名（来源仍对评审保密）", s.round_detail(admin, rid)["ranking"])

    line("8. 揭盲：固定排序、来源与可用原料重量")
    s.unblind_round(admin, rid)
    show("揭盲冻结视图", s.round_detail(admin, rid)["ranking"])

    line("9. 生产授权与正式投料")
    s.authorize_round(admin, rid)
    plist = s.production_list(prod)
    auth_id = next(a["authorization_id"] for a in plist
                   if a["status"] == "active")
    pb = s.produce(prod, auth_id, "PB-DEMO-1", 400)
    show("正式生产批（按配方比例投料）", pb)

    line("10. 原料来源纠错：已投料 -> 事实保留，成品进复核，旧排名不变")
    s.correct_source(admin, batch(s, "T-A")["id"], sub_id(s, "S03"),
                     reason="标签溯源纠错")
    show("复核清单", s.recheck_list(admin))
    show("旧排名仍保留旧来源", s.round_detail(admin, rid)["ranking"][0])
    show("补评轮次（占位盲样，按新关系重评）",
         s.list_rounds(admin))

    line("11. 提交者只读自己的过账（重量与实际去向）")
    show("甲山作坊账户过账", s.ledger(user(s, "sub1")))

    conn.close()
    print(f"\n演示数据库: {db_path}")


if __name__ == "__main__":
    main()
