#!/usr/bin/env bash
# 停止本地服务。优先用 start-all.sh 记下的 pid 文件，没有就按 jps 里的 jar 名兜底。
#
# 用法：
#   scripts/stop-all.sh                  # 停全部
#   scripts/stop-all.sh order payment    # 只停指定服务
#   GRACE_TIMEOUT=30 scripts/stop-all.sh # 先等 30 秒优雅停机，再强杀（默认 3 秒）
#
# 关于强杀：实测本机这套服务对 SIGTERM 不响应（kill 返回 0，但进程不退出、日志也没有
# 任何 shutdown 记录，关机钩子被 Kafka/Nacos 卡住），所以默认只等 3 秒就 KILL，
# 把"停服务"从两分半压到几秒。Kafka 消费端按 eventId 幂等，重放不会重复入账。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_DIR="$ROOT/.run"
GRACE_TIMEOUT="${GRACE_TIMEOUT:-3}"

ALL="auth user product inventory order payment gateway"

jar_name_of() {
  case "$1" in
    auth) echo yichen-auth ;;
    gateway) echo yichen-gateway ;;
    *) echo "yichen-$1-service" ;;
  esac
}

# 只用 jps 定位，不相信 pid 文件：
# 1) pid 文件可能是上一次启动留下的，进程号可能已被别的程序复用；
# 2) 用 ps 匹配整条命令行会误杀——命令行里恰好含 jar 名的 shell、编辑器、grep 都会被算命中。
# jps 只列 JVM 进程，第二列就是 jar 路径，按 jar 文件名精确匹配即可。
# 注意这里要列全部匹配进程，不能只取第一个：
# 万一同一个 jar 被起了两次，取第一个会让第二个变成永远停不掉的孤儿。
# jps 每次都要起一个 JVM（约 0.5～1 秒），7 个服务各查一次就白花十几秒。
# 用快照：收集阶段取一次、复查阶段再取一次，全程只调用两次。
JPS_SNAP=""
snap_jps() { JPS_SNAP="$(jps -l 2>/dev/null)"; }

find_pids() {
  local name="$1" jar_name
  jar_name="$(jar_name_of "$name")"
  printf '%s\n' "$JPS_SNAP" | awk -v j="$jar_name" '$2 ~ ("/" j "-") || $2 == j {print $1}'
}

TARGETS="$*"
[ -z "$TARGETS" ] && TARGETS="$ALL"

for name in $TARGETS; do
  case " $ALL " in
    *" $name "*) ;;
    *) echo "未知服务：${name}（可选：${ALL}）" >&2; exit 1 ;;
  esac
done

# ---- 先收集，再统一发信号：串行等待会让 7 个服务各等一遍，变成分钟级 ----------

echo "== 停止 =="
snap_jps
RUNNING=""
for name in $TARGETS; do
  pids="$(find_pids "$name")"
  if [ -z "$pids" ]; then
    echo "  [SKIP] ${name}：没有运行中的进程"
    rm -f "$PID_DIR/$(jar_name_of "$name").pid"
    continue
  fi
  [ "$(echo "$pids" | wc -l | tr -d ' ')" -gt 1 ] \
    && echo "  !! ${name} 有多个进程（pid $(echo $pids | tr '\n' ' ')），一并清理"
  for pid in $pids; do
    RUNNING="$RUNNING $name:$pid"
  done
done

if [ -z "$RUNNING" ]; then
  echo "完成。"
  exit 0
fi

for entry in $RUNNING; do
  kill "${entry#*:}" 2>/dev/null || true
done

deadline=$(( $(date +%s) + GRACE_TIMEOUT ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  alive=0
  for entry in $RUNNING; do
    kill -0 "${entry#*:}" 2>/dev/null && alive=$((alive + 1))
  done
  [ "$alive" -eq 0 ] && break
  sleep 1
done

for entry in $RUNNING; do
  name="${entry%%:*}"
  pid="${entry#*:}"
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
    echo "  [KILL] ${name} pid ${pid}"
  else
    echo "  [STOP] ${name} pid ${pid}（收到 SIGTERM 正常退出）"
  fi
  rm -f "$PID_DIR/$(jar_name_of "$name").pid"
done

left=""
snap_jps
for name in $TARGETS; do
  [ -n "$(find_pids "$name")" ] && left="$left $name"
done

if [ -n "$left" ]; then
  echo "仍有进程未退出：${left}" >&2
  exit 1
fi
echo "完成。"