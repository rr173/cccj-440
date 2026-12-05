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
| 提交者（丙山） | `sub3` | `sub123` |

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

## 代销结算（Consignment settlement）

站务替作坊销售正式生产的拼配茶，并在**同一份账**上把货款按实际投料分给原茶作坊，
同时核对待付付款指令与银行实际到账。全部由站务登记业务事实，**不接银行**。
实现位于 `app/settlement.py`（`SettlementService`），写事务统一走 `app/tx.py`
的进程写锁 + `BEGIN IMMEDIATE`，与既有 `correct_source` 共用同一串行化顺序。

### 记账约定

- 重量在 JSON 中以**克**表示（三位小数，精确到毫克），库内整数毫克；
  金额一律 **整数分**（JSON 字段 `*_cents`，必须是正整数，不接受浮点）。
- 销售引用**已存在的正式生产批** `production_batches`；同一成品批可分次销售，
  `SUM(sold_mg) ≤ production_batches.total_mg`，超出整笔 409。
- 退款按**退款单号**登记到同一销售（部分/全额），`SUM(退款) ≤ 实收`；
  **退款不恢复可售重量**，重量上限只看累计售出。
- 分账基数 = 该销售**当前净实收** = 实收 − 累计退款；分账权重是该生产批
  `production_inputs` 的**实际投料重量**（不是销售量比例）。
- 分账算法 `allocate_cents_by_inputs`：各原茶批先向下取整到分，余分按
  `(净分×投料mg) mod 投料合计mg` 的小数余量从大到小 +1，余量相同按
  **批次 ID 小者优先**；各批所得之和严格等于净实收。
- 每一版分账写入 `allocation_runs` + `allocation_lines`（带当时归属
  `payee_submitter_id`），销售表指向 `current_run_id`。销售登记、退款、
  原料来源更正各产生一版；旧版与原投料记录、原银行回单一样按发生事实保留。
- 分账归到原茶批**当前登记的提交者**（`raw_batches.submitter_id`）。
  `correct_source` 在同一事务内调用 `recompute_for_correction`，重算所有
  含该原料批的销售——来源更正后应得款随归属转移，**包括此前已付过款的销售**。

### 作坊账户与付款核对

每个作坊（`submitters`）的对账恒等式：

```
应得 earned             = 当前有效分账版中归属该作坊的分账分之和
已到账 received         = 该作坊作为指令原收款人的全部 bank_receipts 之和
指令未结 open           = Σ 指令行 (amount − canceled − 该行回单之和)
扣减后余额 balance       = earned − received − open
可新增指令上限          = balance（可为负；负余额留在账上抵扣后续收入）
```

- **付款指令** `POST /payment-instructions` 一次含多家作坊，每行正数金额；
  建单时在同一写事务内逐家校验 `amount ≤ balance`，**任何一家不足则整单拒绝**
  （不写入任何指令/行）。同一指令内同一作坊不得重复。
- **银行回单** `POST /bank-receipts` 按指令行登记，可分次；
  单次 `amount ≤ 行未结 = amount − canceled − 已到账`，超出 409；
  回单的 `submitter_id` 始终取指令行的**原收款人快照**，来源更正不改写。
- **撤销余款** `POST /payment-instruction-items/{id}/cancel`：确认余款不会
  再打出时，把该行当前未到账余额整笔记入 `instruction_cancellations` 并累加
  `canceled_cents`；已到账金额不变；无余款可撤时 409。
- 退款/更正发生在指令发出与回单到达之间时，经济归属可能与原指令收款人不同：
  回单仍记原收款人，由此产生的负 `balance`（更正转出应得、旧指令仍挂未结/到账）
  保留在原作坊账上，等待其后续销售收入抵扣；新归属作坊则可按自己的
  `balance` 另行发指令。

### 请求编号幂等与并发

- 所有新写接口接受请求编号：请求体 `request_id` 或请求头
  `Idempotency-Key` / `X-Request-Id`。
- 同一编号 + 相同操作内容（scope + 规范化 JSON 哈希）重放：返回**首次结果**
  （存于 `idempotency_keys.response_json`），不重复入账；同编号不同内容 → 409。
- 并发销售/退款/来源更正/发指令/回单/撤销都在进程写锁内以
  `BEGIN IMMEDIATE` 串行，并在锁内重算所有上限/额度，因此任意交错都等价于
  某个完整先后顺序；全部状态在 SQLite，重启后账目与回单可核对。

### 代销结算 HTTP 接口（前缀 `/api/v1`，写接口均需 `admin`）

