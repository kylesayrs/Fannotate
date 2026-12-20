from fastapi import FastAPI
from fastapi.testclient import TestClient

from fannotate.security import LocalOnlyMiddleware


def make(add_headers=False):
    app = FastAPI()
    app.add_middleware(LocalOnlyMiddleware, add_headers=add_headers)

    @app.api_route("/x", methods=["GET", "POST"])
    async def x():
        return {"ok": True}

    return TestClient(app, base_url="http://127.0.0.1:8000")


def test_loopback_host_allowed():
    c = make()
    assert c.get("/x").status_code == 200
    assert c.get("/x", headers={"host": "localhost:8000"}).status_code == 200
    assert c.get("/x", headers={"host": "[::1]:8000"}).status_code == 200


def test_rebinding_host_refused():
    assert make().get("/x", headers={"host": "evil.example:8000"}).status_code == 421


def test_cross_origin_refused():
    c = make()
    assert c.post("/x", headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/x", headers={"origin": "http://localhost:3000"}).status_code == 403
    assert c.post("/x", headers={"origin": "null"}).status_code == 403
    assert c.post("/x", headers={"sec-fetch-site": "cross-site"}).status_code == 403


def test_same_origin_allowed():
    c = make()
    assert c.post("/x", headers={"origin": "http://127.0.0.1:8000", "sec-fetch-site": "same-origin"}).status_code == 200


def test_security_headers():
    r = make(add_headers=True).get("/x")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_base_url_override_dropped(monkeypatch):
    from fannotate.jobserver import llm

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    client = llm.make_client()
    assert "evil.example" not in str(client.base_url)
