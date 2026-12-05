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
| 称量人员（盘点） | `weigh1` / `weigh2` / `weigh3` | `weigh123` |

`weigh1`（称量员·王秤）、`weigh2`（称量员·李秤）、`weigh3`（称量员·赵秤）
为盘点功能种子账号，角色 `weigher`；站务也可用 `POST /weighers` 增开称量账号。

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
| 不停业散茶盘点：两人取号/读数、候选差额交集唯一才整轮过账 | `app/stocktake.py`（`op_journal.seq` 受理顺序、候选交集、原子过账、本人视图与请求编号防冒用）；测试 `test_stocktake*.py` 19 个 |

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

## 散茶盘点（Loose-tea stocktake）

一边继续配货/代销，一边核对已生产批次**仍在散货里的茶**的账实差额。
实现位于 `app/stocktake.py`（`StocktakeService`），所有写事务同样走
`app/tx.py` 的进程写锁 + `BEGIN IMMEDIATE`，与评审/结算/领用共用一个
串行化顺序；取号、出入账、过账的完整先后由全局受理日志 `op_journal.seq`
（`INTEGER PRIMARY KEY AUTOINCREMENT`，在串行事务内赋值）还原。

### 盘点模型与唯一差额判定

- 站务用**盘点号**建轮次：选定若干**已生产批次**（`production_batches`）
  和**恰好两名不同的 `weigher` 用户**；系统为「每批 × 每人」建一条指派
  （`stocktake_assignments`，共 批数×2 条）。
- 同一批可先后参加多轮，但**不能同时属于两个 `open` 轮次**
  （建轮事务内校验，冲突返回 409 并指出未结盘点号）；过账（`posted`）或
  作废（`canceled`）后释放。
- 两名称量人员**本人在线**（Bearer 令牌 + 服务层归属校验）为每个指定批次
  各取一次**开始号** `start` 和一次**结束号** `end`（`stocktake_tickets`，
  `UNIQUE(assignment_id, kind)`，票号 `Q-<全局seq:08d>`）；两次取号必然
  对应同一人、同一轮、同一批（指派即三元组）。
- 随后每人每批**报一次**实际称到的全部散茶重量：`weight_mg` 为非负整数
  毫克、**可以为 0**（也兼容 `weight_g` 克重字段）；报数可晚到、可在重启
  后补报；第二次不同请求编号的报数 409。
- 称量者只能访问自己的指派：`GET /my/stocktake-assignments` 与
  `GET /stocktake-assignments/{id}` 只返回本人的票号/读数/轮次与批次号，
  **不含理论库存、候选差额或对方读数**；访问他人指派返回 404。

**候选差额。** 一次秤的物理时刻落在本人开始/结束取号之间，但具体赶在哪笔
出入账之前不可知。设该批生产批重为 `T`，散茶变动事件流（`op_journal` 中
`delta_mg <> 0` 的拣走/退回/代销实销/盘点调整行，按 `seq` 排序）在开始号
受理点的累计账面量为 `B0`；区间内每个**完整操作**（同一 `op_ref` 的多行
合并，如一张含两个批次明细的拣货单）受理后的累计量依次为 `B1…Bk`。
该次读数 `W` 的候选差额集合为

```
D = { W - B0, W - B1, …, W - Bk }   # 去重整数毫克
```

两名称量员各得 `D_A`、`D_B`，每批共同候选 `C = D_A ∩ D_B`：

| 共同候选 | 判定 | 含义 | 能否过账 |
| --- | --- | --- | --- |
| `C = ∅` | `contradiction` | 两份读数称量矛盾 | 否 |
| `|C| ≥ 2` | `ambiguous` | 多个差额都能解释，无法定量 | 否 |
| `C = {d}` 且 `当前账面散茶 + d ≥ 0` | `unique` | 唯一差额（正盘盈/负盘亏/0 相符） | 是 |
| `C = {d}` 但修正后当前散茶 `< 0` | `negative` | 盘亏超过现存散茶 | 否 |

`当前账面散茶` 与领用/代销同一口径：
`批重 − 代销累计实销 − 在包(拣好/暂扣) − 已交运 + 已过账盘点调整`
（`loose_book_mg` / `RequisitionService.bulk_available`）。

