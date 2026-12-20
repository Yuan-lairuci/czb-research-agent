"""模块四测试：推荐排序（GitHub 加分 / 反馈加权）、by-paper 推荐流、抓取入库。"""

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.paper_models import PaperDB
from app.services.recommend import FeedbackStore, recommend_by_paper, score_entry

CORPUS = Path("D:/deep/czb_assets/testdata/1706.03762v1.pdf")

BASE_PAYLOAD = {
    "paperId": "s2-base",
    "title": "Baseline Paper",
    "abstract": "A baseline.",
    "year": 2020,
    "citationCount": 99,
    "influentialCitationCount": 0,
    "externalIds": {"ArXiv": "2001.00001"},
}


class StubS2:
    def __init__(self, refs=None, cits=None):
        self.refs = refs or []
        self.cits = cits or []

    def get_references(self, paper_id, limit=100):
        return self.refs

    def get_citations(self, paper_id, limit=100):
        return self.cits


class StubArxiv:
    def __init__(self, pdf: bytes, meta=None):
        self.pdf = pdf
        self.meta = meta or {"arxiv_id": "1706.03762v7", "title": "Attention Is All You Need"}

    def download_pdf(self, arxiv_id):
        return self.pdf

    def get_paper(self, arxiv_id):
        return self.meta


def _payload(**kw):
    p = dict(BASE_PAYLOAD)
    p.update(kw)
    return p


def test_score_github_bonus():
    """同参数下带 GitHub 仓库的论文多 GITHUB_BONUS 分。"""
    plain, _ = score_entry(_payload())
    with_gh, reasons = score_entry(
        _payload(externalIds={"Code": "https://github.com/foo/bar"})
    )
    assert round(with_gh - plain, 6) == 0.5
    assert any("GitHub" in r for r in reasons)


def test_score_feedback_weighting():
    """点赞 +1 分、点踩 -1 分（FEEDBACK_WEIGHT=1）。"""
    base, _ = score_entry(_payload())
    liked, reasons_like = score_entry(_payload(), feedback_delta=1)
    disliked, reasons_dislike = score_entry(_payload(), feedback_delta=-1)
    assert round(liked - base, 6) == 1.0
    assert round(disliked - base, 6) == -1.0
    assert any("点赞" in r for r in reasons_like)
    assert any("点踩" in r for r in reasons_dislike)


def test_score_recency_decay():
    """新近度：2024 年论文比 2010 年得分高，其它字段相同。"""
    new, reasons = score_entry(_payload(year=2024), now_year=2025)
    old, _ = score_entry(_payload(year=2010), now_year=2025)
    assert new > old
    assert any("2024" in r for r in reasons)


def _edge(title, *, intent, context, pid, year=2021, cites=50, github=None):
    ext = {"ArXiv": f"19{pid}.00001"}
    if github:
        ext["Code"] = github
    return {
        "paper": {
            "paperId": f"s2-{pid}",
            "title": title,
            "abstract": "abstract",
            "year": year,
            "citationCount": cites,
            "influentialCitationCount": 2,
            "externalIds": ext,
        },
        "contexts": [context],
        "intents": [intent],
    }


def test_by_paper_ranking_and_reasons(tmp_path):
    """by-paper：过滤含金量不足引用、排序、理由、点赞反馈进入打分。"""
    refs = [
        _edge("Perfunctory", intent="background", context="see also", pid="00"),
        _edge("Method Used", intent="methodology", context="we adopt the method of [3]", pid="01"),
        _edge("Has Code", intent="methodology", context="their codebase is reused [4]",
              pid="02", github="https://github.com/x/y"),
    ]
    cits = [
        _edge("Citing Work", intent="background",
              context="the benchmark in this work is widely used in our experiments", pid="03"),
    ]
    store = FeedbackStore(tmp_path / "feedback.db")
    store.record("s2-00", "2100.00001", like=True)  # 被过滤条目的点赞不应影响结果
    store.record("s2-02", None, like=True)  # Has Code 点赞 +1

    resp = recommend_by_paper(
        "2101.00001", top_k=3, s2=StubS2(refs, cits), store=store, now_year=2025
    )

    assert resp.dropped_perfunctory == 1
    assert resp.references_considered == 3
    assert resp.citations_considered == 1
    titles = [r.title for r in resp.recommendations]
    assert "Perfunctory" not in titles
    assert set(titles) == {"Method Used", "Has Code", "Citing Work"}
    # Has Code：GitHub 加分 + 点赞加权，应排第一
    assert titles[0] == "Has Code"
    for rec in resp.recommendations:
        assert rec.reasons, f"{rec.title} 缺少推荐理由"
        assert any("参考文献" in r or "引用" in r for r in rec.reasons)
    rels = {r.title: r.relation for r in resp.recommendations}
    assert rels["Method Used"] == "reference"
    assert rels["Citing Work"] == "citation"


