"""Agent 编排层：Task Planning（任务动态拆解）+ 工具路由（Function Calling）+ 思考过程可视化。

Planner-Executor 架构（对应国赛评分细则「Agent/工作流编排 9%」与「Function Calling 与工具集成 6%」）：

1. Task Planning —— LLM 把复杂问题动态拆解为 1-3 个带工具选择的执行步骤（JSON 计划）；
   计划执行完仍无资料时自动重规划（换工具/换查询词，最多 2 次），实现迭代式动态调整；
2. 工具路由 —— 注册表分派到专家工具：
   - rag_search        语料向量检索（复用引擎跨语言两段式 _retrieve_smart）
   - citation_graph    引用图谱查询（库内论文互引邻域：谁引用了它 / 它引用了谁）
   - reference_lookup  参考文献定位（编号条目 + 引用处上下文）
   - external_search   外部学术 API（Semantic Scholar + arXiv 双源，Function Calling 外部调用）
3. 综合作答 —— 工具发现合成为资料块，沿用 [S#] 出处锚点与逐字引文校验（防幻觉契约不变）。
   前序步骤发现的论文自动带入后续 reference_lookup/citation_graph 步骤（中间结果喂下一步）。

事件契约（在 rag_qa 事件基础上扩展）：
{"type":"thought","step":int,"tool":str,"detail":str}  思考过程帧（前端「Agent 思考过程」可视化）；
{"type":"delta","delta":str}  正文增量；{"type":"done",...,"thoughts":[...]}  收尾（thoughts 全量）。

健壮性：规划失败/普通问题自动退化为单步 rag_search；任何工具异常静默降级为
「工具失败」思考帧后继续——Agent 层不引入新的拒答路径，工具故障不毁掉整轮问答。
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.services.rag_qa import REFUSAL_TEXT, default_parsed_dir

TOOL_NAMES = ("rag_search", "citation_graph", "reference_lookup", "external_search")

_PLAN_PROMPT = """你是科研问答 Agent 的任务规划器（Task Planning）。把用户问题拆解为 1-3 个执行步骤，每个步骤选择一个工具并给出查询串。

可用工具：
- rag_search：论文库语料检索（事实问答、方法细节、实验结果默认用它）
- citation_graph：引用图谱查询（“谁引用了它/它引用了谁/引用关系”类问题）
- reference_lookup：参考文献定位（“第几条参考文献/[n] 对应哪条/参考文献有哪些”）
- external_search：外部学术检索（库外最新进展、“搜一下相关论文”类问题）

规划规则：
1. 普通事实问题只出 1 步 rag_search，查询串用原问题（保留模型名等专有名词原文）。
2. 复杂问题可拆多步但不超过 3 步；查询串尽量用英文关键词或论文英文标题。
3. detail 用一句话（中文）写明这一步的目的。
只输出 JSON 数组，格式：[{"tool":"rag_search","query":"...","detail":"..."}]，不要任何其他文本。
"""

_REPLAN_PROMPT = """你是科研问答 Agent 的任务规划器。上一批执行步骤没有找到任何资料，请基于执行轨迹给出 1 个替代步骤（换工具或换查询关键词），继续查找答案。

可用工具：
- rag_search：论文库语料检索
- citation_graph：引用图谱查询
- reference_lookup：参考文献定位
- external_search：外部学术检索

只输出 JSON 数组（最多 1 个步骤），格式：[{"tool":"...","query":"...","detail":"..."}]，不要任何其他文本。
"""

_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{2,}")
_CITE_NO_RE = re.compile(r"\[(\d+)\]|第\s*(\d+)\s*条")


def _clean_plan(raw: str) -> list[dict[str, str]] | None:
    """计划清洗：剥代码围栏、取 JSON 数组、校验工具名与查询串；无效步骤剔除，全无效返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    text = text.replace("```json", "").replace("```", "")
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    steps: list[dict[str, str]] = []
    for item in data[:3]:
        if not isinstance(item, dict):
            continue
        tool = str(item.get("tool", "")).strip()
        query = str(item.get("query", "")).strip()
        if tool not in TOOL_NAMES or not query:
            continue
        steps.append(
            {
                "tool": tool,
                "query": query[:200],
                "detail": str(item.get("detail", "")).strip()[:120],
            }
        )
    return steps or None


