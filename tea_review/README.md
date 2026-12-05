# 茶叶评审站盲评后端（Tea Review Station）

从不同作坊提交的原茶批制备盲样、盲序评分、封定排名、揭盲授权，到正式生产投料与
来源纠错复核的完整 HTTP 后端。**仅依赖 Python 3.11 标准库**（`http.server` +
`sqlite3`），无需安装任何第三方包。

## 运行

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080，SQLite 文件 tea_review.db）
python -m tea_review.run --host 0.0.0.0 --port 8080 --db tea_review.db

# 端到端演示（使用临时库，打印每个角色的视图，不污染正式库）
python -m tea_review.seed_demo

# 测试
python -m unittest discover -s tea_review/tests
```

首次启动会自动建表并写入种子账号与三个作坊（S01 甲山 / S02 乙山 / S03 丙山）。

| 角色 | 账号 | 密码 |
| --- | --- | --- |
| 站务管理员 | `admin` | `admin123` |
| 评审员 | `rev1`…`rev5` | `review123` |
| 生产方 | `prod1` | `prod123` |
| 提交者（甲山） | `sub1` | `sub123` |
| 提交者（乙山） | `sub2` | `sub123` |

## 认证

```bash
curl -X POST http://127.0.0.1:8080/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"admin123"}'
# 之后带： Authorization: Bearer <token>   或   X-Auth-Token: <token>
```

所有重量在 JSON 中以**克**表示（内部以整数毫克记账，杜绝浮点误差），
金额/重量按比例拆分采用最大余数法，各分量之和与总量严格相等。

## 领域规则与实现位置

| 规格要求 | 实现 |
| --- | --- |
| 从原茶批称量、按配方混成试样 | `Service.mix_sample`（逐批过账 `mix_out`，校验可用余额） |
| 混合后按比例再分装 | `Service.portion_sample` + `allocate_by_ratio`（各组分同一比例，不动原批账，只留 `portion_ref` 审计行） |
| 回收剩余按同一比例回原批账 | `Service.recover_sample`（`recover` 过账，余额回补） |
| 每个提交者重量与实际去向可过账 | `ledger_entries`：每笔带提交者快照、批次、试样/分装/生产批、变动量、变动后余额、去向 |
| 封定前评审只能读盲号与可饮条件 | `Service.blind_view`（不含任何来源/批次字段），路由层角色门禁 |
| 互相独立的组，同一人最多一组 | `add_group_member` 校验一轮次内唯一 |
| 同一人对一试样最多一份计分 | `scores` 表 `UNIQUE(sample_id, user_id)` |
| 利益关系：评分整体保留但不用于含该原茶的试样 | 评分照存并打 `conflicted` 标记；`seal_round` 排除冲突分，原始 `scores` 行不删 |
| 合格组整数分中位数，偶数取两中值平均 | `median_int` |
| 同分用盲序 | 封定时 `(-median, blind_order)` 排序 |
| 至少三个不同合格组才有结果 | `qualified = group_count >= 3`，不足者 `rank_position = NULL` |
| 同组多人取提交时间最早的合法分 | 封定时按 `created_at` 升序，每组取第一条合法分 |
| 中途退评可补位 | `withdraw_member` + `add_group_member(backfill=True)`；退评者旧分不删但不计入 |
| 揭盲/授权固定有效排序、来源、当前可用重量 | `unblind_round` 写 `unblind_freeze_json`；`authorize_round` 为每个合格试样写不可变 `freeze_json` |
| 来源纠错、未投料可撤回授权并要求补评 | `correct_source`：未投料授权置 `withdrawn`，自动建 `supplementary` 补评轮次（占位盲样，新盲序） |
| 已投料事实保留、成品进复核 | 已投料则授权保持 `active`，生产批置 `in_recheck` 并建 `recheck_items`；历史过账提交者快照不回写 |
| 旧评分不能偷偷换成新排名 | 排名快照 `rank_snapshots` 一次写入；揭盲后视图只读冻结 JSON，纠错不触旧轮次 |
| 重启后按角色读盲评视图/生产名单/复核影响 | 全部状态在 SQLite；测试 `test_03_restart_preserves_role_views` 用新进程同库验证 |

## 轮次生命周期

```
open ──seal──▶ sealed ──unblind──▶ unblinded ──authorize──▶ authorized
 混样/分装/回收      排名快照固定      揭盲冻结            生产名单冻结
 分组/评分           评分关闭          来源可见            可正式投料
```

## 主要 HTTP 接口（前缀 `/api/v1`）

```
POST /auth/login
GET  /me    GET /health

POST /submitters            GET  /submitters
POST /raw-batches           GET  /raw-batches
POST /raw-batches/{id}/correct-source
GET  /ledger?submitter_id=&batch_id=

POST /rounds                GET  /rounds     GET /rounds/{id}
POST /rounds/{id}/seal | /unblind | /authorize
POST /rounds/{id}/samples/mix           GET /rounds/{id}/samples
GET  /samples/{id}
POST /samples/{id}/portions             POST /samples/{id}/recover

POST /rounds/{id}/groups                GET  /rounds/{id}/groups
POST /groups/{id}/members               POST /members/{id}/withdraw
POST /rounds/{id}/conflicts             GET  /my/conflicts

GET  /rounds/{id}/blind-view            POST /samples/{id}/scores

GET  /production/list                   POST /authorizations/{id}/produce
GET  /corrections       GET /rechecks   POST /rechecks/{id}/resolve
```

## 测试

17 个测试，含服务层规则单测与真实 HTTP 端到端（含进程重启）：

```
python -m unittest discover -s tea_review/tests -v
```

## 目录

```
tea_review/
├── run.py                # 入口
├── __main__.py
├── seed_demo.py          # 端到端演示
├── app/
│   ├── db.py             # SQLite schema、迁移、口令哈希
│   ├── services.py       # 全部业务规则（事务、过账、排名、冻结、纠错）
│   └── server.py         # 标准库 HTTP 路由与角色门禁
└── tests/
    ├── helpers.py
    ├── test_services.py  # 14 个服务层测试
    └── test_http.py      # 3 个 HTTP 端到端测试（含重启持久化）
```
