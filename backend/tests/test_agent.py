"""Agent 编排层测试：计划清洗、工具路由、思考事件序列、故障降级（不依赖真实 LLM/网络）。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.services.agent import ResearchAgent, _clean_plan


class StubChat:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class StubEngine:
    def __init__(self, chat=None, hits=None):
        self.chat = chat
        self.parsed_dir = Path(__file__).resolve().parent
        self._hits = hits or []
        self.synth_args = None

    async def _retrieve_smart(self, question, top_k, history, paper_ids):
        return [h["chunk"] for h in self._hits], list(self._hits)

    async def synthesize_stream(self, question, chunks, hits, history=None):
        self.synth_args = (question, chunks, hits, history)
        yield {"type": "delta", "delta": "答"}
        yield {"type": "done", "answer": "答 [S1]", "sources": [], "verified": True}


def _hit(cid, score=0.5):
    chunk = {"chunk_id": cid, "paper_id": "p1", "page_no": 1, "text": "文本 " + cid}
    return {"chunk": chunk, "score": score}


def _collect(agent, question="问题"):
    async def run():
        return [ev async for ev in agent.ask_stream(question)]

    return asyncio.run(run())


def test_clean_plan_parses_fenced_json():
    raw = '```json\n[{"tool": "rag_search", "query": "Llama 2 context window", "detail": "事实检索"}]\n```'
    assert _clean_plan(raw) == [
        {"tool": "rag_search", "query": "Llama 2 context window", "detail": "事实检索"}
    ]


def test_clean_plan_rejects_invalid():
    assert _clean_plan("") is None
    assert _clean_plan("随便说点什么") is None
    assert _clean_plan('[{"tool": "unknown", "query": "x"}]') is None
    assert _clean_plan('[{"tool": "rag_search", "query": ""}]') is None


def test_clean_plan_caps_at_three_steps():
    raw = json.dumps([{"tool": "rag_search", "query": "q%d" % i} for i in range(5)])
    plan = _clean_plan(raw)
    assert plan is not None and len(plan) == 3


def test_thought_frames_and_tool_notes_reach_synthesis():
    chat = StubChat(
        '[{"tool": "rag_search", "query": "beta1", "detail": "事实检索"},'
        ' {"tool": "external_search", "query": "mixture of experts", "detail": "库外补充"}]'
    )
    hits = [_hit("c1", 0.9), _hit("c2", 0.8)]
    engine = StubEngine(chat, hits=hits)
    note_chunk = {
        "chunk_id": "tool:external_search",
        "paper_id": "external",
        "page_no": 0,
        "text": "外部发现",
    }

    async def rag_tool(query):
        return {
            "note": None,
            "chunks": [h["chunk"] for h in hits],
            "hits": list(hits),
            "summary": "语料检索命中 2 块",
        }

    async def ext_tool(query):
        return {
            "note": "外部发现",
            "chunks": [note_chunk],
            "hits": [{"chunk": note_chunk, "score": 0.5}],
            "summary": "外部检索 1 条",
        }

    agent = ResearchAgent(engine, tools={"rag_search": rag_tool, "external_search": ext_tool})
    events = _collect(agent)
    assert [e["type"] for e in events] == [
        "thought", "thought", "thought", "thought", "delta", "done"
    ]
    done = events[-1]
    assert len(done["thoughts"]) == 4
    _, chunks, synth_hits, _ = engine.synth_args
    assert [c["chunk_id"] for c in chunks] == ["c1", "c2", "tool:external_search"]
    assert [h["chunk"]["chunk_id"] for h in synth_hits] == ["c1", "c2", "tool:external_search"]


def test_plan_failure_falls_back_to_single_rag_step():
    chat = StubChat(RuntimeError("llm down"))
    engine = StubEngine(chat, hits=[_hit("c1")])
    calls = []

    async def rag_tool(query):
        calls.append(query)
        return {
            "note": None,
            "chunks": [h["chunk"] for h in engine._hits],
            "hits": list(engine._hits),
            "summary": "命中 1 块",
        }

    agent = ResearchAgent(engine, tools={"rag_search": rag_tool})
    events = _collect(agent, question="Adam 的 beta1 是多少？")
    assert calls == ["Adam 的 beta1 是多少？"]
    assert events[0]["type"] == "thought" and events[0]["tool"] == "rag_search"
    assert events[-1]["type"] == "done"


def test_tool_failure_degrades_and_continues():
    chat = StubChat(
        '[{"tool": "rag_search", "query": "q", "detail": "检索"},'
        ' {"tool": "external_search", "query": "q2", "detail": "外部"}]'
    )
    engine = StubEngine(chat, hits=[_hit("c1")])

    async def rag_tool(query):
        return {
            "note": None,
            "chunks": [h["chunk"] for h in engine._hits],
            "hits": list(engine._hits),
            "summary": "命中 1 块",
        }

    async def ext_tool(query):
        raise OSError("network")

    agent = ResearchAgent(engine, tools={"rag_search": rag_tool, "external_search": ext_tool})
    events = _collect(agent)
    details = [e["detail"] for e in events if e["type"] == "thought"]
    assert any("调用失败" in d for d in details)
    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "答 [S1]"


def test_empty_retrieval_refuses_with_thoughts():
    chat = StubChat('[{"tool": "rag_search", "query": "q", "detail": "检索"}]')
    engine = StubEngine(chat, hits=[])

    async def rag_tool(query):
        return {"note": None, "chunks": [], "hits": [], "summary": "语料检索命中 0 块"}

    agent = ResearchAgent(engine, tools={"rag_search": rag_tool})
    events = _collect(agent)
    done = events[-1]
    assert done["answer"] == "资料中未找到"
    assert done["thoughts"] and events[0]["type"] == "thought"
