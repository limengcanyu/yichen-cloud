#!/usr/bin/env bash
# 告警链路的快验证（约 20 秒）：规则表达式 + 路由配置。
#
# 完整链路（停服务 → Prometheus 规则命中 → Alertmanager 分组 → webhook）要 3~4 分钟：
# scrape_interval 15s + for 1m + group_wait 10s，全是生产配置，为 CI 改短就没意义了。
# 那部分留在 verify-alert.sh 本地跑。这里只验两件最容易坏、又最快能查出来的事：
#
#   1. 规则表达式对不对 —— promtool 用模拟序列跑单元测试，秒级；
#   2. 路由能不能把告警送到接收端 —— 直接调 Alertmanager API 塞一条，不用等 scrape。
#
# 这两段能覆盖的失效：指标名/label 名改错、阈值符号写反、receiver 地址写错、
# webhook_configs 配漏。覆盖不到的：Prometheus 抓不到目标（那是 verify-alert.sh 和监控覆盖的事）。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROM="${PROM:-http://127.0.0.1:9090}"
AM="${AM:-http://127.0.0.1:9093}"
SINK_PORT="${SINK_PORT:-9099}"
OUT="${OUT:-/tmp/yichen-alerts.jsonl}"
PROM_CONTAINER="${PROM_CONTAINER:-yichen-cloud-prometheus-1}"
PROBE_NAME="YichenRouteProbe"
# 收到的载荷里应该写着这个 receiver。deploy/alertmanager/alertmanager.yml 里 route.receiver
# 指向谁，这里就得是谁——换了名字却没人改这里，说明断言该红了
RECEIVER="${RECEIVER:-local-sink}"
RULES="${RULES:-$ROOT/deploy/prometheus/rules.yml}"
INTERNAL_KEY="${INTERNAL_KEY:-yichen-internal-dev-key}"
ADAPTER_PORT="${ADAPTER_PORT:-9100}"
ADAPTER_LOG="${ADAPTER_LOG:-/tmp/yichen-adapter.log}"
BOT_PROBE="YichenBotProbe"
# 截断探针：两条同组告警 + 临时 max_alerts: 1，验 AM 自己在载荷里写的 truncatedAlerts
TRUNC_PROBE="YichenTruncProbe"
TRUNC_INSTANCE="trunc-$(date +%s)-$$:0"
AM_CONF="${AM_CONF:-$ROOT/deploy/alertmanager/alertmanager.yml}"
AM_CONF_BAK="/tmp/yichen-am-maxalerts.bak.yml"
# 分页探针：同一条规则在两个服务上响，AM 拆两页，验适配器两页的标题能不能各自对上谁
PAGE_PROBE="YichenPageProbe"
# 每次用不同的 instance：Alertmanager 按 fingerprint（labels 全集）去重，
# 同一个指纹在 repeat_interval（1h）内只会推一次，复用 instance 会以为"路由坏了"
PROBE_INSTANCE="probe-$(date +%s)-$$:0"
ROUTE_TIMEOUT="${ROUTE_TIMEOUT:-50}"
# 解除之后那条 resolved 推送：AM 要等 group_interval（本地 30s）才发，留足余量
RESOLVED_TIMEOUT="${RESOLVED_TIMEOUT:-90}"

pass=0
fail=0
ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; pass=$((pass + 1)); }
bad() {
  printf '  \033[31m✗\033[0m %s\n' "$1"
  # 失败原因同时发成 GitHub annotation：步骤日志要 admin 权限才拉得到，
  # annotation 可以从 check-runs API 直接读，排查时不用再翻网页
  if [ -n "${GITHUB_ACTIONS:-}" ]; then
    echo "::error::$(printf '%s' "$1" | head -c 400 | tr '\n' ' ')"
  fi
  fail=$((fail + 1))
}
info() { printf '  · %s\n' "$1"; }