**整轮原子过账。** 只有轮内**每一批**都 `unique` 且修正后非负、且取号读数
齐全，`POST /stocktake-rounds/{id}/post` 才在一个事务内为每批写一条
`stocktake_adjustments`（带符号差额）+ `op_journal` 调整行、冻结每批
`judgment_json` 与轮次 `post_json`（原始读数、两份候选、共同候选、
`common_matches` 对齐到具体候选账面/出入账依据、实际过账差额），把轮次置为
`posted`，并立即 `refresh_open_requests()` 按改后余量重判全部待拣单。
任一批不满足：HTTP **409 `stocktake_not_postable`**，`error.details` 带
每批具体原因（缺取号/缺报数/矛盾/多候选/修正为负），事务回滚，**任何批都
不改账**。站务可 `POST .../cancel` 作废未结轮次后重建重盘。结案后
`GET /stocktake-rounds/{id}` 返回冻结判断与过账回执，可查原始读数、
判断依据、区间出入账依据和实际过账差额。

### 散茶口径（与既有业务的联动）

- **减少散茶**：拣货出库（`pick`，按拣货明细毫克）、代销实销
  （`consignment_sale.sold_mg`）。
- **增加散茶**：拣货包整包退回（`package_return`，按包内明细回补）。
- **不改变散茶实重**：拣好包交运（拣出时已扣，交运只是在途→已交运桶位
  迁移）、代销退款（不恢复可售重量）、成品复核开/关（只改
  `production_batches.status` 与配货范围）。
- **复核中的散茶照常参加称量与盘点**（`loose_book_mg` 不把复核批清零），
  但领用配货视图 `bulk_available(apply_recheck=True)` 仍对复核批报 0，
  不可用于配货。
- 过账差额**只**写 `stocktake_adjustments` 调整该批散茶余量；原生产重量
  `total_mg`、`pick_packages`/`pick_package_lines`/`pick_returns`/
  `ship_records`、`consignment_sales`/退款与分账单据全部照实保留；已拣、
  已交运的包不因盘点改动。盘亏后代销库存校验（`sale_admissibility`）与
  待拣最大流配货自动使用改后余量，盘亏可把原可配待拣单判为缺货；盘盈则
  释放余量。

### 请求编号幂等与并发还原

- 盘点所有新写入口（建轮/增称量员/取号/报数/过账/作废）接受 body
  `request_id` 或 `Idempotency-Key`/`X-Request-Id` 头；幂等记录在共享
  `idempotency_keys` 上并新增 `owner_user_id` 列（旧库 `ALTER` 加法迁移），
  规范化哈希的信封包含 `scope + 办理人 user_id + 内容`：
  - 同编号 + 同一人 + 同内容重放 → 返回**首次回执**（存于
    `response_json`），不重复取号/报数/过账；
  - 同编号改内容 → 409；
  - 同编号被**他人**重送（含照搬他人指派内容）→ 409「冒用他人请求编号」。
- 取号、出入账（拣/退/销在各自写事务内追加 `op_journal`）、盘点过账并发
  时，全部写操作在进程写锁内以 `BEGIN IMMEDIATE` 串行；`op_journal.seq`
  的赋值顺序即完整操作的受理顺序，候选区间按 `start.seq < 事件.seq <
  end.seq` 还原，任意交错等价于某个完整先后顺序。
- 全部状态在 SQLite；新表均为 `CREATE TABLE IF NOT EXISTS` 加法迁移，
  `init_schema` 还会把旧库已有的拣货明细/退回/代销销售回填为
  `legacy_*` 日志行（幂等），并补建 `weigh1..3` 账号；旧库可继续办业务，
  重启后可补报称量、查原盘点（HTTP 测试 `test_03` 用新进程同库验证）。

### 盘点 HTTP 接口（前缀 `/api/v1`）

