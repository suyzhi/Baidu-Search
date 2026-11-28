#!/usr/bin/env bash
# 兼容转发入口：供已安装的 launchd 定时任务（com.pansearch.deepen）继续运行，
# 实际维护脚本已整理至 scripts/ops/deepen-index.sh。
exec "$(dirname "$0")/ops/deepen-index.sh" "$@"
