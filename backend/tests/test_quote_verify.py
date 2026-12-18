"""引文校验容错：严格逐字优先，OCR/断行空白差异时空白归一兜底。"""
from app.models.qa_models import SourceOut  # noqa: F401
from app.services.rag_qa import _norm_ws, _verify_sources


def _mk(idx: int, text: str):
    chunk = {"chunk_id": f"p:1:{idx}", "paper_id": "p", "page_no": 1, "text": text}
    hit = {"chunk": chunk, "score": 0.5}
    return chunk, hit


def test_norm_ws_collapses_runs():
    assert _norm_ws("a  b\n\tc   d") == "a b c d"


def test_strict_quote_verifies():
    chunk, hit = _mk(1, "We used the Adam optimizer with beta1 = 0.9.")
    srcs, ok = _verify_sources("x [S1]", {1: "Adam optimizer with beta1"}, [chunk], [hit])
    assert ok and srcs[0].verified


def test_whitespace_variant_quote_verifies():
    """OCR 断行：引文与原文空白不同（换行/多空格）仍应校验通过。"""
    chunk, hit = _mk(1, "lrate = d_model^-0.5 *\n  min(step_num^-0.5,\n  step_num * warmup_steps^-1.5)")
    srcs, ok = _verify_sources(
        "x [S1]", {1: "lrate = d_model^-0.5 * min(step_num^-0.5, step_num * warmup_steps^-1.5)"}, [chunk], [hit]
    )
    assert ok and srcs[0].verified


def test_wrong_quote_still_fails():
    chunk, hit = _mk(1, "the Transformer is a novel architecture")
    srcs, ok = _verify_sources("x [S1]", {1: "LSTM outperforms all baselines"}, [chunk], [hit])
    assert not ok and not srcs[0].verified
