#!/usr/bin/env bash
# 退款闭环端到端验证：下单 → 取消（回补库存）→ 伪造"迟到支付"（支付单置 PAID + 投递支付成功事件）
# → 订单侧自动建退款单 → 触发渠道退款 → 断言 REFUNDED。
#
# 用法：scripts/verify-refund.sh [productId]
# 可覆盖的环境变量：BASE（网关，默认 http://localhost:8088）、PAYMENT_BASE（支付服务直连，默认 8205）、
#   INTERNAL_KEY、MYSQL_CONTAINER、KAFKA_CONTAINER、DB_USER、DB_PASSWORD、USERNAME、PASSWORD
set -euo pipefail

BASE="${BASE:-http://localhost:8088}"
PAYMENT_BASE="${PAYMENT_BASE:-http://localhost:8205}"
INTERNAL_KEY="${INTERNAL_KEY:-yichen-internal-dev-key}"
MYSQL_CONTAINER="${MYSQL_CONTAINER:-yichen-cloud-mysql-1}"
KAFKA_CONTAINER="${KAFKA_CONTAINER:-yichen-cloud-kafka-1}"
DB_USER="${DB_USER:-root}"
DB_PASSWORD="${DB_PASSWORD:-yichen123456}"
USERNAME="${USERNAME:-demo}"
PASSWORD="${PASSWORD:-admin123}"
PRODUCT_ID="${1:-1001}"

pass=0
fail=0
ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=$((fail + 1)); }
mysql_q() { docker exec "$MYSQL_CONTAINER" mysql -u"$DB_USER" -p"$DB_PASSWORD" -N -e "$1" 2>/dev/null; }

echo "== 1. 登录 =="
TOKEN=$(curl -s -X POST "$BASE/api/auth/login" -H 'Content-Type: application/json' \
  -d "{\"username\":\"$USERNAME\",\"password\":\"$PASSWORD\"}" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")
[ -n "$TOKEN" ] && ok "登录成功" || bad "登录失败"

echo "== 2. 下单并取消 =="
ORDER=$(curl -s -X POST "$BASE/api/orders" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H "X-Idempotency-Key: refund-verify-$(date +%s)-$RANDOM" \
  -d "{\"items\":[{\"productId\":$PRODUCT_ID,\"quantity\":1}]}")
ORDER_NO=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['orderNo'])")
PAYMENT_NO=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['paymentNo'])")
AMOUNT=$(echo "$ORDER" | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['totalAmount'])")
ok "下单 $ORDER_NO 支付单 $PAYMENT_NO 金额 $AMOUNT"

STATUS=$(curl -s -X POST "$BASE/api/orders/$ORDER_NO/cancel" -H "Authorization: Bearer $TOKEN" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['status'])")
[ "$STATUS" = "CANCELLED" ] && ok "取消成功，库存已回补" || bad "取消失败，当前状态 $STATUS"

echo "== 3. 伪造迟到支付 =="
mysql_q "update yichen_payment.t_payment set status='PAID', pay_time=now() where payment_no='$PAYMENT_NO';"
PAY_STATUS=$(mysql_q "select status from yichen_payment.t_payment where payment_no='$PAYMENT_NO';")
[ "$PAY_STATUS" = "PAID" ] && ok "支付单置为 PAID（模拟渠道已扣款）" || bad "支付单状态异常：$PAY_STATUS"

EVENT=$(python3 - "$ORDER_NO" "$PAYMENT_NO" "$AMOUNT" <<'PY'
import json, sys, uuid, datetime
order_no, payment_no, amount = sys.argv[1], sys.argv[2], sys.argv[3]
now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
print(json.dumps({"eventId": str(uuid.uuid4()), "eventType": "PAYMENT_SUCCEEDED", "bizKey": order_no,
                  "occurredAt": now,
                  "payload": {"paymentNo": payment_no, "orderNo": order_no,
                              "amount": float(amount), "paidAt": now}}))
PY
)
echo "$EVENT" | docker exec -i "$KAFKA_CONTAINER" sh -c 'cat > /tmp/verify-refund.json'
docker exec "$KAFKA_CONTAINER" sh -c \
  '/opt/kafka/bin/kafka-console-producer.sh --bootstrap-server localhost:9092 --topic yichen-payment-succeeded < /tmp/verify-refund.json' \
  >/dev/null 2>&1
ok "已投递 PAYMENT_SUCCEEDED（订单已关闭，订单服务应自动建退款单）"

REFUND_NO=""
for _ in $(seq 1 20); do
  REFUND_NO=$(mysql_q "select refund_no from yichen_payment.t_refund where order_no='$ORDER_NO';")
  [ -n "$REFUND_NO" ] && break
  sleep 1
done
if [ -n "$REFUND_NO" ]; then
  REFUND_STATUS=$(mysql_q "select status from yichen_payment.t_refund where refund_no='$REFUND_NO';")
  ok "退款单自动建单 ${REFUND_NO}，状态 ${REFUND_STATUS}"
else
  bad "15 秒内未看到退款单，检查订单服务日志 /tmp/run-yichen-order-service.log"
  echo "结果：$pass 通过，$fail 失败"
  exit 1
fi

echo "== 4. 执行退款 =="
RESULT=$(curl -s -X POST "$PAYMENT_BASE/internal/refunds/$REFUND_NO/mock-refund" -H "X-Internal-Key: $INTERNAL_KEY" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print(d['data']['status'] if d.get('data') else d['code'])")
[ "$RESULT" = "REFUNDED" ] && ok "渠道退款完成，状态 REFUNDED" || bad "退款未完成，返回 $RESULT"

echo "== 5. 幂等复验 =="
mysql_q "select status, attempts from yichen_payment.t_refund where order_no='$ORDER_NO';" >/dev/null
AGAIN=$(curl -s -X POST "$PAYMENT_BASE/internal/refunds/$REFUND_NO/mock-refund" -H "X-Internal-Key: $INTERNAL_KEY" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['status'])")
COUNT=$(mysql_q "select count(*) from yichen_payment.t_refund where order_no='$ORDER_NO';")
[ "$AGAIN" = "REFUNDED" ] && [ "$COUNT" = "1" ] && ok "重复退款仍只有 1 笔、状态 REFUNDED" \
  || bad "幂等异常：状态 $AGAIN，退款单数 $COUNT"

echo "== 6. 用户可见性 =="
# 关单后支付成功属于"用户最想知道钱在哪"的场景：订单详情必须能带出退款进度
DETAIL=$(curl -s "$BASE/api/orders/$ORDER_NO" -H "Authorization: Bearer $TOKEN" \
  | python3 -c "import sys,json;d=json.load(sys.stdin)['data'];r=d.get('refund');print('%s|%s' % (d['status'], r['status'] if r else 'NONE'))")
[ "$DETAIL" = "CANCELLED|REFUNDED" ] && ok "订单详情展示退款：$DETAIL" \
  || bad "订单详情退款信息异常：$DETAIL（期望 CANCELLED|REFUNDED）"

echo
echo "结果：$pass 通过，$fail 失败"
[ "$fail" -eq 0 ]
