#!/usr/bin/env bash
# 死信队列（DLT）重放：把进过 <topic>.DLT 的消息重新投回原 topic。
#
# 用法：
#   scripts/replay-dlt.sh yichen-payment-succeeded          # 重放全部
#   scripts/replay-dlt.sh yichen-payment-succeeded 10       # 只重放前 10 条
#   scripts/replay-dlt.sh --dry-run yichen-payment-succeeded  # 只统计，不重放
#
# 说明：
#   - 依赖本机 docker 里的 Kafka 容器，容器名默认 yichen-cloud-kafka-1，可用 KAFKA_CONTAINER 覆盖。
#   - Kafka 不会因为"被消费过"就从 DLT 里删消息，所以重复执行会重复投递；
#     消费端按 eventId 做幂等（Redis 标记 + 数据库条件更新），重放不会造成重复入账。
#   - 重放前建议先看日志确认失败原因已修好，否则消息会再次回到 DLT。
set -euo pipefail

CONTAINER="${KAFKA_CONTAINER:-yichen-cloud-kafka-1}"
BOOTSTRAP="${KAFKA_BOOTSTRAP:-localhost:9092}"
KAFKA_BIN="/opt/kafka/bin"

MAX_MESSAGES=""
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) if [[ -z "${TOPIC:-}" ]]; then TOPIC="$1"; else MAX_MESSAGES="$1"; fi; shift ;;
  esac
done

if [[ -z "${TOPIC:-}" ]]; then
  echo "用法: $0 [--dry-run] <原topic> [最多重放条数]" >&2
  echo "例如: $0 yichen-payment-succeeded" >&2
  exit 2
fi

DLT_TOPIC="${TOPIC}.DLT"
DUMP="$(mktemp)"
trap 'rm -f "$DUMP"' EXIT

MAX_ARGS=()
if [[ -n "$MAX_MESSAGES" ]]; then
  MAX_ARGS=(--max-messages "$MAX_MESSAGES")
fi

echo "读取 $DLT_TOPIC ..."
set +e
docker exec -i "$CONTAINER" "$KAFKA_BIN/kafka-console-consumer.sh" \
  --bootstrap-server "$BOOTSTRAP" \
  --topic "$DLT_TOPIC" \
  --from-beginning \
  --timeout-ms 5000 \
  "${MAX_ARGS[@]}" > "$DUMP" 2>/dev/null
set -e

COUNT=$(grep -c . "$DUMP" || true)
if [[ "$COUNT" -eq 0 ]]; then
  echo "没有待重放的消息（$DLT_TOPIC 为空，或 topic 不存在）"
  exit 0
fi
echo "待重放: ${COUNT} 条"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "--dry-run：不投递。第一条预览："
  head -1 "$DUMP" | cut -c1-300
  exit 0
fi

docker exec -i "$CONTAINER" "$KAFKA_BIN/kafka-console-producer.sh" \
  --bootstrap-server "$BOOTSTRAP" \
  --topic "$TOPIC" < "$DUMP"

echo "已投回 ${TOPIC}，共 ${COUNT} 条"
echo "检查订单服务日志里的「重复事件，跳过处理」与「支付结果处理完成」确认消费结果。"
echo "注意：消息仍留在 ${DLT_TOPIC}，Kafka 不会自动清理，重复执行会重复投递（消费端幂等兜底）。"