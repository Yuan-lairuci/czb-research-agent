"""沙箱执行服务与 API 测试（本地 Windows/Linux 均可跑）。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.execute import router
from app.services.sandbox import MAX_CODE, run_python


def test_exec_print_stdout():
    r = run_python("print(1+1)")
    assert r["stdout"].strip() == "2"
    assert r["exit_code"] == 0
    assert r["timed_out"] is False
    assert r["duration_ms"] >= 0


def test_exec_runtime_error_reported():
    r = run_python("raise ValueError('boom')")
    assert r["exit_code"] != 0
    assert "ValueError" in r["stderr"]


def test_exec_timeout_killed():
    r = run_python("while True: pass", timeout=2.0)
    assert r["timed_out"] is True
    assert r["exit_code"] == -9


def test_exec_stdlib_only_blocks_third_party():
    r = run_python("import numpy")
    assert r["exit_code"] != 0
    assert "ModuleNotFoundError" in r["stderr"]


def test_exec_isolation_level_reported():
    r = run_python("print('ok')")
    assert r["isolation"] in ("netns+uid+rlimits", "uid+rlimits", "rlimits", "timeout-only")


def test_code_length_limit():
    with pytest.raises(ValueError):
        run_python("x" * (MAX_CODE + 1))
    with pytest.raises(ValueError):
        run_python("   ")


def test_api_endpoint():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post("/api/execute/run", json={"code": "print(6*7)"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["stdout"].strip() == "42"
    assert body["exit_code"] == 0
    assert "isolation" in body
    bad = client.post("/api/execute/run", json={"code": ""})
    assert bad.status_code == 422