SINK_PID=""
cleanup() {
  # 探针告警必须解除，否则 Alertmanager 会按 repeat_interval 每小时重推一次
  curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"$PROBE_NAME\",\"instance\":\"$PROBE_INSTANCE\",\"severity\":\"info\"},\"endsAt\":\"2020-01-01T00:00:00Z\"}]" || true
  curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"$BOT_PROBE\",\"instance\":\"$BOT_INSTANCE\",\"bot\":\"true\",\"severity\":\"info\"},\"endsAt\":\"2020-01-01T00:00:00Z\"}]" || true
  curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"$TRUNC_PROBE\",\"application\":\"yichen-order-service\",\"instance\":\"$TRUNC_INSTANCE\",\"bot\":\"true\",\"pod\":\"probe-a\",\"severity\":\"warning\"},\"endsAt\":\"2020-01-01T00:00:00Z\"},{\"labels\":{\"alertname\":\"$TRUNC_PROBE\",\"application\":\"yichen-order-service\",\"instance\":\"$TRUNC_INSTANCE\",\"bot\":\"true\",\"pod\":\"probe-b\",\"severity\":\"warning\"},\"endsAt\":\"2020-01-01T00:00:00Z\"}]" || true
  # 分页探针有两条（两个 instance），解除要按 AM 里实际挂着的 labels 逐条来
  curl -s -m 5 "$AM/api/v2/alerts" | AMURL="$AM" NAME="$PAGE_PROBE" python3 -c '
import json, os, sys, urllib.request
am, name = os.environ["AMURL"], os.environ["NAME"]
try:
    alerts = json.load(sys.stdin)
except Exception:
    sys.exit(0)
mine = [a for a in alerts if (a.get("labels") or {}).get("alertname") == name]
if not mine:
    sys.exit(0)
body = json.dumps([{"labels": a["labels"], "endsAt": "2020-01-01T00:00:00Z"} for a in mine]).encode()
req = urllib.request.Request(am + "/api/v2/alerts", data=body, method="POST")
req.add_header("Content-Type", "application/json")
try:
    urllib.request.urlopen(req, timeout=5).read()
except Exception:
    pass
' 2>/dev/null || true
  if [ -n "$ADAPTER_PID" ]; then
    kill "$ADAPTER_PID" 2>/dev/null || true
    sleep 0.5
    kill -9 "$ADAPTER_PID" 2>/dev/null || true
  fi
  # 第 6 节会临时给 group-bot 加 max_alerts，中途失败也必须还原：
  # 留着的后果不是"多一条配置"，而是群里每一次都只发 1 条、其余静默
  if [ -f "$AM_CONF_BAK" ]; then
    cp "$AM_CONF_BAK" "$AM_CONF"
    rm -f "$AM_CONF_BAK"
    curl -s -o /dev/null -X POST "$AM/-/reload" || true
    printf '  · 已还原 Alertmanager 配置（%s）并热加载\n' "$AM_CONF"
  fi
  if [ -n "$SINK_PID" ]; then
    # TERM 对小脚本不一定生效（实测 kill 之后端口还占着，下一次跑就变成"复用"），直接 KILL
    kill "$SINK_PID" 2>/dev/null || true
    sleep 0.5
    kill -9 "$SINK_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# 探针（YichenRouteProbe）不带 endsAt 时，AM 会自己给它补一个 endsAt = now + resolve_timeout。
# 本地实测（resolve_timeout: 1m）：塞入后约 60 秒从 /api/v2/alerts 里消失，
# 这 1 分钟里接收端会额外收到一条 status=resolved 的推送（send_resolved: true）。
# 生产上 resolve_timeout 常配 5m，窗口更长。所以"解除"要和"塞入"一样算一次断言：
# 请求发了不等于 AM 认了，而残留的探针会让下一次跑的前置检查看到"上次没清"。
count_by_name() {
  curl -s -m 3 "$AM/api/v2/alerts" | python3 -c '
import json, sys
name = sys.argv[1]
try:
    alerts = json.load(sys.stdin)
except Exception:
    print("?")
    raise SystemExit(0)
print(sum(1 for a in alerts if (a.get("labels") or {}).get("alertname") == name))
' "$1" 2>/dev/null || echo "?"
}
count_probes() { count_by_name "$PROBE_NAME"; }

resolve_probes() {
  curl -s -m 5 "$AM/api/v2/alerts" | PROBE="$PROBE_NAME" AMURL="$AM" python3 -c '
import json, os, sys, urllib.request
name, am = os.environ["PROBE"], os.environ["AMURL"]
try:
    alerts = json.load(sys.stdin)
except Exception:
    sys.exit(0)
targets = [a for a in alerts if (a.get("labels") or {}).get("alertname") == name]
if not targets:
    sys.exit(0)
body = json.dumps([{"labels": a["labels"], "endsAt": "2020-01-01T00:00:00Z"} for a in targets]).encode()
req = urllib.request.Request(am + "/api/v2/alerts", data=body, method="POST")
req.add_header("Content-Type", "application/json")
try:
    urllib.request.urlopen(req, timeout=5).read()
    print(len(targets))
except Exception as exc:
    print("resolve failed: %s" % exc, file=sys.stderr)
' 2>/dev/null || true
}

echo "== 0. 前置检查 =="
code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$PROM/-/ready")
[ "$code" = "200" ] && ok "Prometheus 就绪" || { bad "Prometheus 不可达（$PROM）"; exit 1; }
code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$AM/-/ready")
[ "$code" = "200" ] && ok "Alertmanager 就绪" || { bad "Alertmanager 不可达（$AM）"; exit 1; }

stale=$(count_probes)
if [ "$stale" != "0" ]; then
  # 上一次跑没收尾（Ctrl-C、超时被杀、CI 取消）会留下这个，1h 内每小时重推一次
  info "Alertmanager 里还挂着 ${stale} 条上次的 ${PROBE_NAME}（上次没收尾），先清掉"
  resolve_probes >/dev/null
fi

echo
echo "== 1. 规则表达式（promtool 单元测试，模拟序列） =="
if ! docker ps --format '{{.Names}}' | grep -qx "$PROM_CONTAINER"; then
  bad "找不到容器 $PROM_CONTAINER，promtool 只能从它里面借"
  echo
  echo "结果：$pass 通过，$fail 失败"
  exit 1
fi

docker cp "$ROOT/deploy/prometheus/rules.yml" "$PROM_CONTAINER:/tmp/rules.yml" >/dev/null
docker cp "$ROOT/deploy/prometheus/rules_test.yml" "$PROM_CONTAINER:/tmp/rules_test.yml" >/dev/null
# 容器内进程是 nobody，docker cp 过去的文件默认 root:root 600，要 -u 0 才读得了
# 数字要现数：这句话从"5 条规则"一直留到规则涨到 18 条都没人改，说的和做的不再是一回事
RULE_COUNT=$(grep -c '^      - alert:' "$ROOT/deploy/prometheus/rules.yml")
# 用例组按 alert_rule_test 块数：注释里的编号历史上有跳号（1,2,3,4,8…），按编号数会数错
CASE_COUNT=$(grep -c '^    alert_rule_test:' "$ROOT/deploy/prometheus/rules_test.yml")
if docker exec -u 0 "$PROM_CONTAINER" /bin/promtool test rules /tmp/rules_test.yml >/tmp/yichen-promtool.log 2>&1; then
  ok "$RULE_COUNT 条规则、$CASE_COUNT 组用例按预期触发/不触发（含反向断言：正常时不报警）"
else
  bad "promtool 测试失败：$(head -c 300 /tmp/yichen-promtool.log | tr '\n' ' ')"
  sed 's/^/    /' /tmp/yichen-promtool.log | head -30
fi

# promtool 只验"触没触发"，不验"触发之后带什么标签"。
# 分组是 [alertname, application, instance]，缺 application 的告警会被塞进 application="" 那
# 一页：两个服务的同类告警合成一条，谁慢、谁积压，全糊在一起。
lint=$(RULESFILE="$RULES" python3 -c '
import os, re, sys
import yaml

path = os.environ["RULESFILE"]
try:
    doc = yaml.safe_load(open(path, encoding="utf-8"))
except OSError as exc:
    print("读不到 %s：%s" % (path, exc))
    raise SystemExit(0)
bad = []
for group in doc.get("groups") or []:
    for rule in group.get("rules") or []:
        name = rule.get("alert")
        if not name:
            continue
        # labels 里显式写了 application，同样满足分组要求（不是所有规则都靠聚合函数带标签）
        if (rule.get("labels") or {}).get("application"):
            continue
        expr = " ".join(str(rule.get("expr", "")).split())
        # 不能只认 "by (application"：`by (le, application, uri)` 这种排在后面的也是对的。
        # 第一版就是这么写的，改好的规则照样被它判红——判据要按"标签列表里有没有
        # application"来判，不是按字符串长得像不像。
        by_groups = re.findall(r"by\s*\(([^)]*)\)", expr)
        if any("application" in [t.strip() for t in g.split(",")] for g in by_groups):
            continue
        # 用 `label_replace` 把 application 补出来的，同样满足要求——它在字符串里有
        # `"application"`，但既不长得像 `by (application)`、也不以 `up{` 开头，
        # 第一版判据两条都不命中，给 YichenServiceDown 补完标签反而被这条守护判红
        if "\x22application\x22" in expr:
            continue
        # 唯一允许不带 application 的：按 instance 抓 up==0 的，它自带 instance
        if expr.startswith("up{") and "instance" not in expr:
            continue
        bad.append("%s：%s" % (name, expr[:70]))
if bad:
    print("；".join(bad))
else:
    print("")
' 2>&1)
if [ -z "$lint" ]; then
  ok "每条规则都带 application 标签（否则会挤进 application=\"\" 那一页）"
else
  bad "这些规则的表达式丢了 application：${lint}"
fi

echo
echo "== 2. 路由：Alertmanager → webhook 接收端 =="
# 起了不等于起来了：端口被别人占着时，nohup 那个子进程会在 bind 时立刻死掉，
# 而 curl 照样拿到 200（是上一个进程答的）。所以判据只有一个——端口上答话的 pid 是不是刚起的。
start_sink() {
  # 清空要看结果：路径写不进去时别让 bash 在这里先喊一嗓子，交给接收端报告原因
  # 注意顺序：2>/dev/null 要写在 > "$OUT" 前面，否则 bash 报的是重定向本身失败、还没轮到重定向 stderr
  : 2>/dev/null > "$OUT" || true
  nohup python3 "$ROOT/scripts/alert-sink.py" --port "$SINK_PORT" --out "$OUT" \
    >/tmp/yichen-alert-route-sink.log 2>&1 &
  SINK_PID=$!
  local got=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.5
    got=$(curl -s -m 1 "http://127.0.0.1:$SINK_PORT" \
      | python3 -c 'import sys,json;print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)
    if [ "$got" = "$SINK_PID" ]; then
      ok "已启动接收端（pid ${SINK_PID}，写 ${OUT}）"
      return 0
    fi
  done
  bad "接收端没起来：起的 pid=${SINK_PID}，端口 ${SINK_PORT} 上答话的是 ${got:-（无人应答）}"
  info "日志尾行：$(tail -1 /tmp/yichen-alert-route-sink.log 2>/dev/null | head -c 200)"
  return 1
}
# 9099 上可能残留着上一次跑留下的实例，写的是别的文件。复用它会让断言看错地方，
# 所以先问它写哪儿：不一致就报出来，别硬杀（本机杀进程可能被系统权限挡住，
# 而 CI 是干净环境，不会走到这个分支）。
existing=$(curl -s -m 2 "http://127.0.0.1:$SINK_PORT" || true)
if [ -n "$existing" ]; then
  ex_out=$(printf '%s' "$existing" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("out",""))' 2>/dev/null || true)
  ex_pid=$(printf '%s' "$existing" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)
  if [ "$ex_out" = "$OUT" ]; then
    # 复用它会让通过数少一项（本次没启动、也没走启动那条断言），而且它不会在本次退出时被清掉。
    # 只在确认是 alert-sink.py 时才接管，别误杀别人的进程。
    if ps -p "$ex_pid" -o command= 2>/dev/null | grep -q "alert-sink.py"; then
      kill -9 "$ex_pid" 2>/dev/null || true
      sleep 1
      if kill -0 "$ex_pid" 2>/dev/null; then
        bad "接管失败：老接收端（pid ${ex_pid}）还活着，端口没放出来"
        info "这一轮不管后面收到没收到，结果都不可信；先 kill -9 ${ex_pid} 再重跑"
        echo
        echo "结果：$pass 通过，$fail 失败"
        exit 1
      fi
      info "上一个接收端（pid ${ex_pid}）没被清掉，已接管重启"
      start_sink || exit 1
    else
      info "复用已有接收端（pid ${ex_pid}，写 ${OUT}）"
    fi
  else
    bad "端口 ${SINK_PORT} 被另一个接收端占用：pid=${ex_pid} 写的是 ${ex_out}"
    info "它不是本脚本的落盘文件，继续跑会看错地方。先 kill ${ex_pid} 再重试"
    echo
    echo "结果：$pass 通过，$fail 失败"
    exit 1
  fi
else
  start_sink || exit 1
fi

now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[{\"labels\":{\"alertname\":\"$PROBE_NAME\",\"instance\":\"$PROBE_INSTANCE\",\"severity\":\"info\"},\"annotations\":{\"summary\":\"路由连通性探针\"},\"startsAt\":\"$now\"}]"
info "已向 Alertmanager 塞入一条 ${PROBE_NAME}，等分组推送（group_wait 10s）"

seen=0
for ((i = 0; i < ROUTE_TIMEOUT; i += 3)); do
  if grep -q "$PROBE_INSTANCE" "$OUT" 2>/dev/null; then
    seen=1
    break
  fi
  sleep 3
done

if [ "$seen" = "1" ]; then
  ok "接收端收到了这条告警（路由 + webhook 地址都通）"

  # 收到不等于收对了：落盘那份载荷得能说明"走的哪条路由、进了哪个组"。
  # 只 grep 一下 instance 的话，route.receiver 指到别的 receiver、group_by 被改坏，
  # 这条断言照样绿——而群消息会从"一次故障一页"退回到各种揉在一起。
  shape=$(OUTFILE="$OUT" PROBE="$PROBE_INSTANCE" NAME="$PROBE_NAME" WANT="$RECEIVER" python3 -c '
import json, os, sys
out, probe = os.environ["OUTFILE"], os.environ["PROBE"]
name, want = os.environ["NAME"], os.environ["WANT"]
record = None
try:
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            alerts = item.get("payload", {}).get("alerts") or []
            if any((a.get("labels") or {}).get("instance") == probe for a in alerts):
                record = item
except OSError as exc:
    print("读不到落盘文件：%s" % exc)
    raise SystemExit(0)
if record is None:
    print("落盘文件里找不到带 instance=%s 的记录" % probe)
    raise SystemExit(0)
payload = record["payload"]
problems = []
if payload.get("receiver") != want:
    problems.append("receiver=%r，route.receiver 应该是 %r" % (payload.get("receiver"), want))
label = payload.get("groupLabels") or {}
if label.get("alertname") != name:
    problems.append("groupLabels.alertname=%r" % label.get("alertname"))
if label.get("instance") != probe:
    problems.append("groupLabels.instance 不是本次探针（group_by 里丢键了？）")
# groupKey 的真实形态是 `{}:{alertname="X", instance="Y"}`：前半段是路由匹配器的哈希，
# receiver 不在里面（它是独立字段）。第一版把 receiver 也塞进这个判据，健康的配置照样红。
key = payload.get("groupKey") or ""
for pair in ("alertname=\"%s\"" % name, "instance=\"%s\"" % probe):
    if pair not in key:
        problems.append("groupKey 里缺 %s（group_by 与 groupLabels 对不上）" % pair)
mine = [a for a in payload["alerts"] if (a.get("labels") or {}).get("instance") == probe]
if not mine:
    problems.append("alerts 里没有本次探针")
elif mine[0].get("status") != "firing":
    problems.append("探针的 status=%r，应该是 firing" % mine[0].get("status"))
print("；".join(problems) if problems else "")
' 2>&1)
  if [ -z "$shape" ]; then
    ok "载荷形态对得上（receiver=${RECEIVER}、按 instance 分组、status=firing）"
  else
    bad "载荷形态不对：${shape}"
  fi
else
  bad "等了 ${ROUTE_TIMEOUT}s 没收到，检查 deploy/alertmanager/alertmanager.yml 的 receiver 地址"
  info "Alertmanager 当前告警：$(curl -s "$AM/api/v2/alerts" | head -c 200)"
fi

echo
echo "== 3. 真实规则：一条告警带 application 时，两个服务应该是两页 =="
# 上面那两节塞的都是自造探针（Probe 只有 instance）。可线上真正会响的 18 条规则走的是
# sum by (application)，它们到 AM 手里到底按什么分页，一直没人验过。
REAL_RULE="${REAL_RULE:-YichenJvmHeapHigh}"
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[{\"labels\":{\"alertname\":\"$REAL_RULE\",\"application\":\"order-service\",\"severity\":\"warning\"},\"annotations\":{\"summary\":\"分组形态检查\"},\"startsAt\":\"$now\"},{\"labels\":{\"alertname\":\"$REAL_RULE\",\"application\":\"payment-service\",\"severity\":\"warning\"},\"annotations\":{\"summary\":\"分组形态检查\"},\"startsAt\":\"$now\"}]"
info "已塞入两条同名 ${REAL_RULE}（order-service / payment-service），等 group_wait 10s 分两页推"

pages=0
for ((i = 0; i < ROUTE_TIMEOUT; i += 3)); do
  pages=$(OUTFILE="$OUT" NAME="$REAL_RULE" python3 -c '
import json, os
out, name = os.environ["OUTFILE"], os.environ["NAME"]
groups = set()
try:
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = item.get("payload") or {}
            for alert in payload.get("alerts") or []:
                labels = alert.get("labels") or {}
                if labels.get("alertname") == name and alert.get("status") == "firing":
                    groups.add(payload.get("groupKey") or "")
except OSError:
    pass
print(len(groups))
' 2>/dev/null || echo 0)
  [ "$pages" -ge 2 ] 2>/dev/null && break
  sleep 3
done

report=$(OUTFILE="$OUT" NAME="$REAL_RULE" WANT="$RECEIVER" python3 -c '
import json, os
out, name, want = os.environ["OUTFILE"], os.environ["NAME"], os.environ["WANT"]
apps, keys, problems = {}, set(), []
try:
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = item.get("payload") or {}
            mine = [a for a in (payload.get("alerts") or [])
                    if (a.get("labels") or {}).get("alertname") == name and a.get("status") == "firing"]
            if not mine:
                continue
            if payload.get("receiver") != want:
                problems.append("receiver=%r" % payload.get("receiver"))
            keys.add(payload.get("groupKey") or "")
            app = (payload.get("groupLabels") or {}).get("application")
            apps.setdefault(app, 0)
            apps[app] += len(mine)
            if len(mine) != 1:
                problems.append("一页里挤了 %d 条 %s（application=%r）" % (len(mine), name, app))
except OSError as exc:
    print("读不到落盘文件：%s" % exc)
    raise SystemExit(0)
if set(apps) != {"order-service", "payment-service"}:
    problems.append("分页里的 application=%r，期望两个服务各一页" % sorted(apps))
if len(keys) != 2:
    problems.append("groupKey 只有 %d 个不同值" % len(keys))
print("；".join(problems) if problems else "")
' 2>&1)
if [ -z "$report" ]; then
  ok "${REAL_RULE} 按 application 分成两页（groupKey 不同、每页一条、receiver=${RECEIVER}）"
else
  bad "真实规则的分页不对：${report}"
fi

# 自造的这两条不能留在 AM 里：它们跟真规则同名，留一天就污染一天
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[{\"labels\":{\"alertname\":\"$REAL_RULE\",\"application\":\"order-service\",\"severity\":\"warning\"},\"endsAt\":\"2020-01-01T00:00:00Z\"},{\"labels\":{\"alertname\":\"$REAL_RULE\",\"application\":\"payment-service\",\"severity\":\"warning\"},\"endsAt\":\"2020-01-01T00:00:00Z\"}]"
left=$(count_by_name "$REAL_RULE")
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ "$left" = "0" ] && break
  sleep 1
  left=$(count_by_name "$REAL_RULE")
done
if [ "$left" = "0" ]; then
  ok "两条自造的 ${REAL_RULE} 已解除，没留在 Alertmanager 里"
else
  bad "还有 ${left} 条自造的 ${REAL_RULE} 没清掉——它和真规则同名，会干扰真实告警"
fi

echo
echo "== 4. 告警文案里写给运维的入口，得真的能打开 =="
# 注解里那些 "人工入口：GET /internal/..." 是事故当下的唯一线索。
# 路径改了名、接口挪到别的服务、鉴权把整个 /internal 挡掉——配置看着都对，
# 只有真打一次才知道打不开。POST 的入口不能真打（会改数据），用 OPTIONS 验路由存在，
# 再验一次"不带内部凭证必须 401"，证明它没裸奔。
entries=$(RULESFILE="$RULES" python3 -c '
import os, re
import yaml

doc = yaml.safe_load(open(os.environ["RULESFILE"], encoding="utf-8"))
seen = []
for group in doc.get("groups") or []:
    for rule in group.get("rules") or []:
        for text in (rule.get("annotations") or {}).values():
            for m in re.finditer(r"\b(GET|POST)\s+(/internal/[^\s、，,。）)\"”]+)", str(text)):
                key = (m.group(1), m.group(2))
                if key not in seen:
                    seen.append(key)
for method, path in seen:
    print(method, path)
' 2>&1)
if [ -z "$entries" ]; then
  bad "从规则注解里没抽到任何 /internal 入口，抽取逻辑自己坏了"
else
  entry_bad=""
  while read -r method path; do
    [ -z "$method" ] && continue
    real=${path//\{orderNo\}/probe}
    hit=""
    if [ "$method" = "GET" ]; then
      for port in 8204 8205 8203 8202 8201; do
        code=$(curl -s -m 5 -o /tmp/yichen-runbook.json -w '%{http_code}' \
          -H "X-Internal-Key: $INTERNAL_KEY" "http://127.0.0.1:$port$real" 2>/dev/null || echo 000)
        if [ "$code" = "200" ] && grep -q '"code":200' /tmp/yichen-runbook.json 2>/dev/null; then
          hit="$port"
          break
        fi
      done
      if [ -n "$hit" ]; then
        info "$method $real → :$hit 200"
      else
        entry_bad="${entry_bad}${method} ${real} 在 5 个服务端口上都打不开；"
      fi
    else
      for port in 8204 8205 8203 8202 8201; do
        allow=$(curl -s -m 5 -o /dev/null -D - -X OPTIONS \
          -H "X-Internal-Key: $INTERNAL_KEY" "http://127.0.0.1:$port$real" 2>/dev/null | tr -d '\r' | grep -i '^allow:' || true)
        case "$allow" in
          *POST*) hit="$port"
                  break ;;
        esac
      done
      if [ -z "$hit" ]; then
        entry_bad="${entry_bad}${method} ${real} 没有任何服务提供这个路由；"
        continue
      fi
      unauth=$(curl -s -m 5 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' \
        "http://127.0.0.1:$hit$real" 2>/dev/null || echo 000)
      case "$unauth" in
        401|403) info "$method $real → :$hit 路由在（OPTIONS Allow: POST），不带凭证 ${unauth}" ;;
        *) entry_bad="${entry_bad}${method} ${real} 不带内部凭证居然回了 ${unauth}；" ;;
      esac
    fi
  done <<< "$entries"
  if [ -z "$entry_bad" ]; then
    ok "注解里提到的 $(echo "$entries" | grep -c .) 个运维入口都打得开（GET 真打、POST 验路由与鉴权）"
  else
    bad "告警指向的入口打不开：${entry_bad}"
  fi
fi

echo
echo "== 5. 适配器吃的是不是 Alertmanager 真推过来的那份载荷 =="
# verify-alert-forward.py 用假机器人喂手写的 JSON，验的是"翻译逻辑"。
# 可真到了线上，适配器手里那份 JSON 是 AM 自己序列化的——字段名、空值、截断字段
# 都可能不一样。这里让 AM 真推一条过来（route 里 bot="true" 的 continue 分支）。
start_adapter() {
  local busy
  busy=$(lsof -nP -iTCP:"$ADAPTER_PORT" -sTCP:LISTEN -t 2>/dev/null || true)
  [ -n "$busy" ] && kill -9 "$busy" 2>/dev/null
  : > "$ADAPTER_LOG" 2>/dev/null || true
  # --dry-run：只翻译不发群，验证的是"能不能读懂 AM 的载荷"，不是再验一遍投递
  nohup python3 "$ROOT/scripts/alert-forward.py" --port "$ADAPTER_PORT" --dry-run --verbose \
    --feishu http://127.0.0.1:9/none >"$ADAPTER_LOG" 2>&1 &
  ADAPTER_PID=$!
  local cur=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.5
    cur=$(lsof -nP -iTCP:"$ADAPTER_PORT" -sTCP:LISTEN -t 2>/dev/null || true)
    [ "$cur" = "$ADAPTER_PID" ] && return 0
  done
  return 1
}
if start_adapter; then
  BOT_INSTANCE="bot-$(date +%s)-$$:0"
  info "适配器已起来（pid ${ADAPTER_PID}，:${ADAPTER_PORT}，--dry-run 只翻译）"
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"$BOT_PROBE\",\"instance\":\"$BOT_INSTANCE\",\"bot\":\"true\",\"severity\":\"info\"},\"annotations\":{\"summary\":\"适配器载荷检查\"},\"startsAt\":\"$now\"}]"
  got=0
  for ((i = 0; i < ROUTE_TIMEOUT; i += 2)); do
    if grep -q "$BOT_INSTANCE" "$ADAPTER_LOG" 2>/dev/null; then
      got=1
      break
    fi
    sleep 2
  done
  if [ "$got" = "1" ] && grep -q '收到 firing 1 条' "$ADAPTER_LOG" 2>/dev/null \
    && grep -q '适配器载荷检查' "$ADAPTER_LOG" 2>/dev/null \
    && grep -q '已投递 feishu' "$ADAPTER_LOG" 2>/dev/null; then
    ok "适配器读懂了 AM 真推的载荷（收到 firing 1 条 · 正文含 summary · 已翻译并投递 feishu）"
  else
    bad "适配器没吃到或没读懂 AM 的载荷（日志尾 3 行：$(tail -3 "$ADAPTER_LOG" 2>/dev/null | tr '\n' ' ' | head -c 240)）"
  fi
  # continue: true 的意义就在这里：同一条告警，本地 sink 也得收到一份。
  # 父路由的 group_wait 是 10s，比分支那 5s 晚——不等着测就是自己写出的假红
  sink_got=0
  for ((i = 0; i < ROUTE_TIMEOUT; i += 2)); do
    if grep -q "$BOT_INSTANCE" "$OUT" 2>/dev/null; then
      sink_got=1
      break
    fi
    sleep 2
  done
  if [ "$sink_got" = "1" ]; then
    ok "continue 生效：同一条告警本地接收端也收到了（两个 receiver 各一份）"
  else
    bad "本地接收端没收到带 bot=\"true\" 的告警——路由写成 continue: false 了？"
  fi
  # 解除要发出去、还要被两个 receiver 各收一份，AM 才肯把它摘掉——下面的第 6 节
  # 反正要等 ~30s 的 resolved 通知，那时候再来核对它真的没了，不额外花时间。
  curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"$BOT_PROBE\",\"instance\":\"$BOT_INSTANCE\",\"bot\":\"true\",\"severity\":\"info\"},\"endsAt\":\"2020-01-01T00:00:00Z\"}]"
  info "已解除 ${BOT_PROBE}，留到第 6 节一起核对它真的被摘掉"
else
  bad "适配器没起来（:${ADAPTER_PORT} 上答话的 pid 不是刚起的 ${ADAPTER_PID}）"
  info "日志尾行：$(tail -1 "$ADAPTER_LOG" 2>/dev/null | head -c 200)"
fi

echo
echo "== 6. 一页被 max_alerts 截掉一半时，群文案里得说清少了多少 =="
# 适配器的 truncated_count() 读的是载荷里的 truncatedAlerts。这个字段到今天为止只在
# verify-alert-forward.py 的手写 JSON 里出现过——真实 AM 写成什么、放在哪一层、是整数
# 还是字符串，没人验过。字段名一旦读错，它静默返回 0：群里照常收到一页，被截掉的那
# 几条谁也不提，而值班的人以为"一页就这些"。
#
# 做法：临时给 group-bot 的 webhook 加 max_alerts: 1，塞两条分组键相同、pod 不同的告警
# （pod 只影响 fingerprint，不影响分组），AM 就会把两条压成一页、只带 1 条、其余计数。
cp "$AM_CONF" "$AM_CONF_BAK"
AM_CONF="$AM_CONF" python3 - <<'AMCONF'
import os
p = os.environ["AM_CONF"]
s = open(p, encoding="utf-8").read()
old = "      - url: http://host.docker.internal:9100/alert\n        send_resolved: true\n"
if old not in s:
    raise SystemExit("group-bot 的 webhook 段没找到，max_alerts 加不上去")
open(p, "w", encoding="utf-8").write(s.replace(old, old + "        max_alerts: 1\n", 1))
AMCONF
curl -s -o /dev/null -X POST "$AM/-/reload"
loaded=""
for _ in $(seq 1 15); do
  loaded=$(curl -s -m 3 "$AM/api/v2/status" | grep -c "max_alerts: 1" || true)
  [ "$loaded" != "0" ] && break
  sleep 1
done
if [ "$loaded" != "0" ]; then
  info "已临时给 group-bot 加上 max_alerts: 1 并热加载"
else
  bad "max_alerts: 1 没热加载进去，这一节验不了（看 api/v2/status 的 config.original）"
fi

trunc_alert() {
  printf '{"labels":{"alertname":"%s","application":"yichen-order-service","instance":"%s","bot":"true","pod":"%s","severity":"warning"},"annotations":{"summary":"截断探针-%s-%s"}}' \
    "$TRUNC_PROBE" "$TRUNC_INSTANCE" "$1" "$1" "$TRUNC_INSTANCE"
}
trunc_resolve() {
  printf '{"labels":{"alertname":"%s","application":"yichen-order-service","instance":"%s","bot":"true","pod":"%s","severity":"warning"},"endsAt":"2020-01-01T00:00:00Z"}' \
    "$TRUNC_PROBE" "$TRUNC_INSTANCE" "$1"
}
t_trunc=$(date +%s)
# 不能用 `: > "$ADAPTER_LOG"` 清空：适配器是用 `>` 起的，fd 的写偏移还停在老位置，
# 截断之后它继续往老偏移写，文件前面全是 NUL，grep 会当成二进制、一条都匹配不到。
# 记下当前字节数，只在"这之后新增的部分"里找。
LOG_MARK=$(wc -c < "$ADAPTER_LOG" 2>/dev/null | tr -d ' ')
LOG_MARK=${LOG_MARK:-0}
adapter_since() { tail -c +$((LOG_MARK + 1)) "$ADAPTER_LOG" 2>/dev/null; }
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[$(trunc_alert probe-a),$(trunc_alert probe-b)]"
info "已塞入两条同组 ${TRUNC_PROBE}（pod=probe-a/probe-b），等 group_wait 5s + 截断后推送"

seen=""
for _ in $(seq 1 30); do
  # 必须限定 firing：上一轮遗留的 resolved 通知同样带"被 Alertmanager 截断"这几个字
  seen=$(adapter_since | grep -c "收到 firing 1 条（另有 1 条被 Alertmanager 截断）" || true)
  [ "$seen" != "0" ] && break
  sleep 1
done
if [ "$seen" != "0" ]; then
  line=$(adapter_since | grep "收到 firing 1 条（另有 1 条被 Alertmanager 截断）" | tail -1)
  ok "适配器读到了真实的 truncatedAlerts（$(($(date +%s) - t_trunc))s：${line#*收到 }）"
else
  bad "适配器没读到 truncatedAlerts——真实 AM 把它写在这个字段里，读不到就等于群里永久少报"
fi

if adapter_since | grep -q "共 1 条（另有 1 条超出上限未列出）" \
   && adapter_since | grep -q "截断探针-probe-a-${TRUNC_INSTANCE}" \
   && ! adapter_since | grep -q "截断探针-probe-b-${TRUNC_INSTANCE}"; then
  ok "群文案写清了「共 1 条（另有 1 条超出上限未列出）」，被截掉的 probe-b 没混进来"
else
  bad "群文案没对上：要求「共 1 条（另有 1 条超出上限未列出）」且不出现 probe-b，实际 $(adapter_since | grep -c "共 1 条" || true) 处「共 1 条」"
fi

# 这一节改的是正式配置文件，验完立刻还原：留着它 = 以后每页都只发 1 条、其余静默
cp "$AM_CONF_BAK" "$AM_CONF"
rm -f "$AM_CONF_BAK"
curl -s -o /dev/null -X POST "$AM/-/reload"
left_alerts=""
for _ in $(seq 1 15); do
  # 只能比 "max_alerts: 1"：config.original 是重新序列化的，默认值 max_alerts: 0 也会打出来
  left_alerts=$(curl -s -m 3 "$AM/api/v2/status" | grep -c "max_alerts: 1" || true)
  [ "$left_alerts" = "0" ] && break
  sleep 1
done
if [ "$left_alerts" = "0" ]; then
  ok "还原干净：生效配置里只剩默认的 max_alerts: 0（AM 会把默认值也序列化出来）"
else
  bad "改完没还原：生效配置里还留着 max_alerts，以后每页都只发 1 条"
fi
# 解除放在还原之后：resolved 页走同一路由，别让它也吃一次截断
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[$(trunc_resolve probe-a),$(trunc_resolve probe-b)]" || true

echo "== 7. 同一次故障拆成两页时，两条消息各自标明自己是哪一页 =="
# 分组键是 [alertname, application, instance]，同一条规则在两个服务上响，AM 会拆成两页。
# 适配器对每页各发一条消息——但以前两条消息的头行都是`【告警触发】共 1 条`，长得一模一样：
# 值班的人既看不出它们是同一件事的两页，也看不出哪页对应哪个服务，回滚时只能去翻 AM。
PAGE_ORDER_INSTANCE="page-$(date +%s)-$$-order"
PAGE_PAY_INSTANCE="page-$(date +%s)-$$-pay"
page_alert() {
  printf '{"labels":{"alertname":"%s","application":"%s","instance":"%s","bot":"true","severity":"warning"},"annotations":{"summary":"分页探针 %s"}}' \
    "$PAGE_PROBE" "$1" "$2" "$1"
}
page_resolve() {
  printf '{"labels":{"alertname":"%s","application":"%s","instance":"%s","bot":"true","severity":"warning"},"endsAt":"2020-01-01T00:00:00Z"}' \
    "$PAGE_PROBE" "$1" "$2"
}
PAGE_MARK=$(wc -c < "$ADAPTER_LOG" 2>/dev/null | tr -d ' ')
PAGE_MARK=${PAGE_MARK:-0}
page_since() { tail -c +$((PAGE_MARK + 1)) "$ADAPTER_LOG" 2>/dev/null; }

t_page=$(date +%s)
curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[$(page_alert yichen-order-service "$PAGE_ORDER_INSTANCE"),$(page_alert yichen-payment-service "$PAGE_PAY_INSTANCE")]"
info "已塞入两条 ${PAGE_PROBE}（order / payment 各一条，分组键不同 → 两页）"

pages=""
for _ in $(seq 1 30); do
  pages=$(page_since | grep -c "收到 firing 1 条") || true
  [ "${pages:-0}" -ge 2 ] && break
  sleep 1
done
if [ "${pages:-0}" -eq 2 ]; then
  ok "两页各发了一条（${pages} 次 firing，每次 1 条，$(($(date +%s) - t_page))s；没被合成一条、也没丢一页）"
else
  bad "应该收到 2 次 firing、每次 1 条，实际 ${pages:-0} 次——AM 拆成两页了，适配器这边却没各发一条"
fi

# 每页的头行必须只带自己的 application：串页比不带更糟，会把值班的人指到另一个服务
order_head=$(page_since | grep "^【告警触发】" | grep "$PAGE_ORDER_INSTANCE" || true)
pay_head=$(page_since | grep "^【告警触发】" | grep "$PAGE_PAY_INSTANCE" || true)
crossed=$(page_since | grep "^【告警触发】" | grep "$PAGE_ORDER_INSTANCE" | grep -c "yichen-payment-service" || true)
report=""
[ -z "$order_head" ] && report="${report}没有一条头行指向 order 那页的 instance；"
[ -z "$pay_head" ] && report="${report}没有一条头行指向 payment 那页的 instance；"
[ -n "$order_head" ] && [ "$(printf '%s' "$order_head" | grep -c 'application=yichen-order-service' || true)" = "0" ] \
  && report="${report}order 那页的标题里没写 application；"
[ -n "$pay_head" ] && [ "$(printf '%s' "$pay_head" | grep -c 'application=yichen-payment-service' || true)" = "0" ] \
  && report="${report}payment 那页的标题里没写 application；"
[ "${crossed:-0}" != "0" ] && report="${report}order 那页的标题里串进了 payment 的 application；"
if [ -z "$report" ]; then
  ok "每页标题只带自己的 application（order 页：${order_head#【告警触发】}／payment 页：${pay_head#【告警触发】}）"
else
  bad "分页标题不对：${report}"
fi

curl -s -o /dev/null -X POST "$AM/api/v2/alerts" -H 'Content-Type: application/json' \
  -d "[$(page_resolve yichen-order-service "$PAGE_ORDER_INSTANCE"),$(page_resolve yichen-payment-service "$PAGE_PAY_INSTANCE")]" || true

echo "== 8. 收尾：探针不能留在 Alertmanager 里，解除通知也要真的推出去 =="
t_resolve=$(date +%s)
resolve_probes >/dev/null
left=$(count_probes)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ "$left" = "0" ] && break
  sleep 1
  left=$(count_probes)
done
if [ "$left" = "0" ]; then
  ok "探针已解除，Alertmanager 里没有残留"
else
  bad "还有 ${left} 条 ${PROBE_NAME} 没解除（AM 要等 resolve_timeout 到点才清，期间会补推一条 resolved）"
  info "残留的探针：$(curl -s -m 3 "$AM/api/v2/alerts" | head -c 200)"
fi

# 从 AM 里消失 ≠ 群里收到"已恢复"。send_resolved 一旦被改成 false，
# 故障恢复通知就静默消失，而上面那条断言照样绿——所以解除的那条载荷本身得验。
#
# 判据必须"只看本次探针"：第一版是 `grep -q '"status": "resolved"' "$OUT"`，
# 整份文件里出现任何一条 resolved 就算到——第三节那两条自造规则的解除通知正好会撞进来，
# 于是等待提前结束、紧接着的校验又因为"探针没有 resolved"判红，红得莫名其妙。
elapsed=0
while :; do
  report=$(OUTFILE="$OUT" PROBE="$PROBE_INSTANCE" WANT="$RECEIVER" python3 -c '
import json, os
out, probe, want = os.environ["OUTFILE"], os.environ["PROBE"], os.environ["WANT"]
rows = []
try:
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            for alert in (item.get("payload", {}).get("alerts") or []):
                if (alert.get("labels") or {}).get("instance") == probe:
                    rows.append((item["payload"], alert))
except OSError as exc:
    print("读不到落盘文件：%s" % exc)
    raise SystemExit(0)
resolved = [(p, a) for p, a in rows if a.get("status") == "resolved"]
problems = []
if not rows:
    problems.append("落盘里没有本次探针的任何通知")
elif not resolved:
    problems.append("只有 firing（%d 条），没有任何 resolved——send_resolved 被关了？" % len(rows))
else:
    payload, alert = resolved[0]
    if payload.get("receiver") != want:
        problems.append("resolved 的 receiver=%r" % payload.get("receiver"))
    if payload.get("status") != "resolved":
        problems.append("载荷顶层 status=%r，单条 alert 是 resolved、整批却不是" % payload.get("status"))
    ends = alert.get("endsAt") or ""
    if not ends or ends.startswith("0001-01-01"):
        problems.append("resolved 的 endsAt=%r 是空值或零时刻" % ends)
print("；".join(problems) if problems else "")
' 2>&1)
  [ -z "$report" ] && break
  elapsed=$(( $(date +%s) - t_resolve ))
  [ "$elapsed" -ge "$RESOLVED_TIMEOUT" ] && break
  sleep 3
done
if [ -z "$report" ]; then
  ok "解除通知也推到了（status=resolved、endsAt 有值、receiver=${RECEIVER}，${elapsed}s 内）"
else
  bad "解除通知不对：${report}"
fi

# 顺手把第 5 节那条也核掉：它要在两个 receiver 上都发完 resolved 才被摘掉，这时候刚好到点
left=$(count_by_name "$BOT_PROBE")
t_left=$(date +%s)
for _ in $(seq 1 30); do
  [ "$left" = "0" ] && break
  sleep 1
  left=$(count_by_name "$BOT_PROBE")
done
if [ "$left" = "0" ]; then
  ok "${BOT_PROBE} 也已摘掉（含等 resolved 通知的那 $(($(date +%s) - t_left))s）"
else
  bad "还有 ${left} 条 ${BOT_PROBE} 挂在 Alertmanager 里，会按 repeat_interval 重推"
fi

# 恢复页要能看出"响了多久"：解除页和触发页正文原本一模一样，只有标题差两个字，
# 长列表里很容易被当成"又响了"。本轮解除的那几页（bot 路由）走的正是真实 AM 载荷，
# 它们的 endsAt 是真值，正好验持续时长算得出来。
# 「持续：」和标题不在同一行（一条告警占好几行），得按"页"看：
# 从 `【告警恢复】` 那行起、到下一个 `[forward]` 行止，这一块里必须有 `持续：N 秒/分/小时/天`。
# 光有数字不算完：这里算的是 `endsAt - startsAt`，而真实规则的 `startsAt` 是 `for` 满足后才算的，
# 报出来比现场看到的故障短（第一百零九轮实测停机 75 秒、算出 45 秒）。不带口径说明，
# 值班的人只会觉得这个数不对——所以口径那几个字也一起验。
span_line=""
for _ in $(seq 1 20); do
  span_line=$(SPAN_LOG="$ADAPTER_LOG" python3 -c '
import os, re, sys
try:
    lines = open(os.environ["SPAN_LOG"], encoding="utf-8", errors="replace").read().splitlines()
except OSError:
    sys.exit(0)
head, spans, inside = "", [], False
for line in lines:
    if line.startswith("【"):
        head, inside = line, line.startswith("【告警恢复】")
        continue
    if line.startswith("[forward]"):
        inside = False
        continue
    m = re.match(r"^持续：(.+)$", line.strip())
    if inside and m and re.match(r"^\d+ (秒|分|小时|天)", m.group(1)):
        spans.append("{} / {}".format(head, line.strip()))
print(spans[-1] if spans else "")
' 2>/dev/null || true)
  [ -n "$span_line" ] && break
  sleep 1
done
if [ -n "$span_line" ]; then
  # 探针走的是 POST /api/v2/alerts，AM 会把 startsAt 也写成解除的那一刻，所以这里必然是
  # "0 秒"——它验的是"这一行写出来了、格式对"，真实时长（几分钟）由真规则的 backfill 提供，
  # 格式分段由 verify-alert-forward.py 的 O 项覆盖。
  ok "恢复页写出了持续时长（${span_line}）"
else
  bad "恢复页里没有「持续：N 秒/分/小时/天」——值班的人只能自己去减 startsAt 和 endsAt"
fi

if [ -n "$span_line" ] && printf '%s' "$span_line" | grep -q "不含判定等待"; then
  ok "持续时长带了口径说明——不会有人拿它和现场停机时长硬对"
else
  bad "「持续」后面没有「不含判定等待」——这个数比现场看到的故障短，不说清就会被当成算错了"
fi

echo
echo "结果：$pass 通过，$fail 失败"
[ "$fail" -eq 0 ]