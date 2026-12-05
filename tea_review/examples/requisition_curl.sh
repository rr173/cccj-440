#!/usr/bin/env bash
# =============================================================================
# 茶叶评审站 —— 门店试饮领用 HTTP 调用示例（curl，纯标准工具 + python3 做取值）
#
# 先在另一个终端启动服务（建议用临时库，避免与正式数据冲突）：
#
#   cd /workspace
#   rm -f /tmp/tea_req_demo.db
#   python3 -m tea_review.run --host 127.0.0.1 --port 8080 --db /tmp/tea_req_demo.db
#
# 然后运行（脚本会先走一遍 评审->生产 流程造两个 1000g 正式生产批）：
#
#   bash tea_review/examples/requisition_curl.sh
#
# 也可指定地址： BASE=http://127.0.0.1:8080/api/v1 bash tea_review/examples/requisition_curl.sh
#
# 覆盖业务过程：
#   登记申请（按登记先后） -> 同时配齐建议（早单换批保住后单）
#   -> 错误配法 409 -> 足额拣货（异于建议的配法） -> 整包退回 -> 再拣 -> 交运（仅一次）
#   -> 成品复核打开：已拣包整包暂扣、暂扣期可退 -> 复核结束恢复
#   -> 代销共用重量：会挤掉可配单的销售被 409
# 所有写请求都带 request_id；同号同内容返回首次结果，同号改内容 409。
# 全部新接口仅 admin 可调用。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080/api/v1}"
TAG="REQ$(date +%s)"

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
# Verbose transcript goes to stderr; stdout carries the raw response body so
# callers can pipe it straight into jp.
api() {
  local method="$1" path="$2" body="${3:-}" token="${4:-}"
  local args=(-sS -X "$method" -H 'Content-Type: application/json'
      -w '\nHTTP_STATUS:%{http_code}')
  [ -n "$token" ] && args+=(-H "Authorization: Bearer $token")
  [ -n "$body" ] && args+=(-d "$body")
  echo ">>> $method $path ${body:+$body}" >&2
  local out ok=0
  out="$(curl "${args[@]}" "$BASE$path")"
  echo "$out" | sed 's/^/    /' >&2
  echo "$out" | grep -q 'HTTP_STATUS:200' || ok=1
  echo "$out" | sed 's/HTTP_STATUS:[0-9]*$//'
  return "$ok"
}

# ---------------------------------------------------------------------------
# 1. 登录 + 造两个正式生产批（复用既有 评审->生产 流程）
# ---------------------------------------------------------------------------
ADMIN="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"admin123"}' | jp 'data.token')"
PROD="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"prod1","password":"prod123"}' | jp 'data.token')"

make_batch() {  # $1 = tag
  local t="$1"
  api POST /raw-batches "{\"code\":\"RA-$t\",\"submitter_id\":1,\"initial_weight_g\":1200}" "$ADMIN" >/dev/null
  api POST /raw-batches "{\"code\":\"RB-$t\",\"submitter_id\":2,\"initial_weight_g\":800}" "$ADMIN" >/dev/null
  local ra rb
  ra="$(curl -sS "$BASE/raw-batches" -H "Authorization: Bearer $ADMIN" \
      | python3 -c 'import sys,json;t=sys.argv[1];print(next(x["id"] for x in json.load(sys.stdin)["data"] if x["code"]==f"RA-{t}"))' "$t")"
  rb="$(curl -sS "$BASE/raw-batches" -H "Authorization: Bearer $ADMIN" \
      | python3 -c 'import sys,json;t=sys.argv[1];print(next(x["id"] for x in json.load(sys.stdin)["data"] if x["code"]==f"RB-{t}"))' "$t")"
  local rid sid
  rid="$(api POST /rounds "{\"code\":\"R-$t\"}" "$ADMIN" | jp 'data.id')"
  sid="$(api POST "/rounds/$rid/samples/mix" \
      "{\"recipe\":[{\"batch_id\":$ra,\"weight_g\":600},{\"batch_id\":$rb,\"weight_g\":400}]}" \
      "$ADMIN" | jp 'data.id')"
  for i in 1 2 3 4; do
    local gid
    gid="$(api POST "/rounds/$rid/groups" "{\"name\":\"G-$t-$i\"}" "$ADMIN" | jp 'data.id')"
    api POST "/groups/$gid/members" "{\"user_id\":$((i+1))}" "$ADMIN" >/dev/null
  done
  local scores=(80 82 85 90)
  for i in 0 1 2 3; do
    api POST "/samples/$sid/scores" "{\"score\":${scores[$i]}}" \
      "$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
        -d "{\"username\":\"rev$((i+1))\",\"password\":\"review123\"}" | jp 'data.token')" >/dev/null
  done
  for a in seal unblind authorize; do api POST "/rounds/$rid/$a" '' "$ADMIN" >/dev/null; done
  local auth
  auth="$(curl -sS "$BASE/production/list" -H "Authorization: Bearer $PROD" \
    | python3 -c 'import sys,json;print(next(x["authorization_id"] for x in json.load(sys.stdin)["data"] if x["round_id"]==int(sys.argv[1]) and x["status"]=="active"))' "$rid")"
  api POST "/authorizations/$auth/produce" \
    "{\"code\":\"PB-$t\",\"total_weight_g\":1000}" "$PROD" | jp 'data.id'
}

