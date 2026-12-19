"""模块七 API：/api/execute —— 受限 Python 沙箱执行。

独立可测：测试用独立 FastAPI app 挂载本 router。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.models.exec_models import ExecRequest, ExecResponse
from app.services.sandbox import run_python

router = APIRouter(prefix="/api/execute", tags=["execute"])


@router.post("/run", response_model=ExecResponse)
def execute_run(req: ExecRequest) -> ExecResponse:
    try:
        result = run_python(req.code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ExecResponse(**result)
