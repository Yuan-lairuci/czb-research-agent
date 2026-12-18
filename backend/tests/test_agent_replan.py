"""Agent 迭代编排：空结果动态重规划（带上限）、前序发现论文带入后续工具。"""
from __future__ import annotations

import asyncio
import json

from app.services.agent import ResearchAgent
from app.services.rag_qa import REFUSAL_TEXT


class SeqChat:
    """按调用顺序返回预设回复，耗尽后回空计划。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return self.replies.pop(0) if self.replies else "[]"


def _hit(cid, paper_id="p1", score=0.5):
    chunk = {"chunk_id": cid, "paper_id": paper_id, "page_no": 1, "text": "文本 " + cid}
    return {"chunk": chunk, "score": score}


class Engine:
    def __init__(self, chat, hits=None):
        self.chat = chat
        self._hits = hits or []
        self.synth_chunks = None

    async def _retrieve_smart(self, question, top_k, history, paper_ids):
        return [h["chunk"] for h in self._hits], list(self._hits)

    async def synthesize_stream(self, question, chunks, hits, history=None):
        self.synth_chunks = chunks
        yield {"type": "delta", "delta": "答"}
        yield {"type": "done", "answer": "答 [S1]", "sources": [], "verified": True}


def _run(agent, question="问题"):
    async def go():
        return [ev async for ev in agent.ask_stream(question)]

    return asyncio.run(go())


def test_replan_after_empty_result():
    """首轮查空 → 重规划换查询 → 命中作答。"""
    plan = json.dumps([{"tool": "rag_search", "query": "bad", "detail": "首轮"}])
    replan = json.dumps([{"tool": "rag_search", "query": "good", "detail": "换查询"}])
    calls = []

    async def tool(q):
        calls.append(q)
        if q == "good":
            h = _hit("c1")
            return {"note": None, "chunks": [h["chunk"]], "hits": [h], "summary": "命中 1 块"}
        return {"note": None, "chunks": [], "hits": [], "summary": "命中 0 块"}

    engine = Engine(SeqChat([plan, replan]))
    events = _run(ResearchAgent(engine, tools={"rag_search": tool}))
    assert calls == ["bad", "good"]
    done = events[-1]
    assert done["type"] == "done" and done["answer"] == "答 [S1]"
    assert any("重规划" in str(t.get("detail", "")) for t in done["thoughts"])


def test_replan_caps_and_terminates():
    """永远查空时重规划有上限（总步数 ≤5），不死循环，终局诚实拒答。"""
    plan = json.dumps([{"tool": "rag_search", "query": "bad", "detail": "首轮"}])
    calls = []

    async def tool(q):
        calls.append(q)
        return {"note": None, "chunks": [], "hits": [], "summary": "命中 0 块"}

    engine = Engine(SeqChat([plan]))  # 后续 chat 都回 "[]"？不——回同一 plan
    chat = SeqChat([])
    chat.replies = [plan] * 10
    engine.chat = chat
    events = _run(ResearchAgent(engine, tools={"rag_search": tool}))
    assert len(calls) <= 5
    done = events[-1]
    assert done["type"] == "done" and done["answer"] == REFUSAL_TEXT


def test_discovered_paper_flows_to_reference_lookup(tmp_path):
    """step1 检索发现论文 p1 → step2 参考文献自动限定到 p1（不靠查询词匹配）。"""
    (tmp_path / "p1.json").write_text(
        json.dumps({
            "paper_id": "p1", "title": "Attention Is All You Need", "num_pages": 1,
            "pages": [], "references": [{"index": 1, "raw": "Ref one about RNN"}], "meta": {},
        }),
        encoding="utf-8",
    )
    (tmp_path / "p2.json").write_text(
        json.dumps({
            "paper_id": "p2", "title": "Other Paper", "num_pages": 1,
            "pages": [], "references": [{"index": 1, "raw": "Other ref"}], "meta": {},
        }),
        encoding="utf-8",
    )
    plan = json.dumps([
        {"tool": "rag_search", "query": "find the model", "detail": "定位论文"},
        {"tool": "reference_lookup", "query": "这篇论文的参考文献", "detail": "列参考文献"},
    ])
    engine = Engine(SeqChat([plan]), hits=[_hit("c1", paper_id="p1")])
    engine.parsed_dir = tmp_path
    events = _run(ResearchAgent(engine))
    assert engine.synth_chunks is not None
    texts = [c["text"] for c in engine.synth_chunks]
    assert any("Ref one about RNN" in t for t in texts), texts
    assert not any("Other ref" in t for t in texts), texts
    done = events[-1]
    assert any("沿用前序发现的论文" in str(t.get("detail", "")) for t in done["thoughts"])
