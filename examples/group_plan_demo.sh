#!/usr/bin/env bash
# group-plan API 三场景 + 端到端链路演示。
#
# 用法:
#   1) 先启动服务:  docker compose up -d --build   (或 cd app && uvicorn app.main:app --port 8080)
#   2) examples/group_plan_demo.sh [BASE_URL] [OUT_DIR]
#
# 脚本会:
#   - 生成 trap/ok/none/chain 四套夹具（examples/make_demo_scenarios.py）；
#   - 对 trap/ok/none 分别 POST /group-plan 并保存完整响应；
#   - 对 chain 先 POST /convert 实时换算，再把产物 POST /group-plan；
#   - 用 jq 核对三种规定情况的结论并打印摘要。
set -euo pipefail

BASE=${1:-http://localhost:8080}
OUT=${2:-/tmp/group-plan-demo}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

PY=${PYTHON:-python3}
echo "==> 生成演示夹具到 $OUT"
"$PY" -I "$HERE/make_demo_scenarios.py" "$OUT" >/dev/null

echo "==> 等待 $BASE/healthz"
for i in $(seq 1 60); do
  if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then echo "    service up"; break; fi
  sleep 1
  [ "$i" = 60 ] && { echo "service not reachable at $BASE" >&2; exit 1; }
done

post_plan() {
  local name=$1 dir=$2 tar=$3
  local code
  code=$(curl -sS -o "$dir/${name}.response.json" -w '%{http_code}' \
    -F "file=@${tar};type=application/x-tar" \
    -F "uid_map=$(cat "$dir/uid_map.json" 2>/dev/null || cat "$dir/dst_uid_map.json")" \
    -F "gid_map=$(cat "$dir/gid_map.json" 2>/dev/null || cat "$dir/dst_gid_map.json")" \
    -F "spec=$(cat "$dir/spec.json")" \
    "$BASE/group-plan")
  echo "    [$name] HTTP $code -> $dir/${name}.response.json"
  [ "$code" = "200" ] || { echo "    unexpected status; body:" >&2; cat "$dir/${name}.response.json" >&2; return 1; }
}

echo "==> 场景 1/3：trap —— 加组后目录反而不可走（应推荐 [3201]，并报出 3200 降级风险）"
post_plan trap "$OUT/trap" "$OUT/trap/trap.tar"
jq -c '{solvable, group_add, min_new_groups, risks: [.downgrade_risks[] | {group,path,check,from_class,from_bits,to_class,to_bits}]}' \
  "$OUT/trap/trap.response.json"

echo "==> 场景 2/3：ok —— 成功推荐最少新增组（应 [3202,3203]）"
post_plan ok "$OUT/ok" "$OUT/ok/ok.tar"
jq -c '{solvable, group_add, min_new_groups, baseline_unmet: .baseline.unmet_count,
        forbidden_check: ([.recommendation.requirements[] | select(.requirement=="forbidden-write") | .satisfied])}' \
  "$OUT/ok/ok.response.json"

echo "==> 场景 3/3：none —— 无解并列出原配置未满足要求"
post_plan none "$OUT/none" "$OUT/none/none.tar"
jq -c '{solvable, status, group_add,
        original_config_unmet: [.no_solution.original_config_unmet[] | {path, check, cls: .verdict.class, bits: .verdict.bits}],
        blockers: [.no_solution.blockers[] | {path, check, reason_code}]}' \
  "$OUT/none/none.response.json"

echo "==> 链路：chain —— 实时 /convert 后再 /group-plan（应 [3202,3203]）"
CH="$OUT/chain"
conv_code=$(curl -sS -o "$CH/converted.live.tar" -w '%{http_code}' \
  -F "file=@$CH/source.tar;type=application/x-tar" \
  -F "src_uid_map=$(cat "$CH/src_uid_map.json")" \
  -F "src_gid_map=$(cat "$CH/src_gid_map.json")" \
  -F "dst_uid_map=$(cat "$CH/dst_uid_map.json")" \
  -F "dst_gid_map=$(cat "$CH/dst_gid_map.json")" \
  "$BASE/convert")
echo "    [chain/convert] HTTP $conv_code, $(stat -c%s "$CH/converted.live.tar" 2>/dev/null || echo 0) bytes"
[ "$conv_code" = "200" ] || { cat "$CH/converted.live.tar" >&2; exit 1; }
post_plan chain "$CH" "$CH/converted.live.tar"
jq -c '{solvable, group_add, min_new_groups}' "$CH/chain.response.json"

# ---------------------------------------------------------------- 断言
echo "==> 核对预期"
fail=0
check_eq() { # desc actual expected
  if [ "$2" = "$3" ]; then echo "    PASS: $1 = $2"; else echo "    FAIL: $1: got [$2] want [$3]" >&2; fail=1; fi
}
check_eq "trap.group_add" "$(jq -c '.group_add' "$OUT/trap/trap.response.json")" '[3201]'
check_eq "trap.risk_group" "$(jq -r '[.downgrade_risks[].group] | unique | join(",")' "$OUT/trap/trap.response.json")" '3200'
check_eq "ok.group_add" "$(jq -c '.group_add' "$OUT/ok/ok.response.json")" '[3202,3203]'
check_eq "ok.forbidden_holds" "$(jq -c '[.recommendation.requirements[] | select(.requirement=="forbidden-write") | .satisfied]' "$OUT/ok/ok.response.json")" '[true]'
check_eq "none.solvable" "$(jq -r '.solvable' "$OUT/none/none.response.json")" 'false'
check_eq "none.unmet_count" "$(jq -r '.no_solution.original_config_unmet | length' "$OUT/none/none.response.json")" '3'
check_eq "chain.group_add" "$(jq -c '.group_add' "$CH/chain.response.json")" '[3202,3203]'

if [ "$fail" -ne 0 ]; then
  echo "DEMO CHECKS FAILED" >&2
  exit 1
fi
echo "ALL DEMO CHECKS PASSED"
echo "完整响应: $OUT/{trap,ok,none,chain}/*.response.json"
