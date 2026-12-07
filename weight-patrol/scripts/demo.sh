#!/usr/bin/env bash
# Docker Compose 环境下的 API 演示脚本（需 curl 与 jq，无 jq 时自动降级）。
set -euo pipefail

BASE="${WP_BASE_URL:-http://127.0.0.1:8080}"
if command -v jq >/dev/null 2>&1; then
  jqf() { jq -r "$1"; }
else
  jqf() { cat; }
fi

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }

say "1. 健康检查"
curl -fsS "$BASE/health" | jqf .

say "2. 稳定态巡检：各进程权重映射匿名页字节数与合计（同一采样时点）"
curl -fsS "$BASE/inspect?include_vmas=true" | jqf .

say "3. 单步改写一页后再巡检（匿名页应增加一个页大小）"
curl -fsS -X POST "$BASE/control/rewrite-step" | jqf .
curl -fsS "$BASE/inspect" | jqf '.totals, [.processes[] | {pid, comm, anonymous_bytes, anon_pages}]'

say "4. 打开持续改写抖动，短时限内拿不到一致结果 -> 待核(pending)"
curl -fsS -X POST "$BASE/control/churn/on" | jqf .
sleep 1
curl -fsS "$BASE/inspect?deadline_ms=200" | jqf '{status, note, last_mismatch, attempts, window_ms, totals}'

say "5. 关闭抖动，恢复一致采样 -> ok"
curl -fsS -X POST "$BASE/control/churn/off" | jqf .
sleep 1
curl -fsS "$BASE/inspect" | jqf '{status, sampled_at_iso, attempts, totals, processes: [.processes[] | {pid, comm, anonymous_bytes}]}'

say "6. 单独重启 restarted 进程后巡检（PID 变化、全量 COW 恢复）"
curl -fsS -X POST "$BASE/control/restart" | jqf .
sleep 2
curl -fsS "$BASE/inspect" | jqf '{status, processes: [.processes[] | {pid, comm, anonymous_bytes}], totals}'

say "7. 预热值不值：冷态 vs 全驻留逐页读取对照（同内容演练文件，条件均实测）"
echo "--- 7.1 前置能力（文件系统类型 / 是否可冷态驱逐 / drop_caches）"
curl -fsS "$BASE/bench/capabilities" | jqf .
echo "--- 7.2 跑一轮对照（默认大小；并发请求服务端排队）"
curl -fsS -X POST "$BASE/bench/warmup-compare" | jqf '{
  status, fs_type, size_mb, drop_caches_ok, drop_caches_note,
  files: {identical: .files.identical, sha256: .files.cold.sha256},
  groups: {
    cold: {status: .groups.cold.status, condition_verified: .groups.cold.condition_verified,
           resident_pages_before: .groups.cold.resident_pages_before,
           read_elapsed_ms: .groups.cold.read_elapsed_ms, major_faults: .groups.cold.major_faults,
           pending_reasons: .groups.cold.pending_reasons},
    warm: {status: .groups.warm.status, condition_verified: .groups.warm.condition_verified,
           resident_pages_before: .groups.warm.resident_pages_before,
           read_elapsed_ms: .groups.warm.read_elapsed_ms, major_faults: .groups.warm.major_faults,
           pending_reasons: .groups.warm.pending_reasons}
  },
  warmup_elapsed_ms, conclusion, note, pending_reasons
}'

say "演示完成"
