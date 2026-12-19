"""GitHub 开源复现性信号：为论文候选主动发现代码仓库。

对应评分细则"结合 GitHub 开源复现性及用户偏好的精准推荐闭环"：
S2/arXiv 元数据通常不带仓库链接，此处用 GitHub Search API 按标题检索，
按标题 token 覆盖率匹配仓库，回填 github_url（触发推荐加分与前端徽章）。

约束与安全：
- 进程内缓存（标题归一化为键，含负结果），同标题只发起一次检索；
- 每次调用共享 search 预算上限（默认 5 次），未认证限速 10 次/分钟；
  可设 GITHUB_TOKEN 环境变量提升限额；
- 触发限速（403/429）进入 60 秒冷却，期间直接返回 None 不缓存；
- 任何网络错误静默返回 None，绝不影响主检索/推荐流程。
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Callable

GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
MATCH_THRESHOLD = 0.5  # 标题 token 覆盖率门槛
COOLDOWN_SECONDS = 60.0

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_cache: dict[str, dict[str, Any] | None] = {}
_lock = threading.Lock()
_cooldown_until = 0.0

SearchFn = Callable[[str], list[dict[str, Any]]]


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _norm_key(title: str) -> str:
    return " ".join(sorted(_tokens(title)))


def _coverage(title_tokens: set[str], repo_tokens: set[str]) -> float:
    if not title_tokens:
        return 0.0
    return len(title_tokens & repo_tokens) / len(title_tokens)


def _default_search(query: str) -> list[dict[str, Any]]:
    import httpx

    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = httpx.get(
        GITHUB_SEARCH_URL,
        params={"q": query, "per_page": 10},
        headers=headers,
        timeout=6.0,
    )
    if resp.status_code in (403, 429):
        raise _RateLimited(resp.status_code)
    resp.raise_for_status()
    return list(resp.json().get("items") or [])


class _RateLimited(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"github search rate limited: {status}")
        self.status = status


def find_repo_for_title(
    title: str,
    *,
    search_fn: SearchFn | None = None,
    budget: list[int] | None = None,
) -> dict[str, Any] | None:
    """按标题发现 GitHub 仓库，返回 {url, full_name, stars} 或 None。

    budget 是可变计数器（列表包一个 int），共享于一次请求内的多次调用；
    传 None 表示不限次（仅测试用）。
    """
    global _cooldown_until

    key = _norm_key(title)
    if not key:
        return None
    with _lock:
        if key in _cache:
            return _cache[key]

    if time.time() < _cooldown_until:
        return None  # 冷却中：不缓存，冷过后可重试
    if budget is not None:
        if budget[0] <= 0:
            return None
        budget[0] -= 1

    fn = search_fn or _default_search
    try:
        items = fn(title)
    except _RateLimited:
        _cooldown_until = time.time() + COOLDOWN_SECONDS
        return None
    except Exception:
        return None  # 网络/HTTP 错误静默降级，不缓存

    title_tokens = _tokens(title)
    best: dict[str, Any] | None = None
    best_cov = 0.0
    for item in items:
        repo_tokens = _tokens((item.get("name") or "") + " " + (item.get("description") or ""))
        cov = _coverage(title_tokens, repo_tokens)
        if cov < MATCH_THRESHOLD:
            continue
        stars = int(item.get("stargazers_count") or 0)
        if cov > best_cov or (cov == best_cov and best is not None and stars > int(best.get("stars") or 0)):
            best_cov = cov
            best = {
                "url": item.get("html_url") or f"https://github.com/{item.get('full_name', '')}",
                "full_name": item.get("full_name"),
                "stars": stars,
            }

    with _lock:
        _cache[key] = best  # 负结果也缓存，避免重复消耗预算
    return best


def enrich_candidates(
    candidates: list[Any],
    *,
    budget: int = 5,
    search_fn: SearchFn | None = None,
) -> int:
    """给缺 github_url 的 Candidate（pydantic，可赋值）回填复现仓库，返回填充数。"""
    counter = [budget]
    filled = 0
    for cand in candidates:
        if getattr(cand, "github_url", None):
            continue
        hit = find_repo_for_title(getattr(cand, "title", "") or "", search_fn=search_fn, budget=counter)
        if hit:
            cand.github_url = hit["url"]
            filled += 1
    return filled


def enrich_payloads(
    payloads: list[dict[str, Any]],
    *,
    budget: int = 5,
    search_fn: SearchFn | None = None,
) -> int:
    """给 S2 payload 字典回填 github_url（score_entry 的 find_github_url 可扫到）。"""
    counter = [budget]
    filled = 0
    for payload in payloads:
        if payload.get("github_url"):
            continue
        hit = find_repo_for_title(payload.get("title") or "", search_fn=search_fn, budget=counter)
        if hit:
            payload["github_url"] = hit["url"]
            filled += 1
    return filled


def clear_cache() -> None:
    """测试用：清空缓存与冷却。"""
    global _cooldown_until
    with _lock:
        _cache.clear()
    _cooldown_until = 0.0
