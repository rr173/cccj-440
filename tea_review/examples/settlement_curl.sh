#!/usr/bin/env bash
# =============================================================================
# 茶叶评审站 —— 代销结算 HTTP 调用示例（curl，纯标准工具 + python3 做 JSON 取值）
#
# 先在另一个终端启动服务（建议用临时库，避免与正式数据冲突）：
#
#   cd /workspace
#   rm -f /tmp/tea_curl_demo.db
#   python3 -m tea_review.run --host 127.0.0.1 --port 8080 --db /tmp/tea_curl_demo.db
#
# 然后运行：
#
#   bash tea_review/examples/settlement_curl.sh
#
# 也可指定地址： BASE=http://127.0.0.1:8080/api/v1 bash tea_review/examples/settlement_curl.sh
#
# 覆盖业务过程：登记销售 -> 幂等重放 -> 退款重算 -> 多作坊付款指令 ->
# 付款途中来源更正 -> 部分银行回单 -> 作坊对账 -> 提交者自查 -> 撤销余款。
# 所有写请求都带 request_id（请求编号）；同号同内容返回原结果，同号改内容 409。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080/api/v1}"
TAG="$(date +%s)"

# --- 极简 JSON 取值：  echo "$json" | jp 'data.id' / jp 'data[0].code' -------
jp() {
  python3 -c '
import sys, json
d = json.load(sys.stdin)
for part in sys.argv[1].replace("[", ".[", 100).split("."):
    if part.startswith("["):
        d = d[int(part[1:-1])]
    elif part:
        d = d[part]
print(d)
' "$1"
}

# api METHOD PATH [JSON_BODY] [TOKEN]
api() {
  local method="$1" path="$2" body="${3:-}" token="${4:-$ADMIN_TOKEN}"
  if [[ -n "$body" ]]; then
    curl -sS -X "$method" "$BASE$path" \
      -H "Content-Type: application/json" \
      ${token:+-H "Authorization: Bearer $token"} \
      --data "$body"
  else
    curl -sS -X "$method" "$BASE$path" \
      ${token:+-H "Authorization: Bearer $token"}
  fi
}

login() {  # username password -> token
  curl -sS -X POST "$BASE/auth/login" -H "Content-Type: application/json" \
    --data "{\"username\":\"$1\",\"password\":\"$2\"}" | jp 'data.token'
}

echo "== 登录 =="
ADMIN_TOKEN="$(login admin admin123)"
PROD_TOKEN="$(login prod1 prod123)"
REV1_TOKEN="$(login rev1 review123)"
SUB1_TOKEN="$(login sub1 sub123)"
SUB3_TOKEN="$(login sub3 sub123)"
echo "admin token: ${ADMIN_TOKEN:0:12}…"

echo; echo "== 0. 前置：走既有评审/授权/投料流程，造出一个正式生产批 PB-CURL-$TAG =="
# 原茶：RA 属 S01(甲山, id=1)，配方 600g；RB 属 S02(乙山, id=2)，配方 400g。
# 入库量加倍，使评审领用后仍够正式生产按配方再投 1000g。
RA_ID="$(api POST /raw-batches \
  "{\"code\":\"RA-CURL-$TAG\",\"submitter_id\":1,\"initial_weight_g\":1200}" \
  | jp 'data.id')"
RB_ID="$(api POST /raw-batches \
  "{\"code\":\"RB-CURL-$TAG\",\"submitter_id\":2,\"initial_weight_g\":800}" \
  | jp 'data.id')"