def _match_papers(
    contracts: list[dict[str, Any]], query: str, paper_ids: list[str] | None, limit: int = 3
) -> list[dict[str, Any]]:
    """查询串 → 库内论文匹配：显式 paper_ids 优先，否则按英文标题词重合打分。"""
    if paper_ids:
        by_id = {str(c.get("paper_id")): c for c in contracts}
        got = [by_id[p] for p in paper_ids if p in by_id]
        if got:
            return got[:limit]
    words = {w.lower() for w in _ASCII_WORD_RE.findall(query)}
    if not words:
        return []
    scored: list[tuple[int, dict[str, Any]]] = []
    for c in contracts:
        title = str(c.get("title", "")).lower()
        score = sum(1 for w in words if w in title)
        if score:
            scored.append((score, c))
    scored.sort(key=lambda t: -t[0])
    return [c for _, c in scored[:limit]]


class ResearchAgent:
    """Planner-Executor Agent：任务规划 → 工具路由 → 带溯源综合作答。"""

    def __init__(
        self,
        engine: Any,
        tools: dict[str, Callable[[str], Awaitable[dict[str, Any]]]] | None = None,
    ) -> None:
        self.engine = engine
        self.chat = getattr(engine, "chat", None)
        self._tools = tools

    # ---------------- Task Planning ----------------

    async def _plan(self, question: str, history: list[dict[str, str]]) -> list[dict[str, str]] | None:
        """LLM 任务规划；失败/无 LLM 返回 None（调用方退化为单步 rag_search）。"""
        if self.chat is None:
            return None
        q = question
        if history:
            q = "上一问：" + history[-1]["question"] + "\n本问：" + question
        try:
            raw = await self.chat.chat(
                [{"role": "user", "content": _PLAN_PROMPT + "\n用户问题：" + q}],
                temperature=0,
                max_tokens=300,
            )
        except Exception:
            return None
        return _clean_plan(raw or "")

    async def _replan(
        self, question: str, history: list[dict[str, str]], observations: list[str]
    ) -> list[dict[str, str]]:
        """计划执行完仍无资料时的动态重规划：基于执行轨迹给 1 个替代步骤（失败返回空）。"""
        if self.chat is None:
            return []
        trace = "\n".join(f"- {o}" for o in observations[-6:]) or "（无）"
        try:
            raw = await self.chat.chat(
                [
                    {
                        "role": "user",
                        "content": _REPLAN_PROMPT
                        + f"\n执行轨迹：\n{trace}\n用户问题：{question}",
                    }
                ],
                temperature=0,
                max_tokens=300,
            )
        except Exception:
            return []
        return (_clean_plan(raw or "") or [])[:1]

    # ---------------- 工具实现 ----------------

    def _load_contracts(self) -> list[dict[str, Any]]:
        parsed = Path(getattr(self.engine, "parsed_dir", None) or default_parsed_dir())
        contracts: list[dict[str, Any]] = []
        for path in sorted(parsed.glob("*.json")):
            try:
                contracts.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return contracts

    async def _tool_rag_search(self, query: str, **ctx: Any) -> dict[str, Any]:
        chunks, hits = await self.engine._retrieve_smart(
            query, ctx["top_k"], ctx["history"], ctx["paper_ids"]
        )
        return {"note": None, "chunks": chunks, "hits": hits,
                "summary": f"语料检索命中 {len(hits)} 块"}

    async def _tool_citation_graph(self, query: str, **ctx: Any) -> dict[str, Any]:
        from app.services.graph_build import normalize_title

        contracts = self._load_contracts()
        matched = _match_papers(contracts, query, ctx.get("paper_ids"))
        if not matched:
            return {"note": None, "chunks": [], "hits": [],
                    "summary": "引用图谱：未匹配到库内论文"}
        lines = ["引用图谱查询结果（库内论文互引邻域）："]
        for c in matched:
            title = str(c.get("title") or c.get("paper_id"))
            refs = c.get("references") or []
            lines.append(f"《{title}》参考文献 {len(refs)} 条，前 8 条：")
            for r in refs[:8]:
                lines.append(f"  [{r.get('index')}] {r.get('title') or r.get('raw')}")
            nt = normalize_title(title)
            cited_by: list[str] = []
            for other in contracts:
                if other.get("paper_id") == c.get("paper_id"):
                    continue
                for r in other.get("references") or []:
                    rt = normalize_title(str(r.get("title") or r.get("raw") or ""))
                    if rt and (nt in rt or rt in nt):
                        cited_by.append(str(other.get("title") or other.get("paper_id")))
                        break
            lines.append("库内被引：" + ("、".join(cited_by[:5]) or "（暂无）"))
        note = "\n".join(lines)
        chunk = {"chunk_id": "tool:citation_graph",
                 "paper_id": str(matched[0].get("paper_id", "__tools__")),
                 "page_no": 0, "text": note}
        return {"note": note, "chunks": [chunk], "hits": [{"chunk": chunk, "score": 0.6}],
                "summary": f"引用图谱：匹配 {len(matched)} 篇，输出互引邻域"}

    async def _tool_reference_lookup(self, query: str, **ctx: Any) -> dict[str, Any]:
        from app.services.graph_build import find_citation_context

        contracts = self._load_contracts()
        matched = _match_papers(contracts, query, ctx.get("paper_ids"), limit=1)
        if not matched:
            return {"note": None, "chunks": [], "hits": [],
                    "summary": "参考文献：未匹配到库内论文"}
        c = matched[0]
        refs = c.get("references") or []
        lines = [f"《{c.get('title')}》参考文献清单（共 {len(refs)} 条）："]
        for r in refs[:20]:
            lines.append(f"[{r.get('index')}] {r.get('raw') or r.get('title')}")
        seen: set[int] = set()
        for m in _CITE_NO_RE.finditer(query):
            idx = int(m.group(1) or m.group(2))
            if idx in seen:
                continue
            seen.add(idx)
            try:
                ctx_text = find_citation_context(c, idx)
            except Exception:
                ctx_text = ""
            if ctx_text:
                lines.append(f"引用处上下文（第 {idx} 条）：" + ctx_text[:300])
        note = "\n".join(lines)
        chunk = {"chunk_id": "tool:reference_lookup",
                 "paper_id": str(c.get("paper_id", "__tools__")),
                 "page_no": 0, "text": note}
        return {"note": note, "chunks": [chunk], "hits": [{"chunk": chunk, "score": 0.6}],
                "summary": f"参考文献定位：{len(refs)} 条"}

    async def _tool_external_search(self, query: str, **ctx: Any) -> dict[str, Any]:
        from app.services.recommend import search_merged

        resp = await asyncio.to_thread(search_merged, query, 5)
        items = list(getattr(resp, "items", []) or [])
        lines = [f"外部学术检索（Semantic Scholar + arXiv 双源）共 {len(items)} 条："]
        for it in items[:5]:
            bits = [str(getattr(it, "title", ""))]
            if getattr(it, "year", None):
                bits.append(f"({it.year})")
            if getattr(it, "citation_count", None) is not None:
                bits.append(f"被引 {it.citation_count}")
            abstract = getattr(it, "abstract", None)
            if abstract:
                bits.append(str(abstract)[:180])
            lines.append(" · ".join(bits))
        note = "\n".join(lines)
        chunk = {"chunk_id": "tool:external_search", "paper_id": "external",
                 "page_no": 0, "text": note}
        s2_state = "可用" if getattr(resp, "s2_ok", False) else "降级"
        return {"note": note, "chunks": [chunk], "hits": [{"chunk": chunk, "score": 0.5}],
                "summary": f"外部检索：{len(items)} 条（Semantic Scholar {s2_state}）"}

    # ---------------- 编排主流程 ----------------

    async def _dispatch(self, step: dict[str, str], ctx: dict[str, Any]) -> dict[str, Any]:
        if self._tools is not None:
            fn = self._tools.get(step["tool"])
            if fn is None:
                return {"note": None, "chunks": [], "hits": [],
                        "summary": f"工具 {step['tool']} 未注册"}
            return await fn(step["query"])
        method = getattr(self, "_tool_" + step["tool"])
        return await method(step["query"], **ctx)

    async def ask_stream(
        self,
        question: str,
        paper_ids: list[str] | None = None,
        top_k: int = 5,
        history: list[dict[str, str]] | None = None,
    ):
        """规划 → 工具路由 → 综合作答；事件见模块 docstring。"""
        question = (question or "").strip()
        history = history or []
        thoughts: list[dict[str, Any]] = []

        plan = await self._plan(question, history)
        if plan is None:
            plan = [{"tool": "rag_search", "query": question, "detail": "常规语料检索"}]

        rag_hits: list[dict[str, Any]] = []
        note_chunks: list[dict[str, Any]] = []
        note_hits: list[dict[str, Any]] = []
        observations: list[str] = []
        discovered: list[str] = []
        ctx = {"top_k": top_k, "history": history, "paper_ids": paper_ids}
        queue = list(plan)
        step_no = 0
        replans = 0
        while queue and step_no < 5:
            step = queue.pop(0)
            step_no += 1
            dispatch_ctx = ctx
            scope_note = ""
            if (
                step["tool"] in ("reference_lookup", "citation_graph")
                and not paper_ids
                and discovered
            ):
                dispatch_ctx = {**ctx, "paper_ids": discovered[:3]}
                scope_note = "（沿用前序发现的论文）"
            purpose = step["detail"] or "执行"
            frame = {"type": "thought", "step": step_no, "tool": step["tool"],
                     "detail": purpose + "｜查询：" + step["query"] + scope_note}
            thoughts.append(frame)
            yield frame
            try:
                result = await self._dispatch(step, dispatch_ctx)
            except Exception as exc:
                result = {"chunks": [], "hits": [],
                          "summary": f"{step['tool']} 调用失败（{type(exc).__name__}），已跳过"}
            if result.get("note") is None:
                rag_hits.extend(result.get("hits") or [])
            else:
                note_chunks.extend(result.get("chunks") or [])
                note_hits.extend(result.get("hits") or [])
            for h in result.get("hits") or []:
                pid = str(h["chunk"].get("paper_id") or "")
                if pid and pid not in ("external", "__tools__") and pid not in discovered:
                    discovered.append(pid)
            observations.append(
                f"{step['tool']}({step['query']})→{result.get('summary') or '空'}"
            )
            frame2 = {"type": "thought", "step": step_no, "tool": step["tool"],
                      "detail": str(result.get("summary") or "完成")}
            thoughts.append(frame2)
            yield frame2
            if (
                not (result.get("chunks") or result.get("hits"))
                and not queue
                and replans < 2
                and step_no < 5
            ):
                new_steps = await self._replan(question, history, observations)
                if new_steps:
                    replans += 1
                    for s in new_steps:
                        s["detail"] = "重规划：" + (s.get("detail") or "换策略继续查找")
                    queue.extend(new_steps)

        merged: dict[str, dict[str, Any]] = {}
        for h in rag_hits:
            cid = h["chunk"]["chunk_id"]
            if cid not in merged or h["score"] > merged[cid]["score"]:
                merged[cid] = h
        rag_sorted = sorted(merged.values(), key=lambda h: h["score"], reverse=True)
        chunks = [h["chunk"] for h in rag_sorted] + note_chunks
        hits = rag_sorted + note_hits
        if not chunks:
            yield {
                "type": "done",
                "answer": REFUSAL_TEXT,
                "sources": [],
                "verified": True,
                "thoughts": thoughts,
            }
            return
        async for ev in self.engine.synthesize_stream(question, chunks, hits, history):
            if ev.get("type") == "done":
                ev = {**ev, "thoughts": thoughts}
            yield ev
