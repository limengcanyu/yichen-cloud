#!/usr/bin/env bash
# 告警投递验证：停掉一个服务，看告警能不能从 Prometheus 一路推到接收端，恢复后能不能自动解除。
#
# 链路：Prometheus 规则命中 → Alertmanager 分组 → webhook 推给 scripts/alert-sink.py → 落盘
# 这条链通了，换成飞书/钉钉机器人只差改 alertmanager.yml 里的一行 receiver。
#
# 前置：
#   cd deploy && docker compose up -d        # 需要 prometheus + alertmanager
#   scripts/start-all.sh                     # 7 个服务都在跑（脚本只停 inventory 做实验）
#
# 用法：scripts/verify-alert.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROM="${PROM:-http://127.0.0.1:9090}"
AM="${AM:-http://127.0.0.1:9093}"
SINK="${SINK:-http://127.0.0.1:9099}"
OUT="${OUT:-/tmp/yichen-alerts.jsonl}"
TRIGGER_TIMEOUT="${TRIGGER_TIMEOUT:-180}"   # 触发最多等 3 分钟（scrape×2 + for 1m + group_wait）
RESOLVE_TIMEOUT="${RESOLVE_TIMEOUT:-180}"   # 恢复最多等 3 分钟

pass=0
fail=0
ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=$((fail + 1)); }
info() { printf '  · %s\n' "$1"; }

SINK_PID=""
STOPPED=0
cleanup() {
  if [ "$STOPPED" = "1" ]; then
    echo
    echo "== 收尾：把 inventory 拉回来 =="
    bash "$ROOT/scripts/start-all.sh" inventory >/dev/null 2>&1 || true
  fi
  if [ -n "$SINK_PID" ]; then
    kill "$SINK_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# 在落盘文件里找某条告警：状态 + 名字 + instance 片段
alert_seen() {
  python3 - "$OUT" "$1" "$2" "$3" <<'PY'
import json, sys
path, status, name, inst = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
try:
    lines = open(path, encoding="utf-8").read().splitlines()
except FileNotFoundError:
    sys.exit(1)
for line in lines:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        continue
    for a in rec.get("payload", {}).get("alerts", []):
        labels = a.get("labels", {})
        if a.get("status") == status and labels.get("alertname") == name and inst in (labels.get("instance") or ""):
            sys.exit(0)
sys.exit(1)
PY
}

wait_alert() {  # $1=status $2=超时秒
  local i
  for ((i = 0; i < $2; i += 3)); do
    alert_seen "$1" YichenServiceDown ":8203" && return 0
    sleep 3
  done
  return 1
}

echo "== 0. 前置检查 =="
code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$PROM/-/ready")
[ "$code" = "200" ] && ok "Prometheus 就绪（${PROM}）" || { bad "Prometheus 不可达（${PROM}），先 cd deploy && docker compose up -d"; exit 1; }
code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$AM/-/ready")
[ "$code" = "200" ] && ok "Alertmanager 就绪（${AM}）" || { bad "Alertmanager 不可达（${AM}），先 cd deploy && docker compose up -d"; exit 1; }

inventory_up=$(curl -s "$PROM/api/v1/query?query=up%7Bjob%3D%22yichen-services%22%2Cinstance%3D%22host.docker.internal%3A8203%22%7D" \
  | python3 -c "import sys,json;r=json.load(sys.stdin)['data']['result'];print(r[0]['value'][1] if r else 'none')")
if [ "$inventory_up" = "1" ]; then
  ok "基线正常：inventory 目前是 up=1"
else
  bad "inventory 当前 up=$inventory_up，先 scripts/start-all.sh 再验"
  exit 1
fi

echo
echo "== 1. 接收端 =="
if curl -s -o /dev/null -m 2 "$SINK"; then
  info "已有 sink 在跑，复用"
else
  : > "$OUT"
  nohup python3 "$ROOT/scripts/alert-sink.py" --out "$OUT" >/tmp/yichen-alert-sink.log 2>&1 &
  SINK_PID=$!
  sleep 1
  curl -s -o /dev/null -m 2 "$SINK" && ok "已启动本地接收端（pid ${SINK_PID}）" || { bad "接收端启动失败，看 /tmp/yichen-alert-sink.log"; exit 1; }
fi
: > "$OUT"
ok "接收端可用，日志清空（${OUT}）"

echo
echo "== 2. 规则与推送目标都已加载 =="
curl -s "$PROM/api/v1/rules" | grep -q YichenServiceDown \
  && ok "Prometheus 已加载 YichenServiceDown 规则" || bad "规则没加载，检查 deploy/prometheus/rules.yml 挂载"
curl -s "$PROM/api/v1/alertmanagers" | grep -q '"activeAlertmanagers":\[{' \
  && ok "Prometheus 已连上 Alertmanager" || bad "Prometheus 未连上 Alertmanager，检查 prometheus.yml 的 alerting 段"

echo
echo "== 3. 制造故障：停掉 inventory =="
bash "$ROOT/scripts/stop-all.sh" inventory >/dev/null 2>&1
STOPPED=1
ok "inventory 已停止，等告警触发（最多 ${TRIGGER_TIMEOUT}s）"

if wait_alert firing "$TRIGGER_TIMEOUT"; then
  ok "接收端收到 firing：YichenServiceDown（:8203）"
else
  bad "等了 ${TRIGGER_TIMEOUT}s 没收到 firing，排查：curl $PROM/api/v1/alerts"
fi

echo
echo "== 4. Alertmanager 侧也能看到这条告警 =="
curl -s "$AM/api/v2/alerts" | grep -q 'YichenServiceDown' \
  && ok "Alertmanager /api/v2/alerts 里有该告警" || bad "Alertmanager 里没有，检查路由与 silence"

echo
echo "== 5. 恢复：把 inventory 拉回来，告警应自动解除 =="
bash "$ROOT/scripts/start-all.sh" inventory >/dev/null 2>&1
if [ $? -ne 0 ]; then
  bad "inventory 没能启动，看 /tmp/run-yichen-inventory-service.log"
else
  STOPPED=0
  ok "inventory 已恢复并健康"
fi

if wait_alert resolved "$RESOLVE_TIMEOUT"; then
  ok "接收端收到 resolved：告警自动解除（send_resolved 生效）"
else
  bad "等了 ${RESOLVE_TIMEOUT}s 没收到 resolved"
fi

echo
echo "== 6. 落盘内容抽查 =="
python3 - "$OUT" <<'PY'
import json, sys
path = sys.argv[1]
lines = [json.loads(l) for l in open(path, encoding="utf-8").read().splitlines() if l.strip()]
alerts = [a for r in lines for a in r.get("payload", {}).get("alerts", [])]
if not alerts:
    print("  \033[31m✗\033[0m 文件里没有告警内容")
    sys.exit(1)
first = alerts[0]
labels = first.get("labels", {})
need = ["alertname", "instance", "severity"]
missing = [k for k in need if not labels.get(k)]
print(f"  \033[32m✓\033[0m 共 {len(alerts)} 条告警；alertname={labels.get('alertname')} instance={labels.get('instance')} severity={labels.get('severity')}")
print(f"  \033[32m✓\033[0m annotations.summary = {first.get('annotations', {}).get('summary', '')}")
if missing:
    print(f"  \033[31m✗\033[0m 缺字段：{missing}")
    sys.exit(1)
PY
if [ $? -eq 0 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); fi

echo
echo "结果：$pass 通过，$fail 失败"
[ "$fail" -eq 0 ]