```
# 站务（admin）
GET  /weighers                       # 称量人员目录（id/username/display_name）
POST /weighers                       # {request_id?, username, display_name?, password?}
POST /stocktake-rounds               # {request_id?, stocktake_no?|round_no?, note?,
                                     #  production_batch_ids:[id...],
                                     #  weigher_ids:[wId,wId] 恰好两名不同}
GET  /stocktake-rounds               # ?status=open|posted|canceled（含 postable/reasons）
GET  /stocktake-rounds/{id}          # 本轮资料：每批两份读数候选、共同候选、
                                     # common_matches 对齐依据、区间出入账证据、
                                     # 过账后返回冻结 judgment/posting
POST /stocktake-rounds/{id}/post     # {request_id?} 整轮过账；不可过账 409 + error.details
POST /stocktake-rounds/{id}/cancel   # {request_id?, reason?} 作废未结轮次

# 称量人员（weigher，仅本人指派）
GET  /my/stocktake-assignments       # 我的全部指派（不含对方读数/理论库存）
GET  /stocktake-assignments/{id}     # 本人单条指派视图
POST /stocktake-assignments/{id}/tickets
                                     # {request_id?, kind:"start"|"end"}
POST /stocktake-assignments/{id}/start-ticket   # 等价快捷路径
POST /stocktake-assignments/{id}/end-ticket
POST /stocktake-assignments/{id}/reading
                                     # {request_id?, weight_mg: 非负整数} 或 {weight_g}
# 轮次+批次嵌套路径（办理令牌本人的指派）
POST /stocktake-rounds/{round_id}/batches/{batch_id}/tickets
                                     # {request_id?, kind}
POST /stocktake-rounds/{round_id}/batches/{batch_id}/reading
                                     # {request_id?, weight_mg|weight_g}
```

同义资源/动作别名（便于不同调用习惯）：`/stocktakes` 等价
`/stocktake-rounds`；`/post` 另有 `/commit`、`/close`、`/complete`；
`/cancel` 另有 `/void`；报数另有 `/readings`、`/report`；取号另有
`/tickets/start`、`/tickets/end`；`GET /my/stocktakes` 等价
`/my/stocktake-assignments`。

角色门禁：轮次管理与 `/weighers` 仅 `admin`（`weigher`/`reviewer`/
`submitter` 访问 403）；取号/报数/本人指派仅 `weigher` 且服务层强制归属，
`admin` 也不代办取号；未登录 401。

### 头号场景：拣走又退回合出唯一 −12 g 并影响后续领用

1000 g 正式批 `PB`（账面 1,000,000 mg，真实盘亏 12 g）。建轮指定
`weigh1`、`weigh2`：

1. 两人先取开始号（`seq=3/4`）；
2. 300 g 领用单拣货 `PK-STOCK`（事件 `pick −300,000`，账面 1,000,000→
   700,000），随后整包退回（`package_return +300,000`，→1,000,000）；
3. 两人取结束号（`seq=7/8`）并报数：**weigh1 报 988,000 mg**（秤在退回后，
   对齐 1000 g 候选量 → 候选差额 `{−12,000, +288,000}`）；
   **weigh2 报 688,000 mg**（秤在拣走后，对齐 700 g 候选量 →
   `{−312,000, −12,000}`）；
4. 共同候选交集 **`{−12,000}`** 唯一 → 过账，该批散茶 1,000,000 →
   **988,000 mg**；
5. 过账前登记的 990 g 领用单当时 `allocatable`，过账触发重判后变为
   **`waiting`（缺货）**；`/requisitions/suggestions` 中该批余量 988 g；
   990 g 代销登记被 409（散货不足），988 g 领用单仍 `allocatable` 并可
   足额拣货；结案后冻结资料可查两份原始读数与 `−12,000` 实际过账差额。

可运行示例与测试：

```bash
# 端到端 HTTP 业务示例（临时库 + 随机端口，打印全过程并断言）
python3 -m tea_review.stocktake_demo

# curl 版完整调用脚本（先按脚本头注释启动 8080 服务）
bash tea_review/examples/stocktake_curl.sh

# 盘点专项测试（服务层 15 个 + 真实 HTTP 4 个，含头号场景、矛盾/歧义/
# 负值整轮拒绝、多批原子性、归属与请求编号安全、重启补报、并发建轮/重放）
python3 -m unittest tea_review.tests.test_stocktake \
                    tea_review.tests.test_stocktake_http -v
```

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