def test_by_paper_top_k_limits(tmp_path):
    """top_k 截断排序后的结果。"""
    refs = [
        _edge(f"Paper {i}", intent="methodology", context="substantive context here for the work",
              pid=f"1{i}", cites=10 * (i + 1))
        for i in range(5)
    ]
    resp = recommend_by_paper("2101.00001", top_k=2, s2=StubS2(refs, []), store=None, now_year=2025)
    assert len(resp.recommendations) == 2
    scores = [r.score for r in resp.recommendations]
    assert scores == sorted(scores, reverse=True)


def test_by_paper_skips_seed_paper(tmp_path):
    """种子论文自身出现在引用列表时不应推荐给自己。"""
    seed = _edge("Seed", intent="methodology", context="self reference kept for test", pid="99")
    seed["paper"]["externalIds"]["ArXiv"] = "2101.00001"
    resp = recommend_by_paper(
        "2101.00001", top_k=5, s2=StubS2([seed], []), store=None, now_year=2025
    )
    assert resp.recommendations == []


def test_fetch_and_ingest_writes_library(tmp_path):
    """抓取 PDF 走模块一入库布局：library/{id}.pdf + parsed/{id}.json + library.db。"""
    from app.services.recommend import fetch_and_ingest

    payload = CORPUS.read_bytes()
    expected_id = hashlib.sha256(payload).hexdigest()[:12]
    resp = fetch_and_ingest("1706.03762v7", arxiv=StubArxiv(payload), data_dir=tmp_path)
    assert resp.parse_status == "parsed"
    assert resp.paper_id == expected_id
    assert resp.num_pages and resp.num_pages > 0
    assert (tmp_path / "library" / f"{expected_id}.pdf").exists()
    assert (tmp_path / "parsed" / f"{expected_id}.json").exists()
    row = PaperDB(tmp_path / "library" / "library.db").get(expected_id)
    assert row is not None and row["sha256"] == hashlib.sha256(payload).hexdigest()

    # 再次抓取同一 PDF → duplicate，不重复入库
    again = fetch_and_ingest("1706.03762v7", arxiv=StubArxiv(payload), data_dir=tmp_path)
    assert again.parse_status == "duplicate"
    assert again.paper_id == expected_id


def test_fetch_dedup_before_download(tmp_path):
    """同 arXiv 基号不同版本再入库：判重在下载前，不触发下载直接 duplicate。

    回归目标：旧实现在下载整篇 PDF（大 PDF 并发时 5~10 分钟）之后才发现重复，
    前端 180s 轮询超时误报"入库解析失败"。
    """
    from app.services.arxiv_client import ArxivError
    from app.services.recommend import fetch_and_ingest

    payload = CORPUS.read_bytes()
    expected_id = hashlib.sha256(payload).hexdigest()[:12]
    fetch_and_ingest("1706.03762v7", arxiv=StubArxiv(payload), data_dir=tmp_path)

    class NoDownloadArxiv:
        def download_pdf(self, arxiv_id):
            raise AssertionError("快速判重不应触发下载")

    for suffix in ("v8", "v1", ""):
        resp = fetch_and_ingest(
            f"1706.03762{suffix}", arxiv=NoDownloadArxiv(), data_dir=tmp_path
        )
        assert resp.parse_status == "duplicate", suffix
        assert resp.paper_id == expected_id

    # 网络层客户端在此路径也不该被构造出问题；显式断言 ArxivError 不可达
    class ExplodingArxiv:
        def download_pdf(self, arxiv_id):
            raise ArxivError("must not download")

    resp = fetch_and_ingest("1706.03762", arxiv=ExplodingArxiv(), data_dir=tmp_path)
    assert resp.parse_status == "duplicate"


def test_fetch_endpoint_async_job_flow(tmp_path):
    """一键入库端点：POST 立即返回 job_id（running），轮询 job 端点取结果。

    回归目标：大 PDF 下载+解析超 60s 时同步长连接被中间设备掐断
    （nginx 499 / TypeError: Failed to fetch）；异步任务+短轮询不受影响。
    """
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.recommend import create_recommend_router

    pdf = CORPUS.read_bytes()
    app = FastAPI()
    app.include_router(
        create_recommend_router(data_dir=tmp_path, s2=StubS2(), arxiv=StubArxiv(pdf))
    )
    client = TestClient(app)

    # 坏 id 同步 400（不进入任务）
    bad = client.post("/api/recommend/fetch", json={"arxiv_id": "not an id!!"})
    assert bad.status_code == 400

    # 未知 job 404
    assert client.get("/api/recommend/fetch/job/nope123").status_code == 404

    # 提交任务 → running，轮询到 done 且带 FetchResponse 结果
    r = client.post("/api/recommend/fetch", json={"arxiv_id": "1706.03762v7"})
    assert r.status_code == 200
    body = r.json()
    job_id = body["job_id"]
    assert body["status"] == "running"

    final = None
    for _ in range(150):  # 最多等 15s（全量套件高负载下 5s 偶发不够）
        time.sleep(0.1)
        j = client.get(f"/api/recommend/fetch/job/{job_id}")
        assert j.status_code == 200
        if j.json()["status"] != "running":
            final = j.json()
            break
    assert final is not None, "job did not finish in 5s"
    assert final["status"] == "done", final
    assert final["response"]["parse_status"] == "parsed"
    assert final["response"]["title"]
    assert final["response"]["num_pages"] > 0