P1="$(make_batch "${TAG}A")"
P2="$(make_batch "${TAG}B")"
echo "正式生产批 P1=$P1 P2=$P2（各 1000g）"

# ---------------------------------------------------------------------------
# 2. 登记两张申请：R1 接受两批，R2 只接受 P1；各需 800g
# ---------------------------------------------------------------------------
R1="$(api POST /requisitions "{\"request_id\":\"$TAG-r1\",\"request_no\":\"$TAG-R1\",\"shop_name\":\"门店甲\",\"required_weight_g\":800,\"accepted_batch_ids\":[$P1,$P2]}" "$ADMIN" | jp 'data.id')"
R2="$(api POST /requisitions "{\"request_id\":\"$TAG-r2\",\"request_no\":\"$TAG-R2\",\"shop_name\":\"门店乙\",\"required_weight_g\":800,\"accepted_batch_ids\":[$P1]}" "$ADMIN" | jp 'data.id')"
echo "申请 id R1=$R1 R2=$R2（均应为 allocatable）"
api GET /requisitions/suggestions '' "$ADMIN"

# ---------------------------------------------------------------------------
# 3. 想把 R1 全从 P1 拣 -> 会让只接受 P1 的 R2 缺货，409
# ---------------------------------------------------------------------------
if api POST "/requisitions/$R1/picks" \
    "{\"request_id\":\"$TAG-bad\",\"pick_no\":\"$TAG-PKBAD\",\"lines\":[{\"production_batch_id\":$P1,\"weight_g\":800}]}" \
    "$ADMIN" >/tmp/req_bad.out 2>/dev/null; then
  echo "预期的 409 没有发生，检查逻辑"; exit 1
fi
grep -q '"code": "conflict"' /tmp/req_bad.out && echo "✔ 错误配法被 409 拒绝"

# ---------------------------------------------------------------------------
# 4. 改用 200g P1 + 600g P2 足额拣 R1（不同于建议但仍可行）
# ---------------------------------------------------------------------------
PK1="$(api POST "/requisitions/$R1/picks" \
  "{\"request_id\":\"$TAG-pk1\",\"pick_no\":\"$TAG-PK1\",\"lines\":[{\"production_batch_id\":$P1,\"weight_g\":200},{\"production_batch_id\":$P2,\"weight_g\":600}]}" \
  "$ADMIN" | jp 'data.package_id')"

# 整包退回（申请按原顺序重新等候），再重新拣一次，验证退回历史
api POST "/pick-packages/$PK1/return" "{\"request_id\":\"$TAG-ret1\",\"reason\":\"门店改期\"}" "$ADMIN"
api GET /pick-returns '' "$ADMIN" | head -5
PK1="$(api POST "/requisitions/$R1/picks" \
  "{\"request_id\":\"$TAG-pk1b\",\"pick_no\":\"$TAG-PK1B\",\"lines\":[{\"production_batch_id\":$P1,\"weight_g\":200},{\"production_batch_id\":$P2,\"weight_g\":600}]}" \
  "$ADMIN" | jp 'data.package_id')"

