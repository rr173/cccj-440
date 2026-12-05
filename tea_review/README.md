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

## 门店试饮领用（Tea requisition）

站务按申请号为合作门店的试饮活动配正式生产批的茶。实现位于
`app/requisition.py`（`RequisitionService`），写事务同样走
`app/tx.py` 的进程写锁 + `BEGIN IMMEDIATE`，与代销、复核共用一个串行化顺序。

### 配货规则

- 站务登记申请号、门店、所需重量（毫克精度）和该门店**接受的正式生产批**
  （可多个，可跨批凑足一单）。待拣申请按**登记先后**（id 顺序）优先保障。
- 一单能配齐的判据是：在能**同时足额满足此前已选申请**的前提下，本单也能
  满足；否则列为缺货等待，继续判断后面的申请。可以改配仍待拣的申请来腾出
  指定批次（早单换批保后单）。可行性是「申请—批次」二分图的**最大流**问题，
  由确定性 Edmonds-Karp（`max_flow_suggestion`）判定并给出一份让所有当前
  可配单**同时配齐**的批次重量建议。
- 拣货、退回、交运、复核打开/结束、代销登记、取消后，都会按当前库存重新
  判断全部待拣单（`refresh_open_requests`）。

### 拣货 / 退回 / 交运

- 库房对一张**可配单**报拣货号和实际拣出的批次重量。拣货必须足额
  （合计 = 申请重量）、只用该单接受的批次，且拣完后**其余原本可配的申请
  仍能同时配齐**；配法可以不同于建议。拣好的茶立即离开散货，不能再充作
  别单的货，实际拣货明细永久保留（`pick_package_lines`）。
- 库房可按拣货单**整包退回散货**，申请按**原登记顺序**重新等候；也可
  **确认交运**，一单只交运一次。交运后保留门店、拣货号和实际批次重量
  （`ship_records` + 明细）。历史拣货包、退回记录、交运记录均可查。

### 成品复核联动（复用既有复核流程）

- 成品批进入复核（`correct_source` 使已投料批 `in_recheck`）后，其**散货
  立即退出领用配货范围**；含该批的已拣包**整包暂扣**，直到包内涉及的
  **所有**批次都结束复核才恢复。
- 暂扣期间仍可整包退回；包内各批退回散货后，仍按**各自的复核状态**决定
  能否重新参与配货（复核中的批次对领用仍不可用）。复核开始、结束以及
  退回后都按当前库存重判待拣单；已交运的单照原样保留。

### 与代销共用同一份成品重量

- 一个成品批对领用的散货可用量 =
  `批重 − 代销累计实销 − 在包(待交运/暂扣)重量 − 已交运重量`；
  同一份茶从拣好到交运只扣一次（退回后重新成为散货）。
- 代销登记额外校验：**不得挪用已拣茶**（不能超过散货余量），也**不得使
  任何当前可配领用单变为缺货**；允许先改配待拣申请腾出余量，再登记代销。
  原代销分账、退款规则不变，领用不记货款。

### 门禁、幂等与持久化

- 领用全部入口（含读接口）仅 `admin`；其他角色 403。新增写请求均接受
  请求编号（body `request_id` 或 `Idempotency-Key`/`X-Request-Id` 头）：
  同号同内容重放返回首次结果，同号改内容 409。全部状态在 SQLite，
  重启后可继续办理与核对；并发的拣货/退回/交运/复核/代销等价于某个
  完整先后顺序。

### 领用 HTTP 接口（前缀 `/api/v1`，全部需 `admin`）

```
# 申请与配货
POST /requisitions                 # {request_id?, request_no, shop_name,
                                   #  required_weight_g, accepted_batch_ids:[id], note?}
GET  /requisitions                 # ?status=waiting|allocatable|picked|held|shipped|canceled
GET  /requisitions/{id}            # 含接受批次、在途包、交运信息
GET  /requisitions/suggestions     # 所有当前可配单同时配齐的批次重量建议 + 散货余量
POST /requisitions/{id}/cancel     # {request_id?, reason?} 仅待拣(可配/缺货)可取消

# 拣货 / 退回 / 交运
POST /requisitions/{id}/picks      # {request_id?, pick_no?, lines:[{production_batch_id, weight_g}]}
POST /pick-packages/{id}/return    # {request_id?, reason?}
POST /pick-packages/{id}/ship      # {request_id?, note?}
GET  /pick-packages                # ?request_id= &status=picked|held|returned|shipped
GET  /pick-returns                 # ?package_id=
GET  /shipments                    # 全部交运记录（门店、拣货号、实际批次重量）
```

