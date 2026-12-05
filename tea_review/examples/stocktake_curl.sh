#!/usr/bin/env bash
# =============================================================================
# 茶叶评审站 —— 散茶盘点（stocktake）HTTP 调用示例（curl + python3 取值）
#
# 先在另一个终端启动服务（建议临时库）：
#
#   cd /workspace
#   rm -f /tmp/tea_stock_demo.db
#   python3 -m tea_review.run --host 127.0.0.1 --port 8080 --db /tmp/tea_stock_demo.db
#
# 然后运行：
#
#   bash tea_review/examples/stocktake_curl.sh
#
# 也可指定地址： BASE=http://127.0.0.1:8080/api/v1 \
#               bash tea_review/examples/stocktake_curl.sh
#
# 覆盖头号过程：盘点号选定 1 个 1000g 已生产批 + 两名不同称量人员
#   两人取开始号 -> 300g 领用拣走又整包退回（区间内一减一加）
#   -> 两人取结束号 -> 各报一次实称 988g / 688g（整数毫克）
#   -> 候选差额交集唯一 = -12000mg（盘亏 12g），证据含拣货/退回依据
#   -> 整轮过账，散茶 1000g -> 988g
#   -> 990g 待拣单变为缺货；988g 单仍可拣；990g 代销被 409
# 角色：admin 管轮次/过账/作废；weigh1/weigh2（密码 weigh123）只能办本人指派。
# 所有写请求带 request_id：同号同内容回放取原回执，同号改内容/冒用他人编号 409。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080/api/v1}"
TAG="STK$(date +%s)"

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

api() {
  local method="$1" path="$2" body="${3:-}" token="${4:-}"
  local args=(-sS -X "$method" -H 'Content-Type: application/json'
      -w '\nHTTP_STATUS:%{http_code}')
  [ -n "$token" ] && args+=(-H "Authorization: Bearer $token")
  [ -n "$body" ] && args+=(-d "$body")
  echo ">>> $method $path ${body:+$body}" >&2
  local out
  out="$(curl "${args[@]}" "$BASE$path")"
  echo "$out" | sed 's/^/    /' >&2
  echo "$out" | sed 's/HTTP_STATUS:[0-9]*$//'
}

# ---------------------------------------------------------------------------
# 1. 登录：站务 + 两名称量员 + 生产方 + 4 名评审员（造正式批用）
# ---------------------------------------------------------------------------
ADMIN="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"admin123"}' | jp 'data.token')"
W1="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"weigh1","password":"weigh123"}' | jp 'data.token')"
W2="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"weigh2","password":"weigh123"}' | jp 'data.token')"
PROD="$(curl -sS -X POST "$BASE/auth/login" -H 'Content-Type: application/json' \
  -d '{"username":"prod1","password":"prod123"}' | jp 'data.token')"
