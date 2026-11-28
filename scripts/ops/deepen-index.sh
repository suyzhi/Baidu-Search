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
PANSEARCH_BIN="${PANSEARCH_BIN:-.venv/bin/pansearch}"
CACHE_DIR="${PANSEARCH_CACHE:-.cache}"
LOCK_DIR="${DEEPEN_LOCK_DIR:-${CACHE_DIR}/deepen.lock.d}"
LOG_FILE="${DEEPEN_LOG:-${CACHE_DIR}/deepen-launchd.log}"
LOG_MAX_BYTES="${DEEPEN_LOG_MAX_BYTES:-5242880}"   # 5 MB

mkdir -p "$CACHE_DIR"

# 原子锁：防止 launchd 每小时触发与慢轮次重叠写库；若旧 PID 已退出则立即自动回收
acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
    return 0
  fi
  if [ -f "$LOCK_DIR/pid" ]; then
    local old_pid
    old_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$old_pid" ] && ! kill -0 "$old_pid" 2>/dev/null; then
      rm -rf "$LOCK_DIR"
      if mkdir "$LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "$LOCK_DIR/pid"
        return 0
      fi
    fi
  fi
  return 1
}

if ! acquire_lock; then
  HOLDER="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo '?')"
  echo "=== 跳过：已有 deepen-index 在运行（PID ${HOLDER}）==="
  exit 0
fi
trap 'rm -rf "$LOCK_DIR"' EXIT

# 日志轮转（>5 MB 时 copy-truncate，保持 launchd 已打开的文件描述符有效）
if [ -f "$LOG_FILE" ]; then
  LOG_SIZE="$(wc -c < "$LOG_FILE" | tr -d ' ')"
  if [ "${LOG_SIZE:-0}" -gt "$LOG_MAX_BYTES" ]; then
    cp "$LOG_FILE" "${LOG_FILE}.1" 2>/dev/null || true
    : > "$LOG_FILE"
  fi
fi

echo "=== 抓最新 $(date '+%m-%d %H:%M:%S')（每频道最多 ${LATEST_PAGES} 页）==="
"$PANSEARCH_BIN" index crawl --pages "$LATEST_PAGES" --concurrency "$CONCURRENCY" 2>&1 | tail -2

if [ "$ROUNDS" -gt 0 ]; then
  echo "开始深挖：${ROUNDS} 轮 × ${PAGES} 页/频道（并发 ${CONCURRENCY}）"
  for round in $(seq 1 "$ROUNDS"); do
    echo "=== 第 $round/$ROUNDS 轮 $(date '+%m-%d %H:%M:%S') ==="
    ROUND_OUT="$("$PANSEARCH_BIN" index crawl --pages "$PAGES" --deepen --concurrency "$CONCURRENCY" 2>&1)"
    printf '%s\n' "$ROUND_OUT" | tail -2
    if printf '%s\n' "$ROUND_OUT" | grep -q '频道 0 个'; then
      echo "所有频道已挖到底（频道 0 个），提前结束剩余深挖轮次"
      break
    fi
  done
fi

if [ "$SWEEP_LIMIT" -gt 0 ]; then
  echo "=== 死链巡检 $(date '+%m-%d %H:%M:%S') ==="
  "$PANSEARCH_BIN" index sweep --limit "$SWEEP_LIMIT" --daily-cap "$SWEEP_DAILY_CAP" 2>&1 | tail -3 \
    || echo "巡检失败（不影响索引）"
fi

# 优先走 O(channels) 的 --fast 统计，避免 15GB 全表扫描；老版本 CLI 不支持时自动回退
STATS_OUT="$("$PANSEARCH_BIN" index stats --fast 2>/dev/null || "$PANSEARCH_BIN" index stats 2>&1)"
printf '%s\n' "$STATS_OUT" | sed -n '2p'
echo "=== 完成 $(date '+%m-%d %H:%M:%S') ==="