```
# 销售与退款
POST /consignment/sales              # {request_id?, sale_no, production_batch_id,
                                     #  sold_weight_g, received_cents, note?}
GET  /consignment/sales              # ?production_batch_id=  （逐笔含当前分账）
GET  /consignment/sales/{id}        # 含 allocation_runs 全部分账版本
POST /consignment/refunds           # {request_id?, refund_no, sale_id, amount_cents, note?}
GET  /consignment/refunds            # ?sale_id=

# 付款指令 / 银行回单 / 撤销
POST /payment-instructions           # {request_id?, instruction_no?, note?,
                                     #  items:[{submitter_id, amount_cents}, ...]}
GET  /payment-instructions          # 指令 + 每行回单/撤销/状态
GET  /payment-instructions/{id}
POST /bank-receipts                  # {request_id?, receipt_no?, item_id,
                                     #  amount_cents, arrived_at?, note?}
GET  /bank-receipts                  # ?item_id= &submitter_id=
POST /payment-instruction-items/{id}/cancel   # {request_id?, reason?}

# 对账与自查
GET  /settlement/workshops           # admin：每家 应得/已到账/指令未结/已撤销/余额
GET  /my/settlement                  # submitter：仅本作坊的分账销售、退款、
                                     #  指令行、回单、撤销与账户余额
```

角色门禁：结算写接口与 `/settlement/workshops` 仅 `admin`；`/my/settlement`
仅 `submitter` 且服务层强制只返回本人作坊；`reviewer` 访问任何结算接口均 403
（`production` 角色亦无结算权限）。

### 调用示例与测试

```bash
# 可运行的端到端 HTTP 业务示例（内存起服务 + 临时库，打印全过程并断言）
python3 -m tea_review.settlement_demo

# curl 版完整调用脚本（先按脚本头部注释启动服务）
bash tea_review/examples/settlement_curl.sh

# 结算测试（服务层 17 个 + 真实 HTTP 4 个，含付款途中更正+部分回单+重启、并发）
python3 -m unittest tea_review.tests.test_settlement tea_review.tests.test_settlement_http -v

# 全部测试（38 个）
python3 -m unittest discover -s tea_review/tests
```

头号业务过程（测试 `HeadlineScenarioTests` 与
`SettlementHttpTests.test_03_...`、示例 `settlement_demo`）：
600g 甲山 RA + 400g 乙山 RB 生产 1000g 拼配批 → 整批销售实收 100 元，
分账 60/40 元 → 向 S01/S02 发 6000/4000 分指令 → **付款途中把 RA 来源更正为
S03**，销售分账第 2 版把 6000 分归属转给丙山 → 之后对原 S01 指令行登记
2000 分部分回单、S02 行全额回单 → 对账：S01 余额 **−6000 分**（应得 0、
已到账 2000、未结 4000，负余额抵扣后续收入），S03 应得 6000，重启后数字不变。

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

# 代销结算（详见下文「代销结算」一节）
POST /consignment/sales   GET /consignment/sales   GET /consignment/sales/{id}
POST /consignment/refunds GET /consignment/refunds
POST /payment-instructions GET /payment-instructions GET /payment-instructions/{id}
POST /bank-receipts       GET /bank-receipts
POST /payment-instruction-items/{id}/cancel
GET  /settlement/workshops               GET /my/settlement
```

## 测试

共 38 个测试：既有 17 个（服务层规则 + 真实 HTTP 端到端含重启），
新增结算专项 21 个（`test_settlement.py` 17 个服务层、
`test_settlement_http.py` 4 个 HTTP）。

```bash
python3 -m unittest discover -s tea_review/tests -v

# 只跑代销结算专项
python3 -m unittest tea_review.tests.test_settlement \
                    tea_review.tests.test_settlement_http -v
```

## 目录

```
tea_review/
├── run.py                     # 入口
├── __main__.py
├── seed_demo.py               # 评审主流程端到端演示（服务层）
├── settlement_demo.py        # 代销结算 HTTP 调用示例（含头号业务过程断言）
├── examples/
│   └── settlement_curl.sh     # 结算接口 curl 调用脚本（可直接运行）
├── app/
│   ├── db.py                  # SQLite schema、迁移、口令哈希（含结算全部表）
│   ├── tx.py                  # 进程写锁 + BEGIN IMMEDIATE 串行事务
│   ├── services.py            # 评审业务规则（事务、过账、排名、冻结、纠错）
│   ├── settlement.py         # 代销结算：分账算法、幂等、指令/回单/撤销、对账
│   └── server.py              # 标准库 HTTP 路由与角色门禁
└── tests/
    ├── helpers.py
    ├── test_services.py          # 14 个既有服务层测试
    ├── test_http.py              # 3 个既有 HTTP 端到端测试（含重启持久化）
    ├── test_settlement.py        # 17 个结算服务层测试（分账/幂等/并发/重启）
    └── test_settlement_http.py   # 4 个结算 HTTP 测试（门禁/幂等/头号场景/并发）
```
