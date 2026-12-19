"""沙箱执行请求/响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ExecRequest(BaseModel):
    code: str = Field(min_length=1, max_length=10000)


class ExecResponse(BaseModel):
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    isolation: str
