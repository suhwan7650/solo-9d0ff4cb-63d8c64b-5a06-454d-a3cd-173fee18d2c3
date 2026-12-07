"""冷态 vs 预热全驻留的逐页读取对照实验。

值班问题
========
启动样例推理进程前，值不值得先把权重预热进 Linux 页缓存？本模块在一次
实验里用**内容相同的两份演练文件**做对照：

* 冷组(cold)：开场把文件页全部逐出页缓存并**实测确认 0 页驻留**，随后
  启动一个**新进程**逐页读取整份文件；
* 暖组(warm)：先由独立预热进程把整份文件读入页缓存，并**实测确认全部
  页驻留**，再启动一个同样的新进程做同样的逐页读取。

两组分别上报逐页读取耗时与**主缺页数**(major page fault，需磁盘回填的
缺页)，预热耗时单列。冷态或全驻留任一条件无法确认时，对应组别标记
``pending``(待核) 并记录原因，整轮不给冷热对比结论。

测量口径(为何这样设计)
======================
1. 主缺页必须用 ``mmap`` 计量：缓冲 ``read()`` 触发的 I/O 经内核
   readahead 完成，缺页记在内核侧，用户进程 ``ru_majflt`` 恒为 0；
   而 ``mmap`` 后逐页触碰产生的缺页直接记在读取进程名下。本环境实测：
   冷态 majflt 恰为文件页数、全驻留时为 0。
2. 读取映射带 ``MADV_RANDOM`` 关闭 readahead，使"一页一缺页"的计量
   不被预读污染，冷态 majflt 与页数严格对应。
3. 冷态驱逐用每文件 ``POSIX_FADV_DONTNEED``(无需特权)；若容器具备
   ``CAP_SYS_ADMIN`` 且以 root 运行，追加系统级 ``drop_caches`` 兜底。
4. 驻留核对用 ``mincore(2)`` 逐页查询，构建核对映射本身不填页。
5. tmpfs/shmem 上 ``POSIX_FADV_DONTNEED`` 无法驱逐页(内核不回收
   shmem 页)，此时冷态不可达成 -> 冷组待核，正是待核路径之一。
6. 读取/预热都在 ``fork`` 出的新进程里完成：父进程不持有该文件映射，
   子进程的 rusage 只含自身缺页，且避开了 Python 解释器冷启动把权重
   之外的缺页混入计量。
"""

from __future__ import annotations

import ctypes
import hashlib
import mmap
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

PAGE_SIZE = mmap.PAGESIZE

# 整轮实验串行化：并发请求排队，保证各轮只操作自己的演练文件且互不干扰
_RUN_LOCK = threading.Lock()

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.mincore.argtypes = [
    ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ubyte)
]
_libc.mincore.restype = ctypes.c_int


class BenchmarkError(Exception):
    """实验前置条件不满足(如演练目录不可用)。"""


@dataclass
class GroupReport:
    """单组(冷/暖)实测结果。"""

    group: str                         # "cold" | "warm"
    status: str                        # "ok" | "pending"
    file_path: str
    file_size_bytes: int
    pages: int
    resident_pages_before: int | None  # 读取前 mincore 实测驻留页数
    expected_resident: int             # 冷=0，暖=全部页
    condition_verified: bool           # 开场条件是否实测确认
    pending_reasons: list[str] = field(default_factory=list)
    read_elapsed_ms: float | None = None
    major_faults: int | None = None
    minor_faults: int | None = None
    touched_pages: int | None = None
    exit_code: int | None = None


@dataclass
class WarmupResult:
    status: str                        # "ok" | "pending"
    run_id: str
    started_at_iso: str
    queued_ms: int
    elapsed_ms: int
    bench_dir: str
    fs_type: str | None
    size_mb: int
    files: dict                         # 两份演练文件的身份与内容指纹
    drop_caches_attempted: bool
    drop_caches_ok: bool
    drop_caches_note: str | None        # 系统级清理不可用时的降级说明
    warmup_elapsed_ms: float | None
    cold: GroupReport
    warm: GroupReport
    conclusion: dict | None
    note: str | None
    pending_reasons: list[str]


# --------------------------------------------------------------------------
# 文件系统识别与页缓存操作
# --------------------------------------------------------------------------

def _fs_type(path: str) -> str | None:
    """返回 path 所在挂载点的文件系统类型(如 tmpfs / ext4 / overlay)。"""
    target = os.path.abspath(path)
    best: tuple[int, str] | None = None
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point, fstype = parts[1], parts[2]
                if target == mount_point or target.startswith(
                        mount_point.rstrip("/") + "/"):
                    if best is None or len(mount_point) > best[0]:
                        best = (len(mount_point), fstype)
    except OSError:
        return None
    return best[1] if best else None


