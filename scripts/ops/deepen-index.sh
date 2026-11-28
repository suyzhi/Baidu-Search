#!/usr/bin/env bash
# TG 索引定时维护一轮：抓最新 → 深挖历史 → 死链巡检。launchd 每小时跑一次（install-deepen.sh）。
#
# 为什么是这个顺序：
#   * 抓最新：每个频道从最新页翻到上次已有的位置就停，追平的频道只花 1 次请求。
#     原来这里只做深挖，频道挖到底以后就再也收不到新消息 —— 09-27 之后 433 个频道
#     全部挖到底，索引停在 9 月初，这之后发的新资源一直没进来。
#   * 深挖：源数量有天花板，索引深度没有。已挖到底的频道自动跳过。
#   * 巡检：热门搜索词排在前面、还没验过的链接先验，失效的永久记下（检索时直接跳过）。
#     每天有硬上限，防止被网盘接口风控。
#
# 用法：
#   ./scripts/ops/deepen-index.sh                 # 默认：抓最新 50 页封顶 + 6 轮 × 60 页深挖 + 巡检 150 条
#   ROUNDS=20 PAGES=100 ./scripts/ops/deepen-index.sh   # 深挖更狠（几小时，可挂夜里）
#   SWEEP_LIMIT=0 ./scripts/ops/deepen-index.sh   # 不巡检
#   nohup ./scripts/ops/deepen-index.sh > .cache/deepen.log 2>&1 &   # 后台跑
set -euo pipefail
cd "$(dirname "$0")/../.." || exit 1

ROUNDS="${ROUNDS:-6}"
PAGES="${PAGES:-60}"
CONCURRENCY="${CONCURRENCY:-20}"
LATEST_PAGES="${LATEST_PAGES:-50}"     # 抓最新时每频道最多翻几页，翻不完的记成缺口下一轮补
SWEEP_LIMIT="${SWEEP_LIMIT:-150}"      # 每轮最多巡检多少条
SWEEP_DAILY_CAP="${SWEEP_DAILY_CAP:-3000}"

echo "=== 抓最新 $(date '+%m-%d %H:%M:%S')（每频道最多 ${LATEST_PAGES} 页）==="
.venv/bin/pansearch index crawl --pages "$LATEST_PAGES" --concurrency "$CONCURRENCY" 2>&1 | tail -2

echo "开始深挖：${ROUNDS} 轮 × ${PAGES} 页/频道（并发 ${CONCURRENCY}）"
for round in $(seq 1 "$ROUNDS"); do
  echo "=== 第 $round/$ROUNDS 轮 $(date '+%m-%d %H:%M:%S') ==="
  .venv/bin/pansearch index crawl --pages "$PAGES" --deepen --concurrency "$CONCURRENCY" 2>&1 | tail -2
done

if [ "$SWEEP_LIMIT" -gt 0 ]; then
  echo "=== 死链巡检 $(date '+%m-%d %H:%M:%S') ==="
  .venv/bin/pansearch index sweep --limit "$SWEEP_LIMIT" --daily-cap "$SWEEP_DAILY_CAP" 2>&1 | tail -3 \
    || echo "巡检失败（不影响索引）"
fi

# 统计要全表扫描（十几 GB），只在最后跑一次
.venv/bin/pansearch index stats 2>&1 | sed -n '2p'
echo "=== 完成 $(date '+%m-%d %H:%M:%S') ==="