REV_TOKENS=()
for i in 1 2 3 4; do
  REV_TOKENS+=("$(curl -sS -X POST "$BASE/auth/login" \
    -H 'Content-Type: application/json' \
    -d "{\"username\":\"rev$i\",\"password\":\"review123\"}" | jp 'data.token')")
done

W1_ID="$(curl -sS "$BASE/weighers" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;print(next(w["id"] for w in json.load(sys.stdin)["data"] if w["username"]=="weigh1"))')"
W2_ID="$(curl -sS "$BASE/weighers" -H "Authorization: Bearer $ADMIN" \
  | python3 -c 'import sys,json;print(next(w["id"] for w in json.load(sys.stdin)["data"] if w["username"]=="weigh2"))')"
echo "weighers: weigh1=$W1_ID weigh2=$W2_ID" >&2

# ---------------------------------------------------------------------------
# 2. 评审 -> 封定 -> 揭盲 -> 授权 -> 生产一个 1000g 正式批 PB-$TAG
# ---------------------------------------------------------------------------
api POST /raw-batches "{\"code\":\"RA-$TAG\",\"submitter_id\":1,\"initial_weight_g\":2000}" "$ADMIN" >/dev/null
RA_ID="$(curl -sS "$BASE/raw-batches" -H "Authorization: Bearer $ADMIN" \
  | python3 -c "import sys,json;t='$TAG';print(next(b['id'] for b in json.load(sys.stdin)['data'] if b['code']==f'RA-{t}'))")"
RD="$(api POST /rounds "{\"code\":\"R-$TAG\"}" "$ADMIN" | jp 'data.id')"
SID="$(api POST "/rounds/$RD/samples/mix" \
  "{\"recipe\":[{\"batch_id\":$RA_ID,\"weight_g\":1000}],\"drinkable_note\":\"85度\"}" "$ADMIN" | jp 'data.id')"
for i in 1 2 3 4; do
  GID="$(api POST "/rounds/$RD/groups" "{\"name\":\"G-$TAG-$i\"}" "$ADMIN" | jp 'data.id')"
  api POST "/groups/$GID/members" "{\"user_id\":$((i+1))}" "$ADMIN" >/dev/null
done
for i in 0 1 2 3; do
  SCORE=$((80 + i*3))
  api POST "/samples/$SID/scores" "{\"score\":$SCORE}" "${REV_TOKENS[$i]}" >/dev/null
done
api POST "/rounds/$RD/seal"   '{}' "$ADMIN" >/dev/null
api POST "/rounds/$RD/unblind" '{}' "$ADMIN" >/dev/null
api POST "/rounds/$RD/authorize" '{}' "$ADMIN" >/dev/null
AUTH_ID="$(curl -sS "$BASE/production/list" -H "Authorization: Bearer $PROD" \
  | python3 -c "import sys,json;rd=$RD;print(next(a['authorization_id'] for a in json.load(sys.stdin)['data'] if a['round_id']==rd and a['status']=='active'))")"
PB="$(api POST "/authorizations/$AUTH_ID/produce" \
  "{\"code\":\"PB-$TAG\",\"total_weight_g\":1000}" "$PROD" | jp 'data.id')"
echo "formal production batch: PB-$TAG id=$PB (1000000 mg loose)" >&2

# ---------------------------------------------------------------------------
# 3. 预备 300g 领用单；建盘点轮次（盘点号 + 批次 + 两名称量员）
# ---------------------------------------------------------------------------
REQ_PK="$(api POST /requisitions \
  "{\"request_no\":\"REQ-$TAG-PK\",\"shop_name\":\"盘点演示门店\",\"required_weight_g\":300,\"accepted_batch_ids\":[$PB],\"request_id\":\"$TAG-req-pk\"}" \
  "$ADMIN" | jp 'data.id')"

ST_RD="$(api POST /stocktake-rounds \
  "{\"stocktake_no\":\"PD-$TAG\",\"note\":\"拣走又退回\",\"production_batch_ids\":[$PB],\"weigher_ids\":[$W1_ID,$W2_ID],\"request_id\":\"$TAG-round\"}" \
  "$ADMIN" | jp 'data.id')"
echo "stocktake round id=$ST_RD" >&2

A1="$(curl -sS "$BASE/my/stocktake-assignments" -H "Authorization: Bearer $W1" \
  | python3 -c "import sys,json;rd=$ST_RD;pb=$PB;print(next(a['assignment_id'] for a in json.load(sys.stdin)['data'] if a['round_id']==rd and a['production_batch_id']==pb))")"
A2="$(curl -sS "$BASE/my/stocktake-assignments" -H "Authorization: Bearer $W2" \
  | python3 -c "import sys,json;rd=$ST_RD;pb=$PB;print(next(a['assignment_id'] for a in json.load(sys.stdin)['data'] if a['round_id']==rd and a['production_batch_id']==pb))")"

# ---------------------------------------------------------------------------
# 4. 两人取开始号（本人令牌；w2 走 round+batch 嵌套路径）
# ---------------------------------------------------------------------------
api POST "/stocktake-assignments/$A1/tickets" \
  "{\"kind\":\"start\",\"request_id\":\"$TAG-w1-start\"}" "$W1" | jp 'data.ticket_no' >&2
api POST "/stocktake-rounds/$ST_RD/batches/$PB/tickets" \
  "{\"kind\":\"start\",\"request_id\":\"$TAG-w2-start\"}" "$W2" | jp 'data.ticket_no' >&2

# ---------------------------------------------------------------------------
# 5. 区间内业务：300g 拣走 -> 整包退回 -> 作废该演示申请
# ---------------------------------------------------------------------------
PKG="$(api POST "/requisitions/$REQ_PK/picks" \
  "{\"pick_no\":\"PK-$TAG\",\"request_id\":\"$TAG-pick\",\"lines\":[{\"production_batch_id\":$PB,\"weight_g\":300}]}" \
  "$ADMIN" | jp 'data.package_id')"
api POST "/pick-packages/$PKG/return" \
  "{\"request_id\":\"$TAG-return\",\"reason\":\"拣走后整包退回\"}" "$ADMIN" | jp 'data.status' >&2
api POST "/requisitions/$REQ_PK/cancel" \
  "{\"request_id\":\"$TAG-req-cancel\",\"reason\":\"演示单作废\"}" "$ADMIN" | jp 'data.status' >&2

# ---------------------------------------------------------------------------
# 6. 两人取结束号并报数：w1=988000mg（退回后对齐 1000g 账），
#    w2=688g（拣走期间对齐 700g 账）；真实差额 -12000mg
# ---------------------------------------------------------------------------
api POST "/stocktake-assignments/$A1/end-ticket" \
  "{\"request_id\":\"$TAG-w1-end\"}" "$W1" | jp 'data.ticket_no' >&2
api POST "/stocktake-assignments/$A2/tickets" \
  "{\"kind\":\"end\",\"request_id\":\"$TAG-w2-end\"}" "$W2" | jp 'data.ticket_no' >&2
api POST "/stocktake-assignments/$A1/reading" \
  "{\"weight_mg\":988000,\"request_id\":\"$TAG-w1-reading\"}" "$W1" | jp 'data.weight_mg' >&2
api POST "/stocktake-rounds/$ST_RD/batches/$PB/reading" \
  "{\"weight_g\":688.0,\"request_id\":\"$TAG-w2-reading\"}" "$W2" | jp 'data.weight_mg' >&2

# ---------------------------------------------------------------------------
# 7. 站务查本轮：候选差额 / 共同候选 / 区间依据（应为 unique [-12000]）
# ---------------------------------------------------------------------------
DETAIL="$(api GET "/stocktake-rounds/$ST_RD" '' "$ADMIN")"
echo "$DETAIL" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
b = d["batches"][0]
print("verdict:", b["verdict"], "common_mg:", b["candidate_common_diffs_mg"], "postable:", d["postable"])
for a in b["assignments"]:
    print(" ", a["weigher_display_name"], "reading=", a["reading_mg"], "diffs=", a["candidate_diffs_mg"])
    for c in a["candidate_books"]:
        e = c["entry"]
        print("    book=", c["book_mg"], "diff=", c["diff_mg"],
              "basis=", (e["kind_label"] + " " + str(e["document_no"]) + " " + str(e["delta_mg"])) if e else c["point_label"])
assert b["verdict"] == "unique"
assert b["candidate_common_diffs_mg"] == [-12000]
assert d["postable"] is True
'

# 过账前登记 990g 单（账面 1000g 时可配）
REQ_BIG="$(api POST /requisitions \
  "{\"request_no\":\"REQ-$TAG-BIG\",\"shop_name\":\"大门店\",\"required_weight_g\":990,\"accepted_batch_ids\":[$PB],\"request_id\":\"$TAG-req-big\"}" \
  "$ADMIN" | jp 'data.id')"

# ---------------------------------------------------------------------------
# 8. 整轮过账：只调该批散茶 -12000mg；随后 990g 单变 waiting，余量 988g
# ---------------------------------------------------------------------------
api POST "/stocktake-rounds/$ST_RD/post" \
  "{\"request_id\":\"$TAG-post\"}" "$ADMIN" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
r = d["posting"][0]
print("posted:", d["status"], "diff_mg=", r["posted_diff_mg"],
      "book:", r["book_before_mg"], "->", r["book_after_mg"])
assert d["status"] == "posted" and r["posted_diff_mg"] == -12000
assert r["book_after_mg"] == 988000
'
api GET "/requisitions/$REQ_BIG" '' "$ADMIN" | jp 'data.status'
api GET /requisitions/suggestions '' "$ADMIN" | python3 -c '
import sys, json
pb = '$PB'
av = [x["available_mg"] for x in json.load(sys.stdin)["data"]["bulk_available"] if x["production_batch_id"] == pb]
print("bulk available for PB:", av)
assert av == [988000]
'

# 990g 代销超过修正后余量 -> 409；988g 领用单仍可足额拣货
api POST /consignment/sales \
  "{\"sale_no\":\"SL-$TAG-990\",\"production_batch_id\":$PB,\"sold_weight_g\":990,\"received_cents\":9900,\"request_id\":\"$TAG-sale-bad\"}" \
  "$ADMIN" >/dev/null || echo "990g sale correctly rejected (409)"
REQ_OK="$(api POST /requisitions \
  "{\"request_no\":\"REQ-$TAG-OK\",\"shop_name\":\"准量店\",\"required_weight_g\":988,\"accepted_batch_ids\":[$PB],\"request_id\":\"$TAG-req-ok\"}" \
  "$ADMIN" | jp 'data.id')"
api POST "/requisitions/$REQ_OK/picks" \
  "{\"pick_no\":\"PK-$TAG-OK\",\"request_id\":\"$TAG-pick-ok\",\"lines\":[{\"production_batch_id\":$PB,\"weight_g\":988}]}" \
  "$ADMIN" | jp 'data.status'

# ---------------------------------------------------------------------------
# 9. 结案后查原始读数 / 判断依据 / 实际过账差额；幂等与越权示例
# ---------------------------------------------------------------------------
api GET "/stocktake-rounds/$ST_RD" '' "$ADMIN" | python3 -c '
import sys, json
d = json.load(sys.stdin)["data"]
b = d["batches"][0]
print("closed round:", d["round_no"], d["status"],
      "raw readings:", sorted(a["reading_mg"] for a in b["assignments"]),
      "posted_diff:", b["posted_diff_mg"])
assert d["status"] == "posted" and b["posted_diff_mg"] == -12000
'
echo "" >&2
echo "DONE: 两次称量在拣走又退回区间合出唯一 -12g 差额，并影响后续领用/代销。" >&2