RID="$(api POST /rounds "{\"code\":\"R-CURL-$TAG\"}" | jp 'data.id')"
SAMPLE_ID="$(api POST "/rounds/$RID/samples/mix" "{
  \"recipe\":[
    {\"batch_id\":$RA_ID,\"weight_g\":600},
    {\"batch_id\":$RB_ID,\"weight_g\":400}],
  \"drinkable_note\":\"85℃\"}" | jp 'data.id')"
for i in 1 2 3 4; do
  GID="$(api POST "/rounds/$RID/groups" "{\"name\":\"G-$i\"}" | jp 'data.id')"
  # 种子账号 rev1..rev4 的 user id 为 2..5
  api POST "/groups/$GID/members" "{\"user_id\":$((i+1))}" >/dev/null
  api POST "/samples/$SAMPLE_ID/scores" "{\"score\":$((80+i))}" \
    "$(login "rev$i" review123)" >/dev/null
done
api POST "/rounds/$RID/seal" >/dev/null
api POST "/rounds/$RID/unblind" >/dev/null
api POST "/rounds/$RID/authorize" >/dev/null
AUTH_ID="$(api GET /production/list "" "$PROD_TOKEN" | python3 -c '
import sys, json
rid = int(sys.argv[1])
for a in json.load(sys.stdin)["data"]:
    if a["round_id"] == rid and a["status"] == "active":
        print(a["authorization_id"]); break
' "$RID")"
PB_ID="$(api POST "/authorizations/$AUTH_ID/produce" \
  "{\"code\":\"PB-CURL-$TAG\",\"total_weight_g\":1000}" "$PROD_TOKEN" \
  | jp 'data.id')"
echo "正式生产批 id=$PB_ID（RA=$RA_ID 60% / RB=$RB_ID 40%）"

echo; echo "== 1. 登记代销销售 SL-CURL-$TAG：售出 1000g，实收 10000 分（100.00 元） =="
SALE_RESP="$(api POST /consignment/sales "{
  \"request_id\":\"curl-sale-$TAG\",
  \"sale_no\":\"SL-CURL-$TAG\",
  \"production_batch_id\":$PB_ID,
  \"sold_weight_g\":1000,
  \"received_cents\":10000,
  \"note\":\"curl 示例销售\"}")"
echo "$SALE_RESP" | python3 -m json.tool
SALE_ID="$(echo "$SALE_RESP" | jp 'data.id')"

echo; echo "== 2. 同请求编号重放相同内容：返回同一销售，不重复入账 =="
api POST /consignment/sales "{
  \"request_id\":\"curl-sale-$TAG\",
  \"sale_no\":\"SL-CURL-$TAG\",
  \"production_batch_id\":$PB_ID,
  \"sold_weight_g\":1000,
  \"received_cents\":10000,
  \"note\":\"curl 示例销售\"}" | jp 'data.id'
echo "（应等于 $SALE_ID）"

echo; echo "== 3. 同请求编号改金额重送：整单拒绝 409 =="
curl -sS -X POST "$BASE/consignment/sales" \
  -H "Content-Type: application/json" -H "Authorization: Bearer $ADMIN_TOKEN" \
  --data "{\"request_id\":\"curl-sale-$TAG\",\"sale_no\":\"SL-CURL-X\",
    \"production_batch_id\":$PB_ID,\"sold_weight_g\":1000,
    \"received_cents\":9999}" | python3 -m json.tool || true

echo; echo "== 4. 登记部分退款 2000 分：净实收 8000，分账重算为 4800/3200 =="
api POST /consignment/refunds "{
  \"request_id\":\"curl-rf-$TAG\",
  \"refund_no\":\"RF-CURL-$TAG\",
  \"sale_id\":$SALE_ID,
  \"amount_cents\":2000,
  \"note\":\"售后部分退款\"}" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]["sale"]
print("net_cents =", d["net_cents"],
      "allocation =", [(l["batch_code"], l["amount_cents"], l["submitter_code"])
                       for l in d["allocation"]])'

echo; echo "== 5. 发付款指令 PI-CURL-$TAG：S01 3000 分、S02 3200 分（均在额度内） =="
PI_RESP="$(api POST /payment-instructions "{
  \"request_id\":\"curl-pi-$TAG\",
  \"instruction_no\":\"PI-CURL-$TAG\",
  \"note\":\"curl 示例指令\",
  \"items\":[
    {\"submitter_id\":1,\"amount_cents\":3000},
    {\"submitter_id\":2,\"amount_cents\":3200}]}")"
echo "$PI_RESP" | python3 -m json.tool
ITEM_S01="$(echo "$PI_RESP" | python3 -c '
import sys, json
for i in json.load(sys.stdin)["data"]["items"]:
    if i["submitter_id"] == 1: print(i["item_id"])')"
ITEM_S02="$(echo "$PI_RESP" | python3 -c '
import sys, json
for i in json.load(sys.stdin)["data"]["items"]:
    if i["submitter_id"] == 2: print(i["item_id"])')"

echo; echo "== 6. 付款途中更正 RA 来源：S01 甲山 -> S03 丙山（相关销售应得随归属转移） =="
api POST "/raw-batches/$RA_ID/correct-source" \
  "{\"new_submitter_id\":3,\"reason\":\"curl 示例：标签溯源纠错\"}" \
  | python3 -m json.tool

echo; echo "== 7. 事后登记部分银行回单：S01 原指令行到账 1000 分（仍记原收款人 S01） =="
api POST /bank-receipts "{
  \"request_id\":\"curl-br-$TAG\",
  \"receipt_no\":\"BR-CURL-S01-$TAG\",
  \"item_id\":$ITEM_S01,
  \"amount_cents\":1000,
  \"note\":\"部分到账\"}" | python3 -m json.tool
api POST /bank-receipts "{
  \"request_id\":\"curl-br2-$TAG\",
  \"receipt_no\":\"BR-CURL-S02-$TAG\",
  \"item_id\":$ITEM_S02,
  \"amount_cents\":3200}" >/dev/null
echo "S02 行 3200 分已全额回单"

echo; echo "== 8. 撤销 S01 指令项尚未到账的余款 2000 分（已到账 1000 不变） =="
api POST "/payment-instruction-items/$ITEM_S01/cancel" "{
  \"request_id\":\"curl-cx-$TAG\",
  \"reason\":\"确认余款不再打出\"}" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
print("canceled:", d["cancellation"]["amount_cents"],
      "item state:", d["item"]["state"],
      "received:", d["item"]["received_cents"],
      "remaining:", d["item"]["remaining_cents"])'

echo; echo "== 9. 站务按作坊核对账目 =="
api GET /settlement/workshops | python3 -c '
import sys, json
for w in json.load(sys.stdin)["data"]:
    print(w["code"], w["name"],
          "| 应得", w["earned_cents"], "分",
          "| 已到账", w["received_cents"],
          "| 指令未结", w["instruction_open_cents"],
          "| 已撤销", w["canceled_cents"],
          "| 扣减后余额", w["balance_cents"], "分")'

echo; echo "== 10. 提交者查自己的结算（sub1=甲山；评审 token 无权访问，下面应 403） =="
api GET /my/settlement "" "$SUB1_TOKEN" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
print("sub1 account:", d["account"])'
echo "-- reviewer 访问 /my/settlement（期望 403）--"
curl -sS -o /tmp/tea_rev_settle.json -w "HTTP %{http_code}\n" \
  "$BASE/my/settlement" -H "Authorization: Bearer $REV1_TOKEN"
cat /tmp/tea_rev_settle.json; echo

echo; echo "== 11. 逐笔分账历史与指令/回单/撤销记录 =="
api GET "/consignment/sales/$SALE_ID" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
print("sale", d["sale_no"], "version", d["allocation_version"],
      "net", d["net_cents"])
for r in d["allocation_runs"]:
    print("  run", r["version"], r["reason"], r["net_cents"],
          [(l["batch_code"], l["amount_cents"], l["payee_code"]) for l in r["lines"]])'
api GET /payment-instructions | python3 -c '
import sys, json
for pi in json.load(sys.stdin)["data"]:
    print("instruction", pi["instruction_no"],
          [(i["submitter_code"], i["amount_cents"], i["state"],
            i["received_cents"], i["canceled_cents"]) for i in pi["items"]])'
api GET /bank-receipts | python3 -c '
import sys, json
for r in json.load(sys.stdin)["data"]:
    print("receipt", r["receipt_no"], "-> item", r["item_id"],
          "payee", r["submitter_id"], r["amount_cents"])'

echo; echo "全部 curl 示例调用完成。"
