#!/usr/bin/env bash
# 一键启动本地全套服务：auth + user/product/inventory/order/payment + 网关。
#
# 用法：
#   scripts/start-all.sh                  # 全部启动（端口已在监听的服务会跳过）
#   scripts/start-all.sh order payment    # 只启动指定服务
#   HEALTH_TIMEOUT=120 scripts/start-all.sh
#
# 环境变量：
#   JAVA_BIN        指定 java 可执行文件。默认顺序：JAVA_HOME/bin/java → macOS 的 JDK 21 → PATH 里的 java
#                    （系统 PATH 里可能是更高的 JDK，本项目统一按 21 跑）
#   MYSQL_PORT      MySQL 端口，默认 3307（3306 留给本机另一套环境）
#   GATEWAY_PORT    网关端口，默认 8088
#   HEALTH_TIMEOUT  每个服务的健康等待秒数，默认 90
#
# 日志：/tmp/run-<jar 名>.log     pid：.run/<jar 名>.pid
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_DIR="$ROOT/.run"
MYSQL_PORT="${MYSQL_PORT:-3307}"
GATEWAY_PORT="${GATEWAY_PORT:-8088}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"

ALL="auth user product inventory order payment gateway"

port_of() {
  case "$1" in
    auth) echo 8200 ;;
    user) echo 8201 ;;
    product) echo 8202 ;;
    inventory) echo 8203 ;;
    order) echo 8204 ;;
    payment) echo 8205 ;;
    gateway) echo "$GATEWAY_PORT" ;;
  esac
}

module_of() {
  case "$1" in
    auth) echo yichen-platform/yichen-auth ;;
    gateway) echo yichen-platform/yichen-gateway ;;
    *) echo "yichen-services/yichen-$1-service" ;;
  esac
}

jar_name_of() {
  case "$1" in
    auth) echo yichen-auth ;;
    gateway) echo yichen-gateway ;;
    *) echo "yichen-$1-service" ;;
  esac
}

# ---- 前置检查 ----------------------------------------------------------------

resolve_java() {
  if [ -n "${JAVA_BIN:-}" ] && [ -x "$JAVA_BIN" ]; then echo "$JAVA_BIN"; return 0; fi
  if [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA_HOME/bin/java" ]; then echo "$JAVA_HOME/bin/java"; return 0; fi
  # macOS：优先挑 JDK 21，与 mvn 编译使用的版本保持一致；系统 PATH 里的 java 可能是更高的预览版
  if [ "$(uname)" = "Darwin" ] && [ -x /usr/libexec/java_home ]; then
    local home21
    home21="$(/usr/libexec/java_home -v 21 2>/dev/null || true)"
    if [ -n "$home21" ] && [ -x "$home21/bin/java" ]; then echo "$home21/bin/java"; return 0; fi
  fi
  if command -v java >/dev/null 2>&1; then command -v java; return 0; fi
  return 1
}

JAVA_BIN="$(resolve_java)" || {
  echo "找不到 java。请设置 JAVA_BIN=/path/to/java 或 JAVA_HOME 后重试。" >&2
  exit 1
}

# 用 lsof 读内核的监听表，而不是自己去连一下。
# /dev/tcp 探测在"服务刚开始监听"的那几秒会误判成端口空闲，于是又拉起第二个进程。
port_open() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
}

