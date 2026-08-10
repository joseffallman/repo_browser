from unittest.mock import Mock, patch

from flask import get_flashed_messages


def test_home_page(test_app):
    """Test that the home page loads correctly."""
    response = test_app.get("/")
    assert response.status_code == 200
    assert b"Hantera dina projekt med enkelhet." in response.data


def test_protected_routes(test_app):
    """Test that protected routes are inaccessible without authentication."""
    response = test_app.get("/repos")
    messages = get_flashed_messages()
    assert len(messages) == 1
    assert messages[0] == "Något gick fel vid hämtning av repositories: 'oauth_token'"
    assert response.status_code == 302


def test_login(test_app, requests_mock):
    """Test the login process."""
    requests_mock.post(
        "https://gitea_instance_url/api/v1/user", json={"token": "fake_token"}
    )
    response = test_app.get(
        "/login", query_string={"username": "user", "password": "pass"}
    )
    assert response.status_code == 302  # Expect redirect after login
    assert (
        "/login/oauth/authorize?response_type=code&client_id="
        in response.headers["Location"]
    )
    assert "scope=repository+admin" in response.headers["Location"]


@patch("src.app.OAuth2Session")
def test_repo_contents(oauth2session, test_app):
    """Test that file and folders show up on repo content."""

    # Skapa en mock-respons för .get() metoden
    mock_response = Mock()
    mock_response.json.return_value = [
        {"type": "file", "name": "file.txt"},
        {"type": "file", "name": ".gitignore"},
        {"type": "dir", "name": "foldername"},
        {"type": "dir", "name": ".secrets"},
    ]
    mock_response.raise_for_status = (
        Mock()
    )  # Gör så att raise_for_status inte gör något

    # Ställ in mock-objektet så att det returnerar mock-responsen
    mock_oauth2 = Mock()
    mock_oauth2.get.return_value = mock_response
    oauth2session.return_value = mock_oauth2

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = "tester"

    response = test_app.get("/repo/user/repo/contents/file")
    messages = get_flashed_messages()
    assert len(messages) == 0
    assert response.status_code == 200
    assert b'data-filepath="file/file.txt"' in response.data
    assert b'data-filepath="file/.gitignore"' not in response.data
    assert (
        b'href="/repo/user/repo/contents/file/foldername">foldername</a>'
        in response.data
    )
    assert (
        b'href="/repo/user/repo/contents/file/.secrets">.secrets</a>'
        not in response.data
    )


def test_contents_json_uses_git_tree_and_paginates(oauth2session, test_app):
    """The contents JSON endpoint should return tree entries with pagination metadata."""

    mock_tree_response = Mock()
    mock_tree_response.json.return_value = {
        "tree": [
            {"type": "blob", "path": "folder/file.txt", "size": 12, "sha": "a1"},
            {"type": "tree", "path": "folder/subdir", "size": 0, "sha": "b2"},
            {"type": "blob", "path": "folder/project.crd", "size": 34, "sha": "c3"},
            {"type": "blob", "path": "folder/other.txt", "size": 21, "sha": "d4"},
        ]
    }
    mock_tree_response.raise_for_status = Mock()

    mock_oauth2 = Mock()
    mock_oauth2.get.return_value = mock_tree_response
    oauth2session.return_value = mock_oauth2

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = "tester"

    response = test_app.get(
        "/repo/user/repo/contents_json?path=folder&sha=HEAD&page=1&per_page=2"
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["path"] == "folder"
    assert data["sha"] == "HEAD"
    assert data["page"] == 1
    assert data["per_page"] == 2
    assert data["has_more"] is True
    assert len(data["entries"]) == 2
    assert data["entries"][0]["name"] == "subdir"
    assert data["entries"][1]["name"] == "file.txt"


def test_upload_modal_has_drag_and_drop_zone(oauth2session, test_app):
    """The upload modal should expose a drag-and-drop area for selecting files."""

    mock_response = Mock()
    mock_response.json.return_value = []
    mock_response.raise_for_status = Mock()

    mock_oauth2 = Mock()
    mock_oauth2.get.return_value = mock_response
    oauth2session.return_value = mock_oauth2

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = "tester"

    response = test_app.get("/repo/user/repo/contents/file")

    assert response.status_code == 200
    assert b'id="uploadDropzone"' in response.data
    assert "Dra och släpp filer här".encode("utf-8") in response.data


def test_recent_projects_returns_latest_unique_rw5_files(oauth2session, test_app):
    """Recent-project endpoint should return the newest unique RW5 files."""

    commits_response = Mock()
    commits_response.json.return_value = [
        {
            "sha": "a1",
            "commit": {"author": {"date": "2024-01-10T00:00:00Z"}},
            "files": [
                {"filename": "latest.rw5"},
                {"filename": "notes.txt"},
                {"filename": "latest.rw5"},
            ],
        },
        {
            "sha": "b2",
            "commit": {"author": {"date": "2024-01-09T00:00:00Z"}},
            "files": [
                {"filename": "older.rw5"},
                {"filename": "latest.rw5"},
            ],
        },
        {
            "sha": "c3",
            "commit": {"author": {"date": "2024-01-08T00:00:00Z"}},
            "files": [{"filename": "another.rw5"}],
        },
    ]
    commits_response.raise_for_status = Mock()

    mock_oauth2 = Mock()
    mock_oauth2.get.return_value = commits_response
    oauth2session.return_value = mock_oauth2

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "tester"}

    response = test_app.get("/repo/user/repo/recent_projects")

    assert response.status_code == 200
    data = response.get_json()
    assert [item["filename"] for item in data["projects"]] == [
        "latest.rw5",
        "older.rw5",
        "another.rw5",
    ]


