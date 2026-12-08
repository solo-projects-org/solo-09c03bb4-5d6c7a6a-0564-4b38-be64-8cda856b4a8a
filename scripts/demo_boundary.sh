#!/usr/bin/env bash
# 临界值演示：半径=0.3、星等差阈值=0.3，按 CSV/表单十进制原值判定，
# 恰好达到阈值也算通过；随后演示服务重启后撤回仍按原参数只重算受影响组。
#
# 用法：
#   docker compose up --build -d
#   ./scripts/demo_boundary.sh                 # 默认 http://127.0.0.1:8000
#   ./scripts/demo_boundary.sh http://127.0.0.1:8000
#
# 建议对全新数据库运行（例如先 docker compose down -v 再 up），
# 这样三个临界批的批号依次为 1/2/3、首个分组 id 为 1。
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
cd "$(dirname "$0")/.."

show() {  # 解析 303 跳转里的 msg/err
  python3 -c "import sys, urllib.parse, re
u = urllib.parse.unquote(sys.stdin.read())
m = re.search(r'(msg|err)=([^&]*)', u)
print('  →', m.group(2) if m else u.strip())"
}

location() {  # 打印某次 POST 的 Location（已 URL 解码）
  curl -s -D - -o /dev/null "$@" | grep -i '^location' | sed 's/^[Ll]ocation: //' | tr -d '\r' | python3 -c "import sys,urllib.parse;print(urllib.parse.unquote(sys.stdin.read().strip()))"
}

wait_health() {
  for i in $(seq 1 40); do
    if curl -sf "$BASE/healthz" >/dev/null 2>&1; then echo "  服务已就绪 ($BASE/healthz)"; return 0; fi
    sleep 1
  done
  echo "  ! 服务在 40s 内未就绪" >&2; return 1
}

batch_id_by_name() {  # $1=批次名 -> 从首页表格解析批号
  curl -s "$BASE/" | python3 -c "
import sys, re
name = sys.argv[1]
html = sys.stdin.read()
m = re.search(r'<tr[^>]*>(?:(?!</tr>).)*?' + re.escape(name) + r'(?:(?!</tr>).)*?action=\"/batches/(\d+)/withdraw\"', html, re.S)
print(m.group(1) if m else '')" "$1"
}

wait_health

echo "1) 上传三个临界批（demo/critical_batch1..3.csv）"
echo "   临界一: (100.1,50.0) mag=15.4 PASS；临界二: (100.4,50.0) mag=15.7 PASS；"
echo "   临界三: (100.1,50.2) mag=15.5 PASS。100.1↔100.4 纵距相同、横距恰为 0.3；星等极差恰为 0.3。"
for i in 1 2 3; do
  case $i in 1) cn=一;; 2) cn=二;; 3) cn=三;; esac
  name="临界$cn"
  location -F "name=$name" -F "file=@demo/critical_batch$i.csv" "$BASE/batches" | show
done

echo "2) 网页运行核查：匹配半径 0.3，星等差阈值 0.3（临界相等应通过）"
loc="$(location -X POST -d 'radius=0.3&mag_threshold=0.3' "$BASE/review")"
echo "$loc" | show
echo "$loc" | grep -q '1 个分组，1 个入选' \
  && echo "  ✓ 核查结果符合预期：1 个分组、1 个入选（旧浮点口径下该链会断、极差漏选）" \
  || echo "  ! 未看到预期汇总，请检查上面的跳转消息"

echo "3) 网页核查结果：首页现行名单与 G0001 详情"
curl -s "$BASE/" | grep -o 'G0001[^<]*' | head -3 || true
curl -s "$BASE/groups/1" > /tmp/boundary_group1.html
grep -q '100.4' /tmp/boundary_group1.html && echo "  ✓ 组详情含临界端点 100.4（与 100.1 同组）"
grep -q '15.7' /tmp/boundary_group1.html && echo "  ✓ 组详情含星等 15.7（极差 15.7−15.4=0.3）"
grep -q '原值 0.3' /tmp/boundary_group1.html && echo "  ✓ 页面展示十进制原值参数/极差 0.3"
grep -q 'badge ok">入选' /tmp/boundary_group1.html && echo "  ✓ G0001 标记为入选"

echo "4) 编号发布现行名单 → PUB-0001（1 个候选）"
location -X POST "$BASE/publish" | show
curl -s "$BASE/publications/PUB-0001" | grep -q 'G0001' && echo "  ✓ PUB-0001 快照含 G0001"

echo "5) 模拟服务重启：重启 Docker Compose 服务（若本机有 docker compose）"
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 \
   && [ -f docker-compose.yml ]; then
  docker compose restart web
  wait_health
  echo "  ✓ web 容器已重启，数据库在命名卷中保留；分组参数原值仍在库内"
else
  echo "  - 当前环境无 docker compose 可执行；进程级重启持久化由"
  echo "    tests/test_boundary.py::test_restart_then_withdraw_uses_original_decimal_params 覆盖"
fi

echo "6) 网页撤回「临界三」（批号自动解析）：应只重算 G0001，按原参数 0.3/0.3"
B3_ID="$(batch_id_by_name '临界三')"
B3_ID="${B3_ID:-3}"
echo "   临界三批号 = $B3_ID"
loc="$(location -X POST "$BASE/batches/$B3_ID/withdraw")"
echo "$loc" | show
echo "$loc" | grep -q '已撤回' && echo "  ✓ 撤回成功且与现行名单同事务生效"

echo "7) 撤回后网页核对：100.1↔100.4 仍按原 0.3 参数连上，拆出的新组为 2 批、不再入选"
curl -s "$BASE/" > /tmp/boundary_index_after.html
grep -q '暂无入选候选' /tmp/boundary_index_after.html && echo "  ✓ 现行入选名单已清空（撤回与名单一同生效）"
NEW_GID="$(python3 -c "
import re
html=open('/tmp/boundary_index_after.html',encoding='utf-8').read()
m=re.search(r'G0002</td>.*?href=\"/groups/(\d+)\"', html, re.S)
print(m.group(1) if m else '')")"
if [ -n "$NEW_GID" ]; then
  curl -s "$BASE/groups/$NEW_GID" > /tmp/boundary_group_new.html
  grep -q '100.4' /tmp/boundary_group_new.html && echo "  ✓ 新组仍含 100.1/100.4 临界边（Decimal 原参数重算，恰好 0.3 连边）"
  grep -q '批次不足3个' /tmp/boundary_group_new.html && echo "  ✓ 新组因只剩 2 批而未入选，原因在网页列明"
  grep -q '撤回重算' /tmp/boundary_group_new.html && echo "  ✓ 新组来源标注为撤回重算（原核查 #1）"
else
  echo "  ! 未在首页找到 G0002 新组，请人工查看 $BASE/"
fi

echo "8) 再次发布 → PUB-0002（0 候选）；PUB-0001 快照保持不变"
location -X POST "$BASE/publish" | show
curl -s "$BASE/publications/PUB-0001" | grep -q 'G0001' && echo "  ✓ PUB-0001 仍为撤回前的 1 候选快照"

echo
echo "演示完成。网页入口：$BASE/ ；快照：$BASE/publications/PUB-0001"
