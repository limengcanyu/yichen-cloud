#!/usr/bin/env bash
# 支付回调验签端到端验证：不带 JWT 调网关回调接口 → 验签通过推进支付单 → 订单转 PAID →
# 重复通知 / 坏签名 / 金额不符 / 过期时间戳 全部按预期拒绝。
#
# 待签串（字段顺序固定，金额两位小数）：
#   channel \n paymentNo \n channelTradeNo \n amount \n status \n timestamp \n nonce
# 算法：HMAC-SHA256，十六进制小写，放请求头 X-Pay-Signature。
#
# 用法：scripts/verify-callback.sh [productId]
set -euo pipefail

BASE="${BASE:-http://localhost:8088}"
SECRET="${PAY_CALLBACK_SECRET_MOCK:-yichen-callback-secret-mock}"
MYSQL_CONTAINER="${MYSQL_CONTAINER:-yichen-cloud-mysql-1}"
DB_USER="${DB_USER:-root}"
DB_PASSWORD="${DB_PASSWORD:-yichen123456}"
USERNAME="${USERNAME:-demo}"
PASSWORD="${PASSWORD:-admin123}"
PRODUCT_ID="${1:-1001}"
CHANNEL="mock"

pass=0
fail=0
ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=$((fail + 1)); }
mysql_q() { docker exec "$MYSQL_CONTAINER" mysql -u"$DB_USER" -p"$DB_PASSWORD" -N -e "$1" 2>/dev/null; }

# $1 paymentNo $2 tradeNo $3 amount $4 status $5 timestamp $6 nonce
sign() {
  python3 - "$CHANNEL" "$1" "$2" "$3" "$4" "$5" "$6" "$SECRET" <<'PY'
import hashlib, hmac, sys
channel, payment_no, trade_no, amount, status, ts, nonce, secret = sys.argv[1:9]
canonical = "\n".join([channel, payment_no, trade_no, f"{float(amount):.2f}", status, ts, nonce])
print(hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest())
PY
}

post_callback() {
  # $1 body json, $2 signature
  curl -s -o /tmp/cb-resp.json -w '%{http_code}' -X POST "$BASE/api/payments/callback/$CHANNEL" \
    -H 'Content-Type: application/json' -H "X-Pay-Signature: $2" -d "$1"
}

body() {
  printf '{"paymentNo":"%s","channelTradeNo":"%s","amount":%s,"status":"%s","timestamp":%s,"nonce":"%s"}' \
    "$1" "$2" "$3" "$4" "$5" "$6"
}

echo "== 1. 下单（不支付）=="
TOKEN=$(curl -s -X POST "$BASE/api/auth/login" -H 'Content-Type: application/json' \
  -d "{\"username\":\"$USERNAME\",\"password\":\"$PASSWORD\"}" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")
ORDER=$(curl -s -X POST "$BASE/api/orders" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H "X-Idempotency-Key: callback-verify-$(date +%s)-$RANDOM" \
  -d "{\"items\":[{\"productId\":$PRODUCT_ID,\"quantity\":1}]}")
ORDER_NO=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['orderNo'])")
PAY_NO=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['paymentNo'])")
AMOUNT=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['totalAmount'])")
TRADE_NO="CB$(date +%s)$RANDOM"
ok "订单 ${ORDER_NO} 支付单 ${PAY_NO} 金额 ${AMOUNT}"

echo "== 2. 渠道回调（无 JWT，靠签名）=="
TS=$(python3 -c 'import time;print(int(time.time()*1000))')
NONCE="nonce-$(python3 -c 'import uuid;print(uuid.uuid4())')"
BODY=$(body "$PAY_NO" "$TRADE_NO" "$AMOUNT" SUCCESS "$TS" "$NONCE")
SIG=$(sign "$PAY_NO" "$TRADE_NO" "$AMOUNT" SUCCESS "$TS" "$NONCE")
CODE=$(post_callback "$BODY" "$SIG")
STATUS=$(python3 -c "import json;d=json.load(open('/tmp/cb-resp.json'));print((d.get('data') or {}).get('status'))")
[ "$CODE" = "200" ] && [ "$STATUS" = "PAID" ] && ok "验签通过，支付单转 PAID" \
  || bad "回调失败 HTTP ${CODE} -> $(cat /tmp/cb-resp.json)"

