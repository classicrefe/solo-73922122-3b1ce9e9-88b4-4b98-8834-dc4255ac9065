#!/usr/bin/env bash
# 演示脚本：登记额度与场次 → 自动排计划 → 亮灯记账 → 补录实测后重排 → 超额撤计划。
# 用法：./scripts/demo.sh [BASE_URL]   （默认 http://127.0.0.1:8000）
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
DAY="${DAY:-$(date +%F)}"
JQ=""

if command -v jq >/dev/null 2>&1; then JQ="jq"; else JQ="python3 -m json.tool"; fi

step() { printf '\n=== %s ===\n' "$1"; }

step "1. 登记两件纸本展品当天光照额度"
curl -s -X POST "$BASE/exhibits" -H 'Content-Type: application/json' \
  -d '{"code":"scroll-a","name":"山水画卷A","daily_quota":100}' | $JQ
curl -s -X POST "$BASE/exhibits" -H 'Content-Type: application/json' \
  -d '{"code":"album-b","name":"古籍册页B","daily_quota":50}' | $JQ

step "2. 登记 5 场解说（S1/S2 必开灯），自动排计划：必开排足 + 额度内最多可选场"
curl -s -X POST "$BASE/sessions?day=$DAY" -H 'Content-Type: application/json' -d '[
  {"code":"S1","seq":1,"mandatory":true, "estimates":{"scroll-a":20,"album-b":10}},
  {"code":"S2","seq":2,"mandatory":true, "estimates":{"scroll-a":20,"album-b":10}},
  {"code":"S3","seq":3,"mandatory":false,"estimates":{"scroll-a":30,"album-b":10}},
  {"code":"S4","seq":4,"mandatory":false,"estimates":{"scroll-a":30,"album-b":25}},
  {"code":"S5","seq":5,"mandatory":false,"estimates":{"scroll-a":10,"album-b":5}}
]' | $JQ

step "3. 登记 S1 已亮：按预计用量扣账，S1 移出计划，同事务重排"
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1"}' | $JQ

step "4. 补录/更正 S1 实测读数：最新读数替换原扣量，同事务重排"
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":35,"album-b":5},"note":"补录：开馆后实测"}' | $JQ

step "5. 亮灯记录留痕（旧记录 active=false，不再计入）"
curl -s "$BASE/lighting-records?day=$DAY" | $JQ

step "6. 更正 S1 实测为 scroll-a=95：已用 95 + 剩余必开 S2 预计 20 = 115 > 100"
echo "    → 照常记账，撤下旧计划并指出超额展品"
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":95,"album-b":10},"note":"更正：校准后读数"}' | $JQ

step "7. 当前计划（已撤下，为 null）"
curl -s "$BASE/plan/current?day=$DAY"; echo

step "8. 更正回正常读数：计划自动恢复"
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":20,"album-b":10},"note":"更正：误读，恢复"}' | $JQ

step "9. 连续更正同一件展品 scroll-a（album-b 读数不变）：首次建断点表，后续更正只查表、不再搜索场次组合"
echo "    → 三次更正跨过选场门槛：20→55（可选场收缩）→10（恢复），每次返回当时最优计划"
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":35,"album-b":10}}' | $JQ
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":55,"album-b":10}}' | $JQ
curl -s -X POST "$BASE/lighting-records?day=$DAY" -H 'Content-Type: application/json' \
  -d '{"session_code":"S1","amounts":{"scroll-a":10,"album-b":10}}' | $JQ

step "10. 当天总览"
curl -s "$BASE/status?day=$DAY" | $JQ
