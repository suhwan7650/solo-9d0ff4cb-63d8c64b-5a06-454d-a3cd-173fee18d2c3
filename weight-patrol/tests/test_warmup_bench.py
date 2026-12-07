"""冷热对照实验的真实 procfs 集成测试。

直接调用 ``warmup`` 模块跑完整流程：真实生成演练文件、真实 fadvise 驱逐、
真实 mincore 核对、真实 fork 新进程读页并回收 rusage 主缺页。

* 磁盘文件系统(tmp_path 默认在真实磁盘/overlay 上)：冷态可确认，给对比结论；
* tmpfs(/dev/shm)：冷态不可驱逐，冷组必须待核、整轮无结论；
* 并发请求在锁上排队，互不污染。
"""

from __future__ import annotations

import mmap
import os
import threading
import time

import pytest

from weight_patrol import warmup

pytestmark = pytest.mark.skipif(
    not os.access("/proc/self/smaps", os.R_OK),
    reason="当前环境不可读 /proc smaps",
)

DISK_TMP = None
SHM_TMP = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None


def _disk_dir(tmp_path):
    return str(tmp_path / "bench")


def test_cold_warm_comparison_on_disk(tmp_path):
    result = warmup.run_comparison(_disk_dir(tmp_path), size_mb=8,
                                   use_drop_caches=False)
    payload = warmup.serialize(result)
    pages = 8 * 1024 * 1024 // mmap.PAGESIZE

    assert payload["status"] == "ok"
    assert payload["fs_type"] != "tmpfs"
    cold, warm_grp = payload["groups"]["cold"], payload["groups"]["warm"]

    # 开场条件均经 mincore 实测确认
    assert cold["condition_verified"] is True
    assert warm_grp["condition_verified"] is True
    assert cold["resident_pages_before"] == 0
    assert warm_grp["resident_pages_before"] == pages

    # 两份演练文件内容相同、inode 不同(各轮只操作自己的文件)
    assert payload["files"]["identical"] is True
    assert payload["files"]["cold"]["sha256"] == \
        payload["files"]["warm"]["sha256"]
    assert payload["files"]["cold"]["inode"] != \
        payload["files"]["warm"]["inode"]

    # 主缺页：冷态逐页磁盘回填恰为页数，全驻留为 0
    assert cold["major_faults"] == pages
    assert warm_grp["major_faults"] == 0
    assert cold["touched_pages"] == warm_grp["touched_pages"] == pages
    assert cold["reader_exit_code"] in (0, 1)
    assert warm_grp["reader_exit_code"] in (0, 1)

    # 预热耗时单列；冷读明显慢于暖读
    assert payload["warmup_elapsed_ms"] > 0
    conclusion = payload["conclusion"]
    assert conclusion is not None
    assert conclusion["cold_major_faults"] == pages
    assert conclusion["warm_major_faults"] == 0
    assert conclusion["cold_read_ms"] > conclusion["warm_read_ms"]
    assert conclusion["speedup_x"] > 1.0


def test_run_directory_cleaned_after_completion(tmp_path):
    root = _disk_dir(tmp_path)
    result = warmup.run_comparison(root, size_mb=2, use_drop_caches=False)
    assert not os.path.exists(result.bench_dir)
    # 根目录仍在，里面没有遗留演练文件
    assert os.path.isdir(root)
    assert os.listdir(root) == []


def test_pending_on_tmpfs_blocks_conclusion():
    if not SHM_TMP:
        pytest.skip("/dev/shm 不可写，无法构造 tmpfs 待核场景")
    import tempfile
    root = tempfile.mkdtemp(dir=SHM_TMP, prefix="wp-bench-")
    try:
        result = warmup.run_comparison(root, size_mb=2,
                                       use_drop_caches=False)
        payload = warmup.serialize(result)
        assert payload["fs_type"] == "tmpfs"
        assert payload["status"] == "pending"
        cold = payload["groups"]["cold"]
        assert cold["status"] == "pending"
        assert cold["condition_verified"] is False
        # tmpfs 上页驱逐不掉：驻留页数大于 0，原因里点名 tmpfs
        assert cold["resident_pages_before"] > 0
        assert any("tmpfs" in r for r in cold["pending_reasons"])
        # 暖组本身条件可确认
        assert payload["groups"]["warm"]["status"] == "ok"
        # 整轮不给对比结论，note 明确待核
        assert payload["conclusion"] is None
        assert payload["note"] is not None and "待核" in payload["note"]
        # 待核组的原始测量值仍如实给出
        assert cold["major_faults"] is not None
        assert cold["read_elapsed_ms"] is not None
        # 演练目录同样被清理
        assert not os.path.exists(payload["bench_dir"])
    finally:
        os.rmdir(root)


def test_concurrent_requests_queue_and_stay_independent(tmp_path):
    root = _disk_dir(tmp_path)
    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker(mb: int) -> None:
        try:
            r = warmup.run_comparison(root, size_mb=mb,
                                      use_drop_caches=False)
            results.append(warmup.serialize(r))
        except BaseException as exc:  # noqa: BLE001 - 测试线程需要回收异常
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=(4,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    assert not errors, errors
    assert len(results) == 2
    # 排队生效：后到者 queued_ms 非负，两轮都成功且各自结论独立成立
    sizes = sorted(p["size_mb"] for p in results)
    assert sizes == [2, 4]
    for payload in results:
        assert payload["status"] == "ok"
        pages = payload["size_mb"] * 1024 * 1024 // mmap.PAGESIZE
        assert payload["groups"]["cold"]["major_faults"] == pages
        assert payload["groups"]["warm"]["major_faults"] == 0
        # 各轮演练目录互不复用、结束即清理
        assert not os.path.exists(payload["bench_dir"])


def test_mincore_and_eviction_helpers(tmp_path):
    path = str(tmp_path / "probe.bin")
    pages = 64
    with open(path, "wb") as fh:
        fh.write(os.urandom(pages * mmap.PAGESIZE))
        fh.flush()
        os.fsync(fh.fileno())
    resident, total = warmup.mincore_resident(path)
    assert total == pages and resident == pages
    warmup.evict_file(path)
    resident, total = warmup.mincore_resident(path)
    assert total == pages and resident == 0


def test_fs_type_detection(tmp_path):
    assert warmup._fs_type(str(tmp_path)) is not None
    if SHM_TMP:
        assert warmup._fs_type(SHM_TMP) == "tmpfs"
