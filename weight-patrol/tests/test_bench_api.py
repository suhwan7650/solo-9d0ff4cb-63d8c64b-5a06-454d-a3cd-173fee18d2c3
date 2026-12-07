"""/bench 对照实验路由测试。

用 TestClient 打真实路由，演练目录指向 tmp_path；tmpfs 场景验证待核响应。
"""

from __future__ import annotations

import mmap
import os

import pytest
from fastapi.testclient import TestClient

from weight_patrol import api
from weight_patrol.config import Settings


@pytest.fixture()
def bench_client(tmp_path, monkeypatch):
    bench_dir = tmp_path / "bench"
    cfg = Settings(
        weight_paths=[str(tmp_path / "model.bin")],
        deadline_ms=300,
        proc_root="/proc",
        exclude_self=False,
        bench_dir=str(bench_dir),
        bench_default_mb=2,
    )
    monkeypatch.setattr(api, "default_settings", cfg)
    with TestClient(api.app) as c:
        yield c, str(bench_dir)


def test_capabilities_reports_disk_fs(bench_client):
    c, bench_dir = bench_client
    resp = c.get("/bench/capabilities")
    assert resp.status_code == 200
    body = resp.json()
    assert body["dir_ready"] is True
    assert body["is_tmpfs"] is False
    assert body["cold_evictable"] is True
    assert body["page_size"] == mmap.PAGESIZE
    assert body["default_size_mb"] == 2


def test_warmup_compare_endpoint_ok(bench_client):
    c, bench_dir = bench_client
    resp = c.post("/bench/warmup-compare")
    assert resp.status_code == 200
    body = resp.json()
    pages = 2 * 1024 * 1024 // mmap.PAGESIZE
    assert body["status"] == "ok"
    assert body["size_mb"] == 2
    cold, warm = body["groups"]["cold"], body["groups"]["warm"]
    assert cold["resident_pages_before"] == 0
    assert warm["resident_pages_before"] == pages
    assert cold["major_faults"] == pages
    assert warm["major_faults"] == 0
    assert body["warmup_elapsed_ms"] > 0
    assert body["conclusion"]["speedup_x"] > 1.0
    # 演练文件是每轮私有目录，结束即清理
    assert not os.path.exists(body["bench_dir"])


def test_warmup_compare_size_param_validation(bench_client):
    c, _ = bench_client
    assert c.post("/bench/warmup-compare",
                  params={"size_mb": 0}).status_code == 422
    assert c.post("/bench/warmup-compare",
                  params={"size_mb": 99999}).status_code == 422


def test_warmup_compare_pending_on_tmpfs(monkeypatch):
    if not os.access("/dev/shm", os.W_OK):
        pytest.skip("/dev/shm 不可写")
    import tempfile
    bench_dir = tempfile.mkdtemp(dir="/dev/shm", prefix="wp-api-bench-")
    cfg = Settings(weight_paths=["/data/weights/model.bin"],
                   deadline_ms=300, proc_root="/proc",
                   exclude_self=False, bench_dir=bench_dir,
                   bench_default_mb=1)
    monkeypatch.setattr(api, "default_settings", cfg)
    with TestClient(api.app) as c:
        cap = c.get("/bench/capabilities").json()
        assert cap["is_tmpfs"] is True
        resp = c.post("/bench/warmup-compare",
                      params={"drop_caches": False})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "pending"
        assert body["groups"]["cold"]["status"] == "pending"
        assert body["conclusion"] is None
        assert any("tmpfs" in r
                   for r in body["groups"]["cold"]["pending_reasons"])
    os.rmdir(bench_dir)


def test_bench_dir_unavailable_returns_503(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.write_text("x")  # 同名文件占位，makedirs 无法在其下建目录
    cfg = Settings(weight_paths=["/data/weights/model.bin"],
                   deadline_ms=300, proc_root="/proc",
                   exclude_self=False, bench_dir=str(blocked),
                   bench_default_mb=1)
    monkeypatch.setattr(api, "default_settings", cfg)
    with TestClient(api.app) as c:
        assert c.get("/bench/capabilities").status_code == 503
        assert c.post("/bench/warmup-compare").status_code == 503