# 拣 R2（P1 800g）并交运；重复交运应 409
PK2="$(api POST "/requisitions/$R2/picks" \
  "{\"request_id\":\"$TAG-pk2\",\"pick_no\":\"$TAG-PK2\",\"lines\":[{\"production_batch_id\":$P1,\"weight_g\":800}]}" \
  "$ADMIN" | jp 'data.package_id')"
api POST "/pick-packages/$PK2/ship" "{\"request_id\":\"$TAG-ship2\",\"note\":\"交运门店乙\"}" "$ADMIN"
if api POST "/pick-packages/$PK2/ship" "{\"request_id\":\"$TAG-ship2x\"}" "$ADMIN" >/tmp/req_ship.out 2>/dev/null; then
  echo "预期的重复交运 409 没有发生"; exit 1
fi
grep -q '"code": "conflict"' /tmp/req_ship.out && echo "✔ 一单只交运一次"
api GET /shipments '' "$ADMIN" | head -5

# ---------------------------------------------------------------------------
# 5. 成品复核：再造一批，拣好后打开复核 -> 已拣包整包暂扣 -> 退回 -> 结束恢复
# ---------------------------------------------------------------------------
P3="$(make_batch "${TAG}C")"
RA3="$(curl -sS "$BASE/raw-batches" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;t=sys.argv[1];print(next(x["id"] for x in json.load(sys.stdin)["data"] if x["code"]==f"RA-{t}"))' "${TAG}C")"
R3="$(api POST /requisitions "{\"request_id\":\"$TAG-r3\",\"request_no\":\"$TAG-R3\",\"shop_name\":\"门店丙\",\"required_weight_g\":500,\"accepted_batch_ids\":[$P3]}" "$ADMIN" | jp 'data.id')"
PK3="$(api POST "/requisitions/$R3/picks" \
  "{\"request_id\":\"$TAG-pk3\",\"pick_no\":\"$TAG-PK3\",\"lines\":[{\"production_batch_id\":$P3,\"weight_g\":500}]}" \
  "$ADMIN" | jp 'data.package_id')"
api POST "/raw-batches/$RA3/correct-source" \
  "{\"new_submitter_id\":3,\"reason\":\"成品复核联调\"}" "$ADMIN" >/dev/null
curl -sS "$BASE/requisitions/$R3" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;d=json.load(sys.stdin)["data"];assert d["status"]=="held" and d["active_package"]["status"]=="held";print("✔ 复核打开，申请与拣货包均为 held")'
# 暂扣期间退回散货
api POST "/pick-packages/$PK3/return" "{\"request_id\":\"$TAG-ret3\",\"reason\":\"暂扣退回\"}" "$ADMIN" >/dev/null
RC="$(curl -sS "$BASE/rechecks" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;print(next(x["id"] for x in json.load(sys.stdin)["data"] if x["production_batch_id"]==int(sys.argv[1]) and x["status"]=="open"))' "$P3")"
api POST "/rechecks/$RC/resolve" "{\"note\":\"复核结束\"}" "$ADMIN" >/dev/null
curl -sS "$BASE/requisitions/$R3" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;assert json.load(sys.stdin)["data"]["status"]=="allocatable";print("✔ 复核结束，退回后的申请重新可配")'

# ---------------------------------------------------------------------------
# 6. 代销共用重量：会挤掉当前可配单的销售必须 409
# ---------------------------------------------------------------------------
if api POST /consignment/sales \
    "{\"request_id\":\"$TAG-sale-bad\",\"sale_no\":\"$TAG-SL-BAD\",\"production_batch_id\":$P3,\"sold_weight_g\":600,\"received_cents\":6000}" \
    "$ADMIN" >/tmp/req_sale.out 2>&1; then
  echo "预期的代销 409 没有发生"; exit 1
fi
grep -q 'HTTP_STATUS:409' /tmp/req_sale.out && echo "✔ 代销不得使当前可配领用单缺货"

echo
echo "全部领用流程调用完成 ✔（申请/拣货/退回/交运/复核/代销联动）"
