from pathlib import Path

from dotenv import dotenv_values
from fastapi.testclient import TestClient

from adbandit.api.app import app
from adbandit.local import make_app, write_settings


def test_page_signs_in_on_this_computer_only() -> None:
    local = TestClient(make_app(), base_url="http://localhost")
    assert "Ad Bandit" in local.get("/").text
    token = local.get("/local/token").json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert local.get("/v1/workspaces", headers=headers).json() == []
    elsewhere = TestClient(make_app(), base_url="http://evil.example")
    assert elsewhere.get("/local/token").status_code == 400


def test_the_deployed_api_has_no_local_sign_in() -> None:
    assert TestClient(app).get("/local/token").status_code == 404


def test_settings_are_asked_once_and_kept_private(tmp_path: Path) -> None:
    path, asked = tmp_path / ".env", []

    def answer(question: str) -> str:
        asked.append(question)
        return "" if question.startswith("Meta") else " pasted-value "

    write_settings(path, answer, answer)
    first = dotenv_values(path)
    assert first["ADBANDIT_GOOGLE_CLIENT_SECRET"] == "pasted-value"
    assert "ADBANDIT_META_APP_ID" not in first
    assert len(asked) == 3, "skipping the Meta ID also skips its secret"
    assert path.stat().st_mode & 0o077 == 0, "only the owner can read it"

    write_settings(path, answer, answer)
    assert len(asked) == 4, "only what is still missing is asked again"
    assert dotenv_values(path) == first