def mincore_resident(path: str) -> tuple[int, int]:
    """逐页查询文件在页缓存中的驻留情况，返回 (驻留页数, 总页数)。

    建一个不触碰内容的映射仅用于取得地址区间，``mincore`` 本身不会
    把页带入缓存。用可写私有映射只是为取得可寻址缓冲区，全程不写。
    """
    size = os.path.getsize(path)
    pages = size // PAGE_SIZE
    if pages == 0:
        return 0, 0
    fd = os.open(path, os.O_RDONLY)
    try:
        mm = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE)
    finally:
        os.close(fd)
    try:
        vec = (ctypes.c_ubyte * pages)()
        rc = _libc.mincore(
            ctypes.c_void_p(ctypes.addressof(ctypes.c_char.from_buffer(mm))),
            ctypes.c_size_t(size), vec)
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"mincore 失败: {os.strerror(err)}")
        return sum(1 for b in vec if b & 1), pages
    finally:
        mm.close()


def evict_file(path: str) -> None:
    """按文件逐出页缓存(无需特权)。

    ``POSIX_FADV_DONTNEED`` 对 tmpfs/shmem 无效；是否真的逐出由调用方
    再用 ``mincore`` 实测确认，本函数不做承诺。
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def drop_caches_system() -> bool:
    """系统级清页缓存(echo 1 > /proc/sys/vm/drop_caches)。

    需要 root + ``CAP_SYS_ADMIN``。成功返回 True，权限不足或写入失败
    返回 False(不抛异常，按文件级 fadvise 路径继续)。
    """
    if os.geteuid() != 0:
        return False
    try:
        with open("/proc/sys/vm/drop_caches", "w") as fh:
            fh.write("1\n")
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# 演练文件
# --------------------------------------------------------------------------

def _write_identical_pair(bench_dir: str, size_bytes: int) -> dict:
    """生成内容逐字节相同的两份演练文件，返回身份与指纹信息。"""
    cold_path = os.path.join(bench_dir, "cold-model.bin")
    warm_path = os.path.join(bench_dir, "warm-model.bin")
    # 用一段 1 MiB 伪随机块重复填充：两份文件同种子同顺序 => 内容完全一致，
    # 同时避免全零文件在某些存储/压缩场景下的特殊性。
    chunk = 1024 * 1024
    import random
    rng = random.Random(0x5EED)
    block = bytes(rng.getrandbits(8) for _ in range(chunk))
    full, tail = divmod(size_bytes, chunk)

    def _write(path: str) -> str:
        h = hashlib.sha256()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            for _ in range(full):
                os.write(fd, block)
                h.update(block)
            if tail:
                rest = block[:tail]
                os.write(fd, rest)
                h.update(rest)
            os.fsync(fd)
        finally:
            os.close(fd)
        return h.hexdigest()

    cold_sha = _write(cold_path)
    warm_sha = _write(warm_path)
    if cold_sha != warm_sha:
        raise BenchmarkError("演练文件内容指纹不一致，实验中止")
    st_cold, st_warm = os.stat(cold_path), os.stat(warm_path)
    return {
        "cold": {
            "path": cold_path, "size_bytes": st_cold.st_size,
            "dev": f"{os.major(st_cold.st_dev)}:{os.minor(st_cold.st_dev)}",
            "inode": st_cold.st_ino, "sha256": cold_sha,
        },
        "warm": {
            "path": warm_path, "size_bytes": st_warm.st_size,
            "dev": f"{os.major(st_warm.st_dev)}:{os.minor(st_warm.st_dev)}",
            "inode": st_warm.st_ino, "sha256": warm_sha,
        },
        "identical": True,
    }


# --------------------------------------------------------------------------
# 新进程：预热 / 逐页读取
# --------------------------------------------------------------------------

def _reader_child(path: str, random_advice: bool) -> None:
    """子进程入口：mmap 整份文件并逐页读取，结束后直接退出。

    只使用异步信号安全/无锁的最小操作；rusage 由父进程 wait4 回收。
    """
    try:
        fd = os.open(path, os.O_RDONLY)
        size = os.fstat(fd).st_size
        mm = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE,
                       prot=mmap.PROT_READ)
        os.close(fd)
        if random_advice:
            # 关闭 readahead：每页一次真实缺页，majflt 与页数严格对应
            mm.madvise(mmap.MADV_RANDOM)
        checksum = 0
        pages = size // PAGE_SIZE
        for idx in range(pages):
            checksum ^= mm[idx * PAGE_SIZE]
        mm.close()
        os._exit(checksum & 1)
    except BaseException:  # 子进程里绝不走解释器清理逻辑
        os._exit(127)


def _run_reader(path: str, random_advice: bool) -> dict:
    """启动一个全新进程逐页读取，回收其耗时与缺页计数。"""
    started = time.monotonic()
    pid = os.fork()
    if pid == 0:
        _reader_child(path, random_advice)
    pid_done, status, ru = os.wait4(pid, 0)
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if os.WIFEXITED(status):
        exit_code = os.WEXITSTATUS(status)
    else:
        exit_code = -os.WTERMSIG(status)
    return {
        "pid": pid_done,
        "exit_code": exit_code,
        "elapsed_ms": round(elapsed_ms, 3),
        "major_faults": ru.ru_majflt,
        "minor_faults": ru.ru_minflt,
        "touched_pages": os.path.getsize(path) // PAGE_SIZE,
    }


# --------------------------------------------------------------------------
# 单组实验
# --------------------------------------------------------------------------

def _cold_group(path: str, size_bytes: int, use_drop_caches: bool,
                fs: str | None) -> tuple[GroupReport, bool, str | None]:
    """返回 (冷组报告, 系统级 drop_caches 是否成功, 降级说明或 None)。

    降级说明不是待核原因：文件级 fadvise 后 mincore 实测为 0 即条件确认。
    """
    pages = size_bytes // PAGE_SIZE
    rep = GroupReport(group="cold", status="ok", file_path=path,
                      file_size_bytes=size_bytes, pages=pages,
                      resident_pages_before=None, expected_resident=0,
                      condition_verified=False)
    # 1) 逐出：文件级 fadvise，特权可用时再系统级兜底
    evict_file(path)
    drop_ok = False
    note: str | None = None
    if use_drop_caches:
        drop_ok = drop_caches_system()
        if not drop_ok:
            note = ("系统级 drop_caches 不可用(需要 root 与 CAP_SYS_ADMIN)，"
                    "已用文件级 POSIX_FADV_DONTNEED 完成逐文件驱逐")
    # 2) 实测确认 0 页驻留
    resident, total = mincore_resident(path)
    rep.resident_pages_before = resident
    if resident != 0 or total != pages:
        rep.status = "pending"
        rep.condition_verified = False
        if fs == "tmpfs":
            rep.pending_reasons.append(
                f"演练文件位于 tmpfs({path})，POSIX_FADV_DONTNEED 无法驱逐 "
                "shmem 页，冷态(0 页驻留)不可达成")
        else:
            rep.pending_reasons.append(
                f"驱逐后仍有 {resident}/{total} 页驻留，无法确认冷态")
    else:
        rep.condition_verified = True
    # 3) 无论是否待核都跑读取，原始数字随待核结论一并给出、仅供参考
    run = _run_reader(path, random_advice=True)
    rep.read_elapsed_ms = run["elapsed_ms"]
    rep.major_faults = run["major_faults"]
    rep.minor_faults = run["minor_faults"]
    rep.touched_pages = run["touched_pages"]
    rep.exit_code = run["exit_code"]
    return rep, drop_ok, note


def _warm_group(path: str, size_bytes: int) -> tuple[GroupReport, float]:
    pages = size_bytes // PAGE_SIZE
    rep = GroupReport(group="warm", status="ok", file_path=path,
                      file_size_bytes=size_bytes, pages=pages,
                      resident_pages_before=None,
                      expected_resident=pages,
                      condition_verified=False)
    # 1) 独立预热进程顺序读入整份文件(不开 MADV_RANDOM，利用 readahead)
    t0 = time.monotonic()
    pre = _run_reader(path, random_advice=False)
    warmup_ms = (time.monotonic() - t0) * 1000.0
    if pre["exit_code"] not in (0, 1):
        rep.status = "pending"
        rep.pending_reasons.append(
            f"预热进程异常退出 rc={pre['exit_code']}，全驻留无法确认")
    # 2) 实测确认全部页驻留
    resident, total = mincore_resident(path)
    rep.resident_pages_before = resident
    if resident != pages or total != pages:
        rep.status = "pending"
        rep.condition_verified = False
        rep.pending_reasons.append(
            f"预热后仅 {resident}/{total} 页驻留，无法确认全驻留")
    else:
        rep.condition_verified = True
    # 3) 新进程做与冷组完全相同的逐页读取(MADV_RANDOM)
    run = _run_reader(path, random_advice=True)
    rep.read_elapsed_ms = run["elapsed_ms"]
    rep.major_faults = run["major_faults"]
    rep.minor_faults = run["minor_faults"]
    rep.touched_pages = run["touched_pages"]
    rep.exit_code = run["exit_code"]
    return rep, warmup_ms


# --------------------------------------------------------------------------
# 整轮对照
# --------------------------------------------------------------------------

def run_comparison(bench_root: str, size_mb: int,
                   use_drop_caches: bool = True) -> WarmupResult:
    """跑一轮冷/暖对照。并发调用在模块级锁上排队。"""
    queued = time.monotonic()
    with _RUN_LOCK:
        queued_ms = int((time.monotonic() - queued) * 1000.0)
        started = time.monotonic()
        wall_started = time.time()
        from datetime import datetime, timezone
        run_id = f"{int(wall_started * 1000):x}-{os.getpid()}"
        bench_dir = os.path.join(bench_root, f"run-{run_id}")
        os.makedirs(bench_dir, exist_ok=False)
        size_bytes = (size_mb * 1024 * 1024 // PAGE_SIZE) * PAGE_SIZE
        fs = _fs_type(bench_dir)
        try:
            files = _write_identical_pair(bench_dir, size_bytes)
            # 系统级 drop_caches 只在冷组驱逐时尝试一次
            cold, drop_ok, degraded_note = _cold_group(
                files["cold"]["path"], size_bytes, use_drop_caches, fs)
            warm, warmup_ms = _warm_group(files["warm"]["path"], size_bytes)
            pending = list(cold.pending_reasons) + list(warm.pending_reasons)
            overall = "ok" if not pending else "pending"
            conclusion = None
            note = None
            if overall == "ok":
                conclusion = {
                    "cold_read_ms": cold.read_elapsed_ms,
                    "warm_read_ms": warm.read_elapsed_ms,
                    "saved_ms": round(
                        (cold.read_elapsed_ms or 0)
                        - (warm.read_elapsed_ms or 0), 3),
                    "speedup_x": round(
                        (cold.read_elapsed_ms or 0)
                        / max(warm.read_elapsed_ms or 0.0, 1e-9), 2),
                    "cold_major_faults": cold.major_faults,
                    "warm_major_faults": warm.major_faults,
                    "warmup_elapsed_ms": round(warmup_ms, 3),
                }
            else:
                note = ("冷态或全驻留条件未能实测确认，下列组别标记待核；"
                        "本轮不给冷热对比结论，各组原始测量值仅供参考")
            return WarmupResult(
                status=overall,
                run_id=run_id,
                started_at_iso=datetime.fromtimestamp(
                    wall_started, tz=timezone.utc).isoformat(),
                queued_ms=queued_ms,
                elapsed_ms=int((time.monotonic() - started) * 1000.0),
                bench_dir=bench_dir,
                fs_type=fs,
                size_mb=size_mb,
                files=files,
                drop_caches_attempted=bool(use_drop_caches),
                drop_caches_ok=drop_ok,
                drop_caches_note=degraded_note,
                warmup_elapsed_ms=round(warmup_ms, 3),
                cold=cold,
                warm=warm,
                conclusion=conclusion,
                note=note,
                pending_reasons=pending,
            )
        finally:
            shutil.rmtree(bench_dir, ignore_errors=True)


def serialize(result: WarmupResult) -> dict:
    def _group(rep: GroupReport) -> dict:
        return {
            "group": rep.group,
            "status": rep.status,
            "file_path": rep.file_path,
            "file_size_bytes": rep.file_size_bytes,
            "pages": rep.pages,
            "resident_pages_before": rep.resident_pages_before,
            "expected_resident_pages": rep.expected_resident,
            "condition_verified": rep.condition_verified,
            "pending_reasons": rep.pending_reasons,
            "read_elapsed_ms": rep.read_elapsed_ms,
            "major_faults": rep.major_faults,
            "minor_faults": rep.minor_faults,
            "touched_pages": rep.touched_pages,
            "reader_exit_code": rep.exit_code,
        }

    return {
        "status": result.status,
        "run_id": result.run_id,
        "started_at_iso": result.started_at_iso,
        "queued_ms": result.queued_ms,
        "elapsed_ms": result.elapsed_ms,
        "bench_dir": result.bench_dir,
        "size_mb": result.size_mb,
        "fs_type": result.fs_type,
        "drop_caches_attempted": result.drop_caches_attempted,
        "drop_caches_ok": result.drop_caches_ok,
        "drop_caches_note": result.drop_caches_note,
        "files": result.files,
        "warmup_elapsed_ms": result.warmup_elapsed_ms,
        "groups": {
            "cold": _group(result.cold),
            "warm": _group(result.warm),
        },
        "conclusion": result.conclusion,
        "note": result.note,
        "pending_reasons": result.pending_reasons,
    }