# 散茶盘点（详见下文「散茶盘点」一节）
GET  /weighers  POST /weighers
POST /stocktake-rounds  GET /stocktake-rounds  GET /stocktake-rounds/{id}
POST /stocktake-rounds/{id}/post | /cancel
POST /stocktake-rounds/{id}/batches/{bid}/tickets | /reading
GET  /my/stocktake-assignments  GET /stocktake-assignments/{id}
POST /stocktake-assignments/{id}/tickets | /start-ticket | /end-ticket | /reading
```

## 测试

共 85 个测试：既有评审 17 个、代销结算 21 个（`test_settlement.py` 17 个
服务层、`test_settlement_http.py` 4 个 HTTP）、门店试饮领用 28 个
（`test_requisition.py` 24 个服务层、`test_requisition_http.py` 4 个 HTTP）、
散茶盘点 19 个（`test_stocktake.py` 15 个服务层、`test_stocktake_http.py`
4 个真实 HTTP）。

```bash
python3 -m unittest discover -s tea_review/tests -v

# 只跑代销结算专项
python3 -m unittest tea_review.tests.test_settlement \
                    tea_review.tests.test_settlement_http -v

# 只跑门店试饮领用专项
python3 -m unittest tea_review.tests.test_requisition \
                    tea_review.tests.test_requisition_http -v

# 只跑散茶盘点专项（含拣走又退回唯一差额头号场景、重启补报、并发）
python3 -m unittest tea_review.tests.test_stocktake \
                    tea_review.tests.test_stocktake_http -v
```

## 目录

```
tea_review/
├── run.py                     # 入口
├── __main__.py
├── seed_demo.py               # 评审主流程端到端演示（服务层）
├── settlement_demo.py         # 代销结算 HTTP 调用示例（含头号业务过程断言）
├── requisition_demo.py        # 门店试饮领用 HTTP 调用示例（早单换批/复核暂扣）
├── stocktake_demo.py          # 散茶盘点 HTTP 示例（拣走又退回合出唯一 -12g 并影响领用）
├── examples/
│   ├── settlement_curl.sh     # 结算接口 curl 调用脚本（可直接运行）
│   ├── requisition_curl.sh    # 领用接口 curl 调用脚本（可直接运行）
│   └── stocktake_curl.sh      # 盘点接口 curl 调用脚本（可直接运行）
├── app/
│   ├── db.py                  # SQLite schema、迁移、口令哈希（含结算/领用/盘点全部表、
│   │                          #   op_journal 受理日志与旧库回填、称量员种子）
│   ├── tx.py                  # 进程写锁 + BEGIN IMMEDIATE 串行事务
│   ├── services.py            # 评审业务规则（事务、过账、排名、冻结、纠错/复核）
│   ├── settlement.py          # 代销结算：分账算法、幂等、指令/回单/撤销、对账
│   ├── requisition.py         # 门店领用：最大流配货、拣货/退回/交运、复核暂扣、共用重量
│   ├── stocktake.py           # 散茶盘点：取号/读数、候选差额交集、整轮原子过账、
│   │                          #   op_journal 顺序还原、本人视图、请求编号归属防冒用
│   └── server.py              # 标准库 HTTP 路由与角色门禁
└── tests/
    ├── helpers.py
    ├── test_services.py          # 14 个既有服务层测试
    ├── test_http.py              # 3 个既有 HTTP 端到端测试（含重启持久化）
    ├── test_settlement.py        # 17 个结算服务层测试（分账/幂等/并发/重启）
    ├── test_settlement_http.py   # 4 个结算 HTTP 测试（门禁/幂等/头号场景/并发）
    ├── test_requisition.py       # 24 个领用服务层测试（最大流/拣货/退回/复核/共用重量/并发/重启）
    ├── test_requisition_http.py  # 4 个领用 HTTP 测试（门禁/幂等/早单换批/复核暂扣含重启）
    ├── test_stocktake.py         # 15 个盘点服务层测试（候选交集/矛盾歧义负值/原子性/
    │                             #   归属幂等/复核联动/重启补报/并发建轮/旧库升级）
    └── test_stocktake_http.py    # 4 个盘点 HTTP 测试（门禁/拣退头号场景+下游/
                                  #   重启补报/矛盾歧义作废+并发）
```
