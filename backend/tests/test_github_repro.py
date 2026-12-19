"""GitHub 开源复现性信号测试：匹配、缓存、预算、限速冷却、静默降级。"""

from __future__ import annotations

import pytest

from app.services import github_repro as gr


@pytest.fixture(autouse=True)
def _clean():
    gr.clear_cache()
    yield
    gr.clear_cache()


def _repo(name: str, desc: str = "", stars: int = 0) -> dict:
    return {
        "name": name,
        "description": desc,
        "full_name": "u/" + name,
        "html_url": "https://github.com/u/" + name,
        "stargazers_count": stars,
    }


def test_match_by_title_tokens():
    hits = [_repo("attention-is-all-you-need", "Transformer implementation", 100)]
    got = gr.find_repo_for_title("Attention Is All You Need", search_fn=lambda q: hits)
    assert got is not None
    assert got["url"] == "https://github.com/u/attention-is-all-you-need"


def test_no_match_below_threshold_cached():
    hits = [_repo("my-blog", "personal notes", 1)]
    assert gr.find_repo_for_title("Attention Is All You Need", search_fn=lambda q: hits) is None
    # 负结果已缓存：再查不再调用 search
    calls = []

    def fn(q):
        calls.append(q)
        return hits

    assert gr.find_repo_for_title("Attention Is All You Need", search_fn=fn) is None
    assert calls == []


def test_budget_caps_search_calls():
    calls = []

    def fn(q):
        calls.append(q)
        return []

    budget = [2]
    for title in ("paper one", "paper two", "paper three"):
        gr.find_repo_for_title(title, search_fn=fn, budget=budget)
    assert len(calls) == 2


def test_rate_limit_enters_cooldown():
    def fn(q):
        raise gr._RateLimited(403)

    assert gr.find_repo_for_title("some paper", search_fn=fn) is None
    calls = []

    def fn2(q):
        calls.append(q)
        return []

    # 冷却中：不调用、不抛错
    assert gr.find_repo_for_title("another paper", search_fn=fn2) is None
    assert calls == []


def test_network_error_silent_no_cache():
    def fn(q):
        raise OSError("boom")

    assert gr.find_repo_for_title("x paper", search_fn=fn) is None
    calls = []

    def fn2(q):
        calls.append(q)
        return []

    gr.find_repo_for_title("x paper", search_fn=fn2)
    assert len(calls) == 1  # 网络错误不缓存，可重试


def test_enrich_payloads_fills_and_score_bonus():
    from app.services.recommend import score_entry

    payload = {"title": "Attention Is All You Need", "citationCount": 100, "year": 2017}
    hits = [_repo("attention-is-all-you-need", "Transformer", 50)]
    filled = gr.enrich_payloads([payload], search_fn=lambda q: hits)
    assert filled == 1
    assert payload["github_url"] == "https://github.com/u/attention-is-all-you-need"
    score, reasons = score_entry(payload, 0, now_year=2017)
    assert any("GitHub" in r for r in reasons)