is_healthy() {
  [ "$(curl -s -o /dev/null -m 2 -w '%{http_code}' "http://127.0.0.1:$1/actuator/health" 2>/dev/null)" = "200" ]
}

port_owner() {
  local out
  out="$(lsof -nP +c 0 -iTCP:"$1" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1 " (pid " $2 ")"}')"
  echo "${out:-未知}"
}

# 某个 pid 实际在监听哪些端口（不看环境变量，直接看内核），用来发现"改了端口配置但旧进程还在"
pid_ports() {
  lsof -nP -a -p "$1" -iTCP -sTCP:LISTEN 2>/dev/null \
    | awk 'NR>1 {n=$9; sub(/.*:/,"",n); print n}' | sort -u | tr '\n' ' '
}

# 端口被占时用来分辨"自己的服务还在启动"还是"别人的进程占着"。
# 只按 jps 第二列的 jar 路径精确匹配：命令行里恰好含 jar 名的 shell / grep 不算。
running_pid() {
  jps -l 2>/dev/null | awk -v j="$1" '$2 ~ ("/" j "-") || $2 == j {print $1; exit}'
}

warn_deps() {
  local missed=""
  port_open "$MYSQL_PORT" || missed="$missed MySQL:$MYSQL_PORT"
  port_open 6379 || missed="$missed Redis:6379"
  port_open 8848 || missed="$missed Nacos:8848"
  port_open 29092 || missed="$missed Kafka:29092"
  if [ -n "$missed" ]; then
    echo "!! 以下依赖当前不可达，服务可能起不来或功能降级：$missed"
    echo "   起依赖：cd deploy && docker compose up -d"
    echo
  fi
}

# ---- 启动与健康检查 ----------------------------------------------------------

start_one() {
  local name="$1" module port jar jar_name log pid_file
  module="$(module_of "$name")"
  port="$(port_of "$name")"
  jar_name="$(jar_name_of "$name")"
  jar="$ROOT/$module/target/$jar_name-1.0.0-SNAPSHOT.jar"
  log="/tmp/run-$jar_name.log"
  pid_file="$PID_DIR/$jar_name.pid"

  if [ ! -f "$jar" ]; then
    echo "  [SKIP] ${name}：jar 不存在（$module/target/），先执行 mvn install"
    return 2
  fi
  # 判定顺序：先看这个 jar 是不是已经有进程，再看端口。
  # 只按端口判断会漏掉"正在启动、端口刚开"的窗口，那时会重复拉起第二个进程。
  local alive_pid
  alive_pid="$(running_pid "$jar_name")"
  if [ -n "$alive_pid" ]; then
    if is_healthy "$port"; then
      echo "  [SKIP] ${name}：已在运行且健康（pid ${alive_pid}），要重启用 stop-all.sh 先停"
    else
      local actual_ports
      actual_ports="$(pid_ports "$alive_pid")"
      if [ -n "$actual_ports" ] && [[ " $actual_ports " != *" $port "* ]]; then
        # 典型场景：改了 GATEWAY_PORT 想换端口，旧进程还在原端口上。等着健康只会白等满超时。
        echo "  [PORT] ${name}：已有进程 pid ${alive_pid} 监听 ${actual_ports}，与期望端口 $port 不一致"
        echo "             要换端口请先 scripts/stop-all.sh ${name}"
        return 2
      fi
      echo "  [WAIT] ${name}：进程 pid ${alive_pid} 已在，但健康未通过，按正在启动处理，继续等它就绪"
      STARTED="$STARTED $name"
    fi
    return 0
  fi
  if port_open "$port"; then
    # 没有自己的进程，端口却被占：本机 8080 就是这种情况，不能当成"服务已在跑"
    echo "  [CONFLICT] ${name}：端口 $port 被其它进程占用（本服务没有进程在跑），换端口或先释放"
    echo "             占用的进程：$(port_owner "$port")"
    return 2
  fi

  # 注意：不要写成 "JAVA=... && nohup $JAVA ... &"，& 会把整条链丢进子 shell，变量在父 shell 里是空的
  (
    cd "$ROOT" || exit 1
    if [ "$name" = "gateway" ]; then
      MYSQL_PORT="$MYSQL_PORT" SERVER_PORT="$port" \
        nohup "$JAVA_BIN" -Xms128m -Xmx384m -jar "$jar" > "$log" 2>&1 &
    else
      MYSQL_PORT="$MYSQL_PORT" \
        nohup "$JAVA_BIN" -Xms128m -Xmx384m -jar "$jar" > "$log" 2>&1 &
    fi
    echo $! > "$pid_file"
  )
  echo "  [START] $name 端口 $port  pid $(cat "$pid_file" 2>/dev/null)  日志 $log"
  STARTED="$STARTED $name"
  return 0
}

# 返回 0 就绪 / 1 超时未就绪 / 2 进程已退出（别让崩掉的进程白等满超时）
wait_health() {
  local name="$1" port deadline code pid jar_name
  port="$(port_of "$name")"
  jar_name="$(jar_name_of "$name")"
  pid="$(cat "$PID_DIR/$jar_name.pid" 2>/dev/null || true)"
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then pid="$(running_pid "$jar_name")"; fi
  deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    code=$(curl -s -o /dev/null -m 2 -w '%{http_code}' "http://127.0.0.1:$port/actuator/health" 2>/dev/null)
    [ "$code" = "200" ] && return 0
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      pid="$(running_pid "$jar_name")"
      [ -z "$pid" ] && return 2
    fi
    sleep 1
  done
  return 1
}

# ---- 主流程 ------------------------------------------------------------------

TARGETS="$*"
[ -z "$TARGETS" ] && TARGETS="$ALL"

for name in $TARGETS; do
  case " $ALL " in
    *" $name "*) ;;
    *) echo "未知服务：${name}（可选：${ALL}）" >&2; exit 1 ;;
  esac
done

case "$HEALTH_TIMEOUT" in
  ''|*[!0-9]*) echo "HEALTH_TIMEOUT 必须是整数秒：$HEALTH_TIMEOUT" >&2; exit 1 ;;
esac

mkdir -p "$PID_DIR"
echo "项目根：$ROOT"
echo "java：${JAVA_BIN}（$( "$JAVA_BIN" -version 2>&1 | head -1 )）"
echo "MySQL 端口：$MYSQL_PORT"
warn_deps

echo "== 启动 =="
STARTED=""
FAILED=0
for name in $TARGETS; do
  start_one "$name"
  case $? in
    2) FAILED=1 ;;
  esac
done

if [ -z "$STARTED" ]; then
  echo
  echo "没有需要启动的服务。"
  exit "$FAILED"
fi

echo "== 等待健康（最多 ${HEALTH_TIMEOUT}s） =="
BAD=""
for name in $STARTED; do
  wait_health "$name"
  rc=$?
  case $rc in
    0) echo "  [OK]   $name :$(port_of "$name")" ;;
    2) echo "  [DIED] $name :$(port_of "$name") 进程已退出，没等到健康检查"
       BAD="$BAD $name"; FAILED=1 ;;
    *) echo "  [FAIL] $name :$(port_of "$name") 未就绪（等了 ${HEALTH_TIMEOUT}s）"
       BAD="$BAD $name"; FAILED=1 ;;
  esac
done

if [ -n "$BAD" ]; then
  for name in $BAD; do
    log="/tmp/run-$(jar_name_of "$name").log"
    echo
    echo "---- $name 日志尾部（${log}）----"
    if [ -s "$log" ]; then
      tail -n 20 "$log"
    else
      echo "（日志为空：进程可能起来就退出了，用 scripts/start-all.sh 重跑并观察）"
    fi
  done
  echo
  echo "有服务未通过健康检查：$BAD"
  exit 1
fi

echo
echo "全部就绪。网关 http://127.0.0.1:$GATEWAY_PORT ，冒烟：python3 scripts/smoke.py"
case " $STARTED " in
  *" order "*)
    echo "提示：order 刚启动，它的 Kafka 消费者还要约 20～30 秒完成 rebalance；"
    echo "      这期间的支付成功事件会延迟落地，等半分钟再跑 smoke.py 更稳。" ;;
esac
exit "$FAILED"