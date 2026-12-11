import os
import shutil
import subprocess
import pytest

from models.booksim_git import (
    checkout_branch,
    delete_branch,
    ensure_branch_for_edit,
    extract_booksim_source_user,
    get_git_status,
    init_user_booksim,
    rename_branch,
)
from paths import get_project_root


@pytest.fixture
def isolated_git_user(tmp_path, monkeypatch):
    """Provides a unique username whose logs/<username>/booksim folder is cleaned up after tests."""
    username = f"git_test_{os.getpid()}"
    user_dir = os.path.join(get_project_root(), "logs", username)
    if os.path.exists(user_dir):
        shutil.rmtree(user_dir)
    yield username
    if os.path.exists(user_dir):
        shutil.rmtree(user_dir)


def test_init_user_booksim_creates_main_repo(isolated_git_user):
    repo_dir = init_user_booksim(isolated_git_user)
    assert os.path.isdir(os.path.join(repo_dir, ".git"))
    assert os.path.isfile(os.path.join(repo_dir, ".gitignore"))

    status = get_git_status(isolated_git_user)
    assert status["current_branch"] == "main"
    assert status["is_dirty"] is False
    assert any(b["name"] == "main" and b["is_baseline"] for b in status["branches"])


def test_extract_booksim_source_user_filters_artifacts():
    assert extract_booksim_source_user("logs/alice/booksim/src/router.cpp") == "alice"
    assert extract_booksim_source_user("logs/alice/booksim/.git/HEAD") is None
    assert extract_booksim_source_user("logs/alice/booksim/src/router.o") is None
    assert extract_booksim_source_user("logs/alice/booksim/src/booksim") is None
    assert extract_booksim_source_user("logs/alice/sess1/configs/test.cfg") is None


def test_auto_branch_on_edit_and_checkout_preserves_main(isolated_git_user, monkeypatch):
    repo_dir = init_user_booksim(isolated_git_user)
    target_file = os.path.join(repo_dir, "src", "buffer.cpp")
    with open(target_file, "r", encoding="utf-8") as f:
        original_content = f.read()

    # Stub build_booksim so unit test doesn't invoke full C++ recompile
    monkeypatch.setattr("models.booksim_git.build_booksim", lambda u, clean=False: (True, "ok"))

    # Editing while on main auto-creates a branch and keeps main clean
    with open(target_file, "a", encoding="utf-8") as f:
        f.write("\n// unit-test edit\n")

    res = ensure_branch_for_edit(isolated_git_user, session_title="Mesh Routing Fix")
    assert res["created"] is True
    feature_branch = res["branch"]
    assert feature_branch == "mesh-routing-fix"

    # Subsequent edit on feature branch stays on feature branch
    res2 = ensure_branch_for_edit(isolated_git_user, session_title="Mesh Routing Fix")
    assert res2["created"] is False
    assert res2["branch"] == feature_branch

    # Switching back to main auto-checkpoints feature_branch and restores original file
    switch_main = checkout_branch(isolated_git_user, "main")
    assert switch_main["branch"] == "main"
    assert switch_main["build_success"] is True
    with open(target_file, "r", encoding="utf-8") as f:
        assert f.read() == original_content

    # Switching back to feature branch restores the edit
    switch_feat = checkout_branch(isolated_git_user, feature_branch)
    assert switch_feat["branch"] == feature_branch
    with open(target_file, "r", encoding="utf-8") as f:
        assert "// unit-test edit" in f.read()

    # Rename & delete branch (protecting main)
    renamed = rename_branch(isolated_git_user, feature_branch, "Custom Variant")
    assert renamed["new_name"] == "custom-variant"
    with pytest.raises(ValueError):
        delete_branch(isolated_git_user, "main")

    deleted = delete_branch(isolated_git_user, "custom-variant")
    assert deleted["deleted"] == "custom-variant"
    assert get_git_status(isolated_git_user)["current_branch"] == "main"


def test_git_api_endpoints_and_update_file_trigger(client, auth_headers):
    from routes.auth_routes import get_current_username

    token = auth_headers["Authorization"].split(" ")[1]
    username = get_current_username(token)
    user_dir = os.path.join(get_project_root(), "logs", username)

    try:
        # 1. GET /git/status starts on main
        status_resp = client.get("/git/status", headers=auth_headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["current_branch"] == "main"

        # 2. Updating a BookSim source file via /update-file triggers auto-branch + silent commit
        rel_cpp = f"logs/{username}/booksim/src/booksim.hpp"
        abs_cpp = os.path.join(get_project_root(), rel_cpp)
        with open(abs_cpp, "r", encoding="utf-8") as f:
            orig = f.read()

        upd_resp = client.post(
            "/update-file",
            json={"path": rel_cpp, "content": orig + "\n// api edit\n"},
        )
        assert upd_resp.status_code == 200
        upd_data = upd_resp.json()
        assert upd_data["success"] is True
        assert upd_data["git"]["committed"] is True
        assert upd_data["git"]["created_branch"] is True
        new_branch = upd_data["git"]["branch"]
        assert new_branch != "main"

        # 3. Verify git log on new branch has the commit while main stayed clean
        repo_dir = os.path.join(user_dir, "booksim")
        log_main = subprocess.run(
            ["git", "log", "-1", "--pretty=%s", "main"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        assert log_main.stdout.strip() == "Initial BookSim baseline"
    finally:
        if os.path.exists(user_dir):
            shutil.rmtree(user_dir)