@patch("src.app.requests.get")
@patch("src.app.OAuth2Session")
def test_admin_user_tokens_page_shows_token_details(
    oauth2session, requests_get, test_app
):
    """Admin should be able to open a user and see tokens from the Gitea API."""

    tokens_response = Mock()
    tokens_response.json.return_value = [
        {
            "name": "Test Token",
            "last_used": "2024-12-01T12:00:00Z",
            "scopes": ["repo", "write:package"],
            "token_last_eight": "abcdef1234",
        },
        {
            "name": "Legacy Token",
            "last_used": None,
            "scopes": ["repo"],
            "token_last_eight": "9876543210",
        },
    ]
    tokens_response.raise_for_status = Mock()
    requests_get.return_value = tokens_response

    mock_oauth2 = Mock()
    mock_oauth2.get.return_value = tokens_response
    oauth2session.return_value = mock_oauth2

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "admin", "is_admin": True}
        session["gitea_admin_username"] = "admin"
        session["gitea_admin_password"] = "secret"

    response = test_app.get("/admin/users/alice/tokens")

    assert response.status_code == 200
    assert b"alice" in response.data.lower()
    assert b"Test Token" in response.data
    assert b"repo" in response.data
    assert b"abcdef1234" in response.data


def test_admin_basic_auth_store_and_login_flow(test_app):
    """Admin should be able to store their Gitea basic-auth in the session."""

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "admin", "is_admin": True}

    response = test_app.post(
        "/admin/token-login",
        data={"username": "admin", "password": "super-secret"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/admin_dashboard"

    with test_app.session_transaction() as session:
        assert session["gitea_admin_username"] == "admin"
        assert session["gitea_admin_password"] == "super-secret"


def test_admin_user_tokens_requires_basic_auth_session(test_app):
    """Token requests should be blocked until the admin has entered Gitea credentials."""

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "admin", "is_admin": True}

    response = test_app.get("/admin/users/alice/tokens", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "/admin/token-login"


@patch("src.app.requests.post")
@patch("src.app.requests.get")
@patch("src.app.OAuth2Session")
def test_admin_user_can_create_token_for_selected_user(
    oauth2session, requests_get, requests_post, test_app
):
    """Admin should be able to create a token for another user with selected scopes."""

    existing_tokens_response = Mock()
    existing_tokens_response.json.return_value = []
    existing_tokens_response.raise_for_status = Mock()
    requests_get.return_value = existing_tokens_response

    created_token_response = Mock()
    created_token_response.json.return_value = {
        "name": "Bot token",
        "sha1": "abc123def4567890",
        "scopes": ["read:repository", "write:issue"],
    }
    created_token_response.raise_for_status = Mock()
    requests_post.return_value = created_token_response

    oauth2session.return_value = Mock()

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "admin", "is_admin": True}
        session["gitea_admin_username"] = "admin"
        session["gitea_admin_password"] = "secret"

    response = test_app.post(
        "/admin/users/alice/tokens",
        data={
            "token_name": "Bot token",
            "scope_read_repository": "on",
            "scope_write_issue": "on",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/admin/users/alice/tokens"

    requests_post.assert_called_once()
    payload = requests_post.call_args.kwargs["json"]
    assert payload["name"] == "Bot token"
    assert "read:repository" in payload["scopes"]
    assert "write:issue" in payload["scopes"]


@patch("src.app.requests.delete")
@patch("src.app.requests.get")
@patch("src.app.OAuth2Session")
def test_admin_user_can_delete_token_for_selected_user(
    oauth2session, requests_get, requests_delete, test_app
):
    """Admin should be able to delete a token for another user by its id."""

    existing_tokens_response = Mock()
    existing_tokens_response.json.return_value = [
        {"id": 42, "name": "Old token", "scopes": ["read:repository"]}
    ]
    existing_tokens_response.raise_for_status = Mock()
    requests_get.return_value = existing_tokens_response

    delete_response = Mock()
    delete_response.raise_for_status = Mock()
    requests_delete.return_value = delete_response

    oauth2session.return_value = Mock()

    with test_app.session_transaction() as session:
        session["oauth_token"] = "fake-token"
        session["user"] = {"login": "admin", "is_admin": True}
        session["gitea_admin_username"] = "admin"
        session["gitea_admin_password"] = "secret"

    response = test_app.post(
        "/admin/users/alice/tokens/42/delete",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/admin/users/alice/tokens"

    requests_delete.assert_called_once()
    assert (
        requests_delete.call_args.args[0]
        == "https://gitea_instance_url/api/v1/users/alice/tokens/42"
    )
    assert requests_delete.call_args.kwargs["auth"] == ("admin", "secret")
