"""受限 Python 沙箱执行环境（核心能力 3.2：Python 代码执行环境）。

安全设计（纵深防御，多层缓解）：
1. 标准库白名单：python -I -S 隔离模式执行，不加载任何第三方包（攻击面最小化）；
2. 权限降权：root 下经 setpriv 降为 nobody（65534），无法读写服务文件；
3. 网络隔离：root 下 unshare -n 独立网络命名空间，执行环境无网卡（禁网）；
4. 资源限制：RLIMIT_CPU / RLIMIT_AS 512MB / RLIMIT_FSIZE 1MB / RLIMIT_NPROC 32；
5. 超时强杀：墙钟超时后 SIGKILL 整个进程组（防子进程逃逸）；
6. 文件隔离：每次执行独立临时目录（0777），执行完即删。

isolation 字段返回实际生效级别，供前端展示与评测引用：
  netns+uid+rlimits（全隔离，Linux root）| uid+rlimits | rlimits | timeout-only
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

MAX_CODE = 10000
DEFAULT_TIMEOUT = 5.0
MAX_OUTPUT = 20000

try:
    import resource as _resource
except ImportError:  # Windows 开发机
    _resource = None

_UNSHARE_OK: bool | None = None


def _unshare_available() -> bool:
    global _UNSHARE_OK
    if _UNSHARE_OK is None:
        if os.name != "posix" or os.geteuid() != 0 or not shutil.which("unshare"):
            _UNSHARE_OK = False
        else:
            try:
                r = subprocess.run(
                    ["unshare", "-n", "--", "true"],
                    capture_output=True,
                    timeout=5,
                )
                _UNSHARE_OK = r.returncode == 0
            except Exception:
                _UNSHARE_OK = False
    return _UNSHARE_OK


def _setpriv_available() -> bool:
    return os.name == "posix" and os.geteuid() == 0 and bool(shutil.which("setpriv"))


def _preexec(tmpdir: str):
    """子进程 exec 前生效：资源限制（继承进 unshare/setpriv 链）。"""
    def _fn() -> None:
        if _resource is not None:
            cpu = max(1, int(DEFAULT_TIMEOUT))
            _resource.setrlimit(_resource.RLIMIT_CPU, (cpu, cpu + 1))
            mem = 512 * 1024 * 1024
            _resource.setrlimit(_resource.RLIMIT_AS, (mem, mem))
            fsz = 1024 * 1024
            _resource.setrlimit(_resource.RLIMIT_FSIZE, (fsz, fsz))
            try:
                _resource.setrlimit(_resource.RLIMIT_NPROC, (32, 32))
            except (ValueError, OSError):
                pass
        os.chdir(tmpdir)
    return _fn


def run_python(code: str, timeout: float | None = None) -> dict:
    """在受限沙箱中执行一段 Python 代码，返回 stdout/stderr/退出码/隔离级别。"""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code 不能为空")
    if len(code) > MAX_CODE:
        raise ValueError(f"code 超长（上限 {MAX_CODE} 字符）")
    wall = float(timeout or DEFAULT_TIMEOUT)

    tmpdir = tempfile.mkdtemp(prefix="czb_exec_")
    try:
        os.chmod(tmpdir, 0o777)
        code_file = os.path.join(tmpdir, "snippet.py")
        with open(code_file, "w", encoding="utf-8") as f:
            f.write(code)
        os.chmod(code_file, 0o644)

        cmd = [sys.executable, "-I", "-S", code_file]
        # 顺序关键：unshare 必须最外层（root 建网络命名空间），setpriv 内层降权
        if _setpriv_available():
            cmd = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"] + cmd
        if _unshare_available():
            cmd = ["unshare", "-n", "--"] + cmd

        if _unshare_available() and _setpriv_available():
            isolation = "netns+uid+rlimits"
        elif _setpriv_available():
            isolation = "uid+rlimits"
        elif _resource is not None:
            isolation = "rlimits"
        else:
            isolation = "timeout-only"

        start = time.monotonic()
        kwargs: dict = dict(
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tmpdir,
            preexec_fn=_preexec(tmpdir) if os.name == "posix" else None,
        )
        if os.name == "posix":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=wall + 2.0)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            out, err = proc.communicate()
        duration_ms = int((time.monotonic() - start) * 1000)
        rc = proc.returncode
        # SIGXCPU(24)=CPU 限额杀、SIGKILL(9)=墙钟超时强杀，都按超时语义上报
        if rc is not None and rc < 0 and -rc in (9, 24):
            timed_out = True
        rc = -9 if timed_out else rc

        return {
            "stdout": out.decode("utf-8", errors="replace")[:MAX_OUTPUT],
            "stderr": err.decode("utf-8", errors="replace")[:MAX_OUTPUT],
            "exit_code": rc,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "isolation": isolation,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