### 调用示例与测试

```bash
# 可运行的端到端 HTTP 业务示例（内存起服务 + 临时库，打印全过程并断言）
python3 -m tea_review.requisition_demo

# curl 版完整调用脚本（先按脚本头部注释启动服务）
bash tea_review/examples/requisition_curl.sh

# 领用专项测试（服务层 24 个 + 真实 HTTP 4 个，含早单换批保后单、
# 复核打开暂扣、多批全部结束才恢复、复核-代销联动、并发与重启）
python3 -m unittest tea_review.tests.test_requisition \
                    tea_review.tests.test_requisition_http -v
```

两个头号业务过程（测试 `AllocationTests.test_01_*`、
`RecheckTests.test_01_*` 与 HTTP `RequisitionHttpTests.test_02/test_03`）：

1. **早单换批保住后单**：R1 接受 P1/P2、R2 只接受 P1，各需 800g。建议把
   P1 的 800g 全留给 R2，R1 改由 P2（为主）配齐；想把 R1 全从 P1 拣会
   409。R3 只接受 P2 时库存不足，列为缺货等待。
2. **复核打开时已拣包处理**：拣好含 P1 的包后对 P1 开复核 → 该批散货退出
   配货、拣货包与申请整包 `held`、不能交运；暂扣期可整包退回（申请重新
   等候），复核结束后包恢复/退回的散货重新可配。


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

# 门店试饮领用（详见下文「门店试饮领用」一节，全部仅 admin）
POST /requisitions            GET /requisitions
GET  /requisitions/suggestions  GET /requisitions/{id}
POST /requisitions/{id}/cancel  POST /requisitions/{id}/picks
GET  /pick-packages  GET /pick-returns  GET /shipments
POST /pick-packages/{id}/return  POST /pick-packages/{id}/ship
```

## 测试

共 66 个测试：既有评审 17 个、代销结算 21 个（`test_settlement.py` 17 个
服务层、`test_settlement_http.py` 4 个 HTTP），新增门店试饮领用 28 个
（`test_requisition.py` 24 个服务层、`test_requisition_http.py` 4 个 HTTP）。

```bash
python3 -m unittest discover -s tea_review/tests -v

# 只跑代销结算专项
python3 -m unittest tea_review.tests.test_settlement \
                    tea_review.tests.test_settlement_http -v

# 只跑门店试饮领用专项
python3 -m unittest tea_review.tests.test_requisition \
                    tea_review.tests.test_requisition_http -v
```

## 目录

```
tea_review/
├── run.py                     # 入口
├── __main__.py
├── seed_demo.py               # 评审主流程端到端演示（服务层）
├── settlement_demo.py         # 代销结算 HTTP 调用示例（含头号业务过程断言）
├── requisition_demo.py        # 门店试饮领用 HTTP 调用示例（早单换批/复核暂扣）
├── examples/
│   ├── settlement_curl.sh     # 结算接口 curl 调用脚本（可直接运行）
│   └── requisition_curl.sh    # 领用接口 curl 调用脚本（可直接运行）
├── app/
│   ├── db.py                  # SQLite schema、迁移、口令哈希（含结算/领用全部表）
│   ├── tx.py                  # 进程写锁 + BEGIN IMMEDIATE 串行事务
│   ├── services.py            # 评审业务规则（事务、过账、排名、冻结、纠错/复核）
│   ├── settlement.py          # 代销结算：分账算法、幂等、指令/回单/撤销、对账
│   ├── requisition.py         # 门店领用：最大流配货、拣货/退回/交运、复核暂扣、共用重量
│   └── server.py              # 标准库 HTTP 路由与角色门禁
└── tests/
    ├── helpers.py
    ├── test_services.py          # 14 个既有服务层测试
    ├── test_http.py              # 3 个既有 HTTP 端到端测试（含重启持久化）
    ├── test_settlement.py        # 17 个结算服务层测试（分账/幂等/并发/重启）
    ├── test_settlement_http.py   # 4 个结算 HTTP 测试（门禁/幂等/头号场景/并发）
    ├── test_requisition.py       # 24 个领用服务层测试（最大流/拣货/退回/复核/共用重量/并发/重启）
    └── test_requisition_http.py  # 4 个领用 HTTP 测试（门禁/幂等/早单换批/复核暂扣含重启）
```
