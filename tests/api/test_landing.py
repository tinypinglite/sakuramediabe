from src.api.app import create_app


def test_landing_page_default_chinese(client, monkeypatch):
    monkeypatch.setenv("SAKURAMEDIA_BACKEND_VERSION", "v0.17.1")

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert response.headers["cache-control"] == "no-store"
    assert "accept-language" in response.headers["vary"].lower()

    body = response.text
    assert '<html lang="zh-CN">' in body
    assert "后端服务运行中" in body
    assert "请使用客户端连接此服务" in body
    assert "https://tinypinglite.github.io/sakuramedia/zh-CN/download" in body
    assert "https://tinypinglite.github.io/sakuramedia/zh-CN/guide/quick-start" in body
    assert "v0.17.1" in body
    # 防止免鉴权页面意外暴露默认凭据或敏感词。
    assert "account" not in body.lower()
    assert "nsfw" not in body.lower()


def test_landing_page_english_via_accept_language(client, monkeypatch):
    monkeypatch.setenv("SAKURAMEDIA_BACKEND_VERSION", "v0.17.1")

    response = client.get("/", headers={"Accept-Language": "en-US,en;q=0.9"})

    assert response.status_code == 200
    body = response.text
    assert '<html lang="en">' in body
    assert "Backend server is running" in body
    assert "Connect with a SakuraMedia client" in body
    assert "https://tinypinglite.github.io/sakuramedia/download" in body
    assert "https://tinypinglite.github.io/sakuramedia/guide/quick-start" in body


def test_landing_page_excluded_from_openapi():
    paths = create_app().openapi()["paths"]

    assert "/" not in paths
