# 混合检索与 Agent 编排——实测验证记录

日期：2026-12-18 · 对应评分项：技术深度·检索质量 / Prompt & Guardrails / 编排（Function Calling）

## 一、混合检索（稀疏 BM25 + 稠密向量，加权 RRF 融合）

### 实现
- `backend/app/services/vector_store.py`：新增词法检索 `search_lexical(query, top_k, paper_ids)`——BM25（k1=1.5, b=0.75），分词=ASCII 词（小写化）+ CJK 单字；`NumpyVectorStore` 按变更代数懒重建倒排统计（增量索引自动失效缓存）；接口默认返回 `[]`（Chroma/替身 store 兼容）。
- `backend/app/services/rag_qa.py`：`_retrieve` 稠密+稀疏双路并集后做**加权 RRF 秩融合**（k=60，默认 0.7 稠密 / 0.3 稀疏，环境变量 `QA_FUSION_DENSE_W`/`QA_FUSION_SPARSE_W` 可调）；store 无词法接口时保持原纯稠密分数语义不变。

### 实测（服务器 29 篇文献 / 11746 块真索引）
- BM25 建索引 0.355s（一次性），缓存后查询 **1ms**。
- 稀有符号词查询 `lrate warmup_steps`：公式块（`0a9bff1be357:p7:2`、`bdfaa68d8984:p7:7` 等含 "lrate = ..."）直接命中 **top 1-5**——纯稠密检索该类纯符号公式块曾全局漏检（详见《测试实测证据-官方测试集》q2 残余项）。
- 已知边界：公式块的判别词（lrate/warmup_steps 等符号标识符）不会出现在自然语言查询中，组合式提问（"哪篇论文+什么公式"）在纯 RAG 路径下仍可能排不进前列；该场景由 Agent 编排路径解决（见下）。

### 测试
- `backend/tests/test_hybrid_retrieval.py` 4 用例：分词、BM25 命中+paper_ids 过滤、RRF 翻盘（稀疏独有块压过稠密弱相关块）、无词法接口时分数语义不变（替身 store 兼容）。
- 回归：test_qa_rag + test_qa_chunker + test_agent + test_version_diff + test_graph_metrics 全绿。

## 二、Agent 编排实测（组合式提问）

**提问**（全库不限定）："讲自注意力的那篇经典论文里学习率公式是什么？"

- **UI 实际走的流式端点 /api/qa/ask/stream（Agent 路径）**：规划器拆解出步骤 1 `rag_search`（查询串 "Attention Is All You Need learning rate formula warmup steps"，命中 16 块），最终答出：

  > 讲自注意力的那篇经典论文（即提出 Transformer 的《Attention Is All You Need》，paper_id=0a9bff1be357 及重复出现的 bdfaa68d8984）中，学习率公式为 [S11][S12]：lrate = d_model^-0.5 · min(step_num^-0.5, step_num · warmup_steps^-1.5)

  出处锚点+逐字引文校验通过。
- 非流式 /api/qa/ask（纯 RAG）对同题诚实拒答并指出另一篇文献的 LR(N) 经验式，未编造——符合 Guardrails "未命中不编造" 要求。

## 三、迭代式编排升级（2026-12-18）

- 空结果动态重规划：计划执行完仍无资料时，基于执行轨迹自动生成替代步骤（换工具/换查询），最多 2 次、总步数上限 5，测试覆盖触发/上限/不死循环。
- 前序发现喂下一步：步骤 1 检索发现的论文自动带入后续 reference_lookup/citation_graph（无需查询词命中论文名）。
- 实测（论文参考文献第 3 条+引用上下文）：规划器拆解 reference_lookup(参考文献第 3 条) 与 rag_search(citation context of reference [3]) 两步，答出第 3 条完整条目（Denny Britz et al., CoRR abs/1703.03906, 2017 [S21]）与第 3.2.1 节引用上下文。
