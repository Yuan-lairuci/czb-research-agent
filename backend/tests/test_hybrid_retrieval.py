"""混合检索测试：BM25 词法路 + 稠密/稀疏双路融合。

背景（P0-3 教训回归）：纯符号公式块在稠密向量检索中常排不进 top_k，
稀有精确词靠 BM25 翻盘进入结果集。
"""
from __future__ import annotations

from pathlib import Path

from app.services.rag_qa import RagQAEngine
from app.services.vector_store import NumpyVectorStore, _tokenize_lexical


class StubEmbedder:
    """固定返回同一向量的嵌入替身。"""

    def __init__(self, vec):
        self.vec = vec

    def embed(self, texts):
        return [list(self.vec) for _ in texts]


def _mk_chunk(cid: str, paper: str, text: str) -> dict:
    return {"chunk_id": cid, "paper_id": paper, "page_no": 1, "text": text}


def test_tokenize_ascii_and_cjk():
    toks = _tokenize_lexical("Adam optimizer 学习率 beta1")
    assert "adam" in toks
    assert "optimizer" in toks
    assert "beta1" in toks
    assert "学" in toks and "习" in toks and "率" in toks


def test_store_lexical_rare_term_and_paper_filter(tmp_path: Path):
    store = NumpyVectorStore(tmp_path / "idx")
    chunks = [
        _mk_chunk("a:p1:0", "pa", "Adam optimizer beta1 beta2 training settings"),
        _mk_chunk("b:p1:0", "pb", "florpalonium quuxy symbolic lrate formula"),
        _mk_chunk("c:p1:0", "pa", "neural networks training sequences"),
    ]
    store.add(chunks, [[1.0, 0.0], [0.0, 1.0], [0.7, 0.7]])
    hits = store.search_lexical("florpalonium", top_k=5)
    assert hits and hits[0]["chunk"]["chunk_id"] == "b:p1:0"
    assert hits[0]["score"] > 0
    # paper_ids 过滤
    hits_pa = store.search_lexical("florpalonium", top_k=5, paper_ids=["pa"])
    assert all(h["chunk"]["paper_id"] == "pa" for h in hits_pa)
    assert not any(h["chunk"]["chunk_id"] == "b:p1:0" for h in hits_pa)
    # 无词命中返回空
    assert store.search_lexical("zzzzunknownzz", top_k=5) == []


def test_fusion_lifts_lexical_only_chunk(tmp_path: Path):
    """稀疏路独有的块（公式块场景）必须进入结果并压过稠密弱相关块。"""
    store = NumpyVectorStore(tmp_path / "idx")
    chunks = [
        _mk_chunk("a:p1:0", "pa", "Adam optimizer beta1 beta2 training settings"),
        _mk_chunk("b:p1:0", "pb", "florpalonium quuxy symbolic lrate formula"),
        _mk_chunk("c:p1:0", "pc", "neural networks training sequences"),
    ]
    # 稠密侧 [1,0]：a 满分、c 弱相关、b 零相关
    store.add(chunks, [[1.0, 0.0], [0.0, 1.0], [0.3, 0.95]])
    engine = RagQAEngine(store=store, embedder=StubEmbedder([1.0, 0.0]))
    out_chunks, hits = engine._retrieve("florpalonium quuxy", top_k=2, history=[], paper_ids=None)
    ids = [c["chunk_id"] for c in out_chunks]
    # b 被稀疏路翻盘进结果
    assert "b:p1:0" in ids
    # RRF 融合排序：b（稀疏第1+稠密第3）应压过纯稠密弱相关块 c（稠密第2）
    assert ids.index("b:p1:0") < ids.index("c:p1:0")
    # 分数单调降序
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)


def test_dense_only_store_scores_unchanged():
    """store 无词法接口时走纯稠密路径，分数不被 0.7 重缩放（兼容替身 store）。"""

    class FakeStore:
        def query(self, vector, top_k=5, paper_ids=None):
            return [
                {"chunk": _mk_chunk("x:p1:0", "px", "alpha beta"), "score": 0.9},
                {"chunk": _mk_chunk("y:p1:0", "px", "gamma delta"), "score": 0.4},
            ]

    engine = RagQAEngine(store=FakeStore(), embedder=StubEmbedder([1.0]))
    out_chunks, hits = engine._retrieve("alpha", top_k=1, history=[], paper_ids=None)
    assert [c["chunk_id"] for c in out_chunks] == ["x:p1:0", "y:p1:0"]
    assert [h["score"] for h in hits] == [0.9, 0.4]
