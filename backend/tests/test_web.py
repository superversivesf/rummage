"""Serving the client: the API routes must keep winning over the static mount,
and an unknown path must return the app rather than a 404."""

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _app(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>Rummage</title>")
    (web / "app.js").write_text("console.log('ok')")
    settings = Settings(
        data_dir=tmp_path / "data",
        jwt_secret="test-secret-0123456789abcdef0123456789",
        web_dist_dir=str(web),
    )
    return create_app(settings)


def test_root_serves_the_client(tmp_path):
    client = TestClient(_app(tmp_path))
    assert "Rummage" in client.get("/").text


def test_unknown_path_falls_back_to_the_client(tmp_path):
    client = TestClient(_app(tmp_path))
    response = client.get("/library/deep/link")
    assert response.status_code == 200
    assert "Rummage" in response.text


def test_api_routes_are_not_shadowed_by_the_mount(tmp_path):
    client = TestClient(_app(tmp_path))
    assert client.get("/health").json() == {"status": "ok"}
    # An unauthenticated API call is a 401, not the app's HTML.
    assert client.get("/recipes").status_code == 401
