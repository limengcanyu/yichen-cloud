#!/usr/bin/env bash
# 主动查单验证：构造"用户已经付了钱，但回调没到"的场景，看定时任务能不能自己把订单捞成 PAID；
# 同时验证渠道没付、渠道金额不符这两种情况不会被误判。
#
# 前置：支付服务需以较短周期启动，否则要等默认的 2 分钟 + 60 秒：
#   YICHEN_PAYMENT_QUERY_STALE_MINUTES=0 YICHEN_PAYMENT_QUERY_INTERVAL=15s \
#   YICHEN_PAYMENT_QUERY_INITIAL_DELAY=10s MYSQL_PORT=3307 java -jar ...payment-service.jar
#
# 用法：scripts/verify-query.sh [productId]
set -euo pipefail

BASE="${BASE:-http://localhost:8088}"
PAYMENT_BASE="${PAYMENT_BASE:-http://localhost:8205}"
INTERNAL_KEY="${INTERNAL_KEY:-yichen-internal-dev-key}"
MYSQL_CONTAINER="${MYSQL_CONTAINER:-yichen-cloud-mysql-1}"
DB_USER="${DB_USER:-root}"
DB_PASSWORD="${DB_PASSWORD:-yichen123456}"
USERNAME="${USERNAME:-demo}"
PASSWORD="${PASSWORD:-admin123}"
PRODUCT_ID="${1:-1001}"
WAIT="${WAIT:-40}"

pass=0
fail=0
ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=$((fail + 1)); }
mysql_q() { docker exec "$MYSQL_CONTAINER" mysql -u"$DB_USER" -p"$DB_PASSWORD" -N -e "$1" 2>/dev/null; }

TOKEN=$(curl -s -X POST "$BASE/api/auth/login" -H 'Content-Type: application/json' \
  -d "{\"username\":\"$USERNAME\",\"password\":\"$PASSWORD\"}" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")

new_order() {
  local resp
  resp=$(curl -s -X POST "$BASE/api/orders" -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' -H "X-Idempotency-Key: query-verify-$(date +%s%N)-$RANDOM" \
    -d "{\"items\":[{\"productId\":$PRODUCT_ID,\"quantity\":1}]}")
  echo "$resp" | python3 -c "import sys,json;d=json.load(sys.stdin)['data'];print(d['orderNo'],d['paymentNo'],d['totalAmount'])"
}

pay_status() { mysql_q "select status from yichen_payment.t_payment where payment_no='$1';"; }
order_status() {
  curl -s "$BASE/api/orders/$1" -H "Authorization: Bearer $TOKEN" \
    | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['status'])"
}

echo "== 1. 用户已付款，但回调没有送达 =="
read -r ORDER_NO PAY_NO AMOUNT <<< "$(new_order)"
PSTATE=$(pay_status "$PAY_NO")
ok "下单 ${ORDER_NO} 支付单 ${PAY_NO} 金额 ${AMOUNT}，当前状态 ${PSTATE}"
curl -s -X POST "$PAYMENT_BASE/internal/mock-channel/trades/$PAY_NO?amount=$AMOUNT" \
  -H "X-Internal-Key: $INTERNAL_KEY" >/dev/null
ok "渠道侧记为已收款（不触发回调）"

FINAL_PAY=""
FINAL_ORDER=""
for _ in $(seq 1 "$WAIT"); do
  FINAL_PAY=$(pay_status "$PAY_NO")
  [ "$FINAL_PAY" = "PAID" ] && break
  sleep 1
done
[ "$FINAL_PAY" = "PAID" ] && ok "主动查单把支付单补成 PAID" || bad "等待 ${WAIT}s 后支付单仍为 $FINAL_PAY"

TRADE=$(mysql_q "select channel_trade_no from yichen_payment.t_payment where payment_no='$PAY_NO';")
case "$TRADE" in
  MOCKQ*) ok "渠道流水号已落库：$TRADE" ;;
  *) bad "渠道流水号异常：$TRADE" ;;
esac

for _ in $(seq 1 15); do
  FINAL_ORDER=$(order_status "$ORDER_NO")
  [ "$FINAL_ORDER" = "PAID" ] && break
  sleep 1
done
[ "$FINAL_ORDER" = "PAID" ] && ok "订单跟着转成 PAID（事件照常发出）" || bad "订单状态 $FINAL_ORDER"

echo "== 2. 渠道没付款：不能被查单误判 =="
read -r ORDER2 PAY2 AMOUNT2 <<< "$(new_order)"
sleep $(( $(echo "$WAIT" | awk '{print int($1/2)}') + 5 ))
ST2=$(pay_status "$PAY2")
[ "$ST2" = "WAIT_PAY" ] && ok "未付款的支付单仍为 WAIT_PAY（${PAY2}）" || bad "未付款却被改成 $ST2"

echo "== 3. 渠道金额与支付单不一致：宁可不动 =="
read -r ORDER3 PAY3 AMOUNT3 <<< "$(new_order)"
curl -s -X POST "$PAYMENT_BASE/internal/mock-channel/trades/$PAY3?amount=0.01" \
  -H "X-Internal-Key: $INTERNAL_KEY" >/dev/null
sleep 20
ST3=$(pay_status "$PAY3")
[ "$ST3" = "WAIT_PAY" ] && ok "金额不符时保持 WAIT_PAY，不按错金额入账" || bad "金额不符却被改成 $ST3"

echo
echo "结果：$pass 通过，$fail 失败"
[ "$fail" -eq 0 ]