CHANNEL_ROW=$(mysql_q "select channel,channel_trade_no from yichen_payment.t_payment where payment_no='$PAY_NO';")
[ "$CHANNEL_ROW" = "$CHANNEL	$TRADE_NO" ] && ok "渠道与流水号已落库：${CHANNEL_ROW}" \
  || bad "渠道字段未落库：${CHANNEL_ROW}"

echo "== 3. 订单是否被事件推进 =="
ORDER_STATUS=""
for _ in $(seq 1 15); do
  ORDER_STATUS=$(curl -s "$BASE/api/orders/$ORDER_NO" -H "Authorization: Bearer $TOKEN" \
    | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['status'])")
  [ "$ORDER_STATUS" = "PAID" ] && break
  sleep 1
done
[ "$ORDER_STATUS" = "PAID" ] && ok "订单已转为 PAID（Kafka 事件生效）" || bad "订单状态 ${ORDER_STATUS}"

echo "== 4. 拒绝对抗 =="
CODE=$(post_callback "$BODY" "$SIG")
ERR=$(python3 -c "import json;print(json.load(open('/tmp/cb-resp.json')).get('code'))")
[ "$CODE" = "409" ] && [ "$ERR" = "5008" ] && ok "同一 nonce 重放被拒：409/5008" \
  || bad "重放未被拦截：HTTP ${CODE} code ${ERR}"

TS2=$(python3 -c 'import time;print(int(time.time()*1000))')
NONCE2="nonce-$(python3 -c 'import uuid;print(uuid.uuid4())')"
BODY2=$(body "$PAY_NO" "$TRADE_NO" "$AMOUNT" SUCCESS "$TS2" "$NONCE2")
SIG2=$(sign "$PAY_NO" "$TRADE_NO" "$AMOUNT" SUCCESS "$TS2" "$NONCE2")
CODE=$(post_callback "$BODY2" "$SIG2")
DUP=$(python3 -c "import json;print((json.load(open('/tmp/cb-resp.json')).get('data') or {}).get('duplicated'))")
[ "$DUP" = "True" ] && ok "新 nonce 重复通知幂等返回 duplicated=true" || bad "幂等标志异常：${DUP}"

CODE=$(post_callback "$BODY2" "deadbeef")
ERR=$(python3 -c "import json;print(json.load(open('/tmp/cb-resp.json')).get('code'))")
[ "$CODE" = "401" ] && [ "$ERR" = "5006" ] && ok "伪造签名被拒：401/5006" || bad "坏签名未被拦截：HTTP ${CODE} code ${ERR}"

TS3=$(python3 -c 'import time;print(int(time.time()*1000))')
NONCE3="nonce-$(python3 -c 'import uuid;print(uuid.uuid4())')"
BODY3=$(body "$PAY_NO" "TAMPER-$TRADE_NO" 0.01 SUCCESS "$TS3" "$NONCE3")
SIG3=$(sign "$PAY_NO" "TAMPER-$TRADE_NO" 0.01 SUCCESS "$TS3" "$NONCE3")
CODE=$(post_callback "$BODY3" "$SIG3")
ERR=$(python3 -c "import json;print(json.load(open('/tmp/cb-resp.json')).get('code'))")
[ "$CODE" = "409" ] && [ "$ERR" = "5007" ] && ok "金额被改动（签名合法但金额不符）：409/5007" \
  || bad "金额篡改未被拦截：HTTP ${CODE} code ${ERR}"

OLD_TS=$(( $(python3 -c 'import time;print(int(time.time()*1000))') - 600000 ))
NONCE4="nonce-$(python3 -c 'import uuid;print(uuid.uuid4())')"
BODY4=$(body "$PAY_NO" "OLD-$TRADE_NO" "$AMOUNT" SUCCESS "$OLD_TS" "$NONCE4")
SIG4=$(sign "$PAY_NO" "OLD-$TRADE_NO" "$AMOUNT" SUCCESS "$OLD_TS" "$NONCE4")
CODE=$(post_callback "$BODY4" "$SIG4")
ERR=$(python3 -c "import json;print(json.load(open('/tmp/cb-resp.json')).get('code'))")
[ "$CODE" = "401" ] && [ "$ERR" = "5006" ] && ok "10 分钟前的旧通知重放被拒：401/5006" \
  || bad "过期通知未被拦截：HTTP ${CODE} code ${ERR}"

echo
echo "结果：$pass 通过，$fail 失败"
[ "$fail" -eq 0 ]
