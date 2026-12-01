from src.model import (
    FAVORITES_PLAYLIST_DESCRIPTION,
    FAVORITES_PLAYLIST_NAME,
    PLAYLIST_KIND_FAVORITES,
    Movie,
    Playlist,
    PlaylistMovie,
)


def _missing_plugin_response(client, auth_headers, *, accept_language: str | None = None):
    headers = {**auth_headers, "Accept-Language": accept_language} if accept_language else auth_headers
    return client.get("/system/plugins/does-not-exist", headers=headers)


def test_response_adds_accept_language_vary(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert "accept-language" in response.headers["vary"].lower()


def test_accept_language_header_and_user_preference_precedence(
    client, account_user, auth_headers
):
    english = _missing_plugin_response(client, auth_headers, accept_language="en")
    assert english.status_code == 404
    assert english.json()["error"]["message"] == "Plugin not found"
    assert "accept-language" in english.headers["vary"].lower()

    # 请求间不泄漏语言状态。
    chinese = _missing_plugin_response(client, auth_headers, accept_language="zh-CN")
    assert "未知插件" in chinese.json()["error"]["message"]

    # 用户偏好在无 header 或非法 header 时生效，但显式合法 header 优先。
    account_user.language = "en"
    account_user.save()
    assert (
        _missing_plugin_response(client, auth_headers).json()["error"]["message"]
        == "Plugin not found"
    )
    assert (
        _missing_plugin_response(client, auth_headers, accept_language="zh-TW").json()["error"][
            "message"
        ]
        == "Plugin not found"
    )
    assert (
        "未知插件"
        in _missing_plugin_response(client, auth_headers, accept_language="zh-CN").json()["error"][
            "message"
        ]
    )


def test_playlists_localize_system_names_and_reserve_localized_name(client, auth_headers):
    favorites = Playlist.create(
        kind=PLAYLIST_KIND_FAVORITES,
        name=FAVORITES_PLAYLIST_NAME,
        description=FAVORITES_PLAYLIST_DESCRIPTION,
    )
    custom = Playlist.create(kind="custom", name="我的片单", description="自建列表")
    movie = Movie.create(movie_number="PL-001", title="pl")
    PlaylistMovie.create(playlist=favorites, movie=movie)
    en_headers = {**auth_headers, "Accept-Language": "en"}

    en_list = {item["id"]: item for item in client.get("/playlists", headers=en_headers).json()}
    assert en_list[favorites.id]["name"] == "Favorites"
    assert en_list[favorites.id]["description"] == "Movies you have favorited manually"
    assert en_list[custom.id]["name"] == "我的片单"

    zh_list = {item["id"]: item for item in client.get("/playlists", headers=auth_headers).json()}
    assert zh_list[favorites.id]["name"] == FAVORITES_PLAYLIST_NAME

    detail_playlists = client.get(f"/movies/{movie.movie_number}", headers=en_headers).json()[
        "playlists"
    ]
    assert [(item["name"], item["is_system"]) for item in detail_playlists] == [("Favorites", True)]

    reserved = client.post("/playlists", json={"name": "Favorites"}, headers=en_headers)
    assert reserved.status_code == 409
    assert reserved.json()["error"]["code"] == "playlist_reserved_name"
