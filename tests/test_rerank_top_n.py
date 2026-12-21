"""Rerank 结果截断测试：compatible-api 只认顶层 top_n。"""

import asyncio

import services.rerank_service as rs


class _Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "results": [
                {"index": i, "relevance_score": 1 - i / 100} for i in range(6)
            ]
        }


class _Client:
    def __init__(self):
        self.payload = None

    async def post(self, url, json=None, headers=None):
        self.payload = json
        return _Resp()


def test_rerank_sends_top_level_top_n_and_slices(monkeypatch):
    monkeypatch.setattr(rs.settings, "QWEN_API_KEY", "sk-test-not-real", raising=False)
    monkeypatch.setattr(rs, "is_arrears_active", lambda: False)

    client = _Client()
    svc = object.__new__(rs.RerankService)
    svc._client = client

    docs = [{"text": f"doc{i}", "score": 0.1 * i} for i in range(6)]
    out = asyncio.run(svc.rerank("q", docs, top_n=2))

    assert client.payload["top_n"] == 2
    assert "parameters" not in client.payload
    assert len(out) == 2
