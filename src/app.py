import base64
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import (
    Flask,
    Response,
    stream_with_context,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_migrate import Migrate
import requests
from requests.exceptions import HTTPError
from requests_oauthlib import OAuth2Session

from config import (
    api_base_url,
    app_url,
    authorization_base_url,
    build_date,
    build_version,
    client_id,
    client_secret,
    login_required,
    token_url,
)
from crd_reader import crd_to_json
from crs_systems import crs_list
from db import db
from fastighet.routes import fastighetsindelning_bp, limiter
from hojd.routes import hojd_bp

from gitea import (
    _prepare_content,
    fetch_artifacts,
    fetch_file_content,
)
from rw5_reader import read_rw5_data
from tasks import edit_file_task
from tasks_routes import tasks_routes

app = Flask(__name__)
app.secret_key = os.getenv("secret_key")
app.register_blueprint(tasks_routes, url_prefix="/api")
app.register_blueprint(fastighetsindelning_bp, url_prefix="/fastighet")
app.register_blueprint(hojd_bp, url_prefix="/hojd")
limiter.init_app(app)

GITEA_TOKEN_SCOPES = [
    "activitypub",
    "admin",
    "issue",
    "misc",
    "notification",
    "organization",
    "package",
    "repository",
    "user",
]


def sanitize_folder_name(name):
    if not name:
        return None
    name = name.strip()
    name = re.sub(r'[\/\\<>:|"|?*]', "", name)
    if not name:
        return None
    return name


# Konfigurera SQLite som databas
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:////app/data/app.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)
with app.app_context():
    # Skapa databasen och tabellerna om de inte redan finns
    from db import TaskTracker  # noqa: F401

    db.create_all()
migrate = Migrate(app, db)


@app.context_processor
def inject_global_variables():
    return {
        "build_date": build_date,
        "build_version": build_version,
    }


@app.route("/")
def home():
    return render_template("home.html")


@app.route("/login")
def login():
    try:
        gitea = OAuth2Session(
            client_id=client_id,
            redirect_uri=f"{app_url}callback",
            scope="repository admin",
        )
        authorization_url, state = gitea.authorization_url(authorization_base_url)

        # Spara state i sessionen så vi kan verifiera efter callback
        session["oauth_state"] = state
        return redirect(authorization_url)
    except Exception as e:
        flash(f"Något gick fel vid inloggning: {e}", "danger")
        return redirect(url_for("home"))


@app.route("/logout")
def logout():
    session.pop("oauth_token", None)  # Ta bort OAuth-token från sessionen
    session.pop("user", None)
    session.pop("gitea_admin_username", None)
    session.pop("gitea_admin_password", None)
    flash("Du har loggat ut.", "primary")
    return redirect(url_for("home"))


@app.route("/callback")
def callback():
    try:
        gitea = OAuth2Session(
            client_id=client_id,
            redirect_uri=f"{app_url}callback",
            state=session["oauth_state"],
        )
        token = gitea.fetch_token(
            token_url, client_secret=client_secret, authorization_response=request.url
        )

        # Spara token i sessionen
        session["oauth_token"] = token
        # session["oauth_token"]["expires_at"] = time.time() + token.get(
        #     "expires_in", 3600
        # )  # Default to 1 hour if not specified
        user_info = gitea.get(f"{api_base_url}/user")
        user_info.raise_for_status()
        session["user"] = user_info.json()
        return render_template("login_popup.html")
        # return redirect(url_for("repos"))
    except HTTPError as http_err:
        flash(f"HTTP-fel vid hämtning av token: {http_err}", "danger")
        return redirect(url_for("home"))
    except Exception as e:
        flash(f"Något gick fel vid autentisering: {e}", "danger")
        return redirect(url_for("home"))


@app.route("/refresh")
def refresh():
    token = session.get("oauth_token")
    if not isinstance(token, dict):
        flash("You need to login first!", "warning")
        return redirect(url_for("home"))

    oauth = OAuth2Session(client_id, token=token)
    new_token = oauth.refresh_token(
        token_url, client_id=client_id, client_secret=client_secret
    )
    session["oauth_token"] = new_token
    return "Token refreshed!"


def is_token_expired():
    token = session.get("oauth_token")
    if not isinstance(token, dict):
        return True

    expires_at = token.get("expires_at")
    if not expires_at:
        return True
    return time.time() > expires_at


def before_request():
    if "user" in session and is_token_expired():
        refresh()


def admin_basic_auth_enabled():
    username = session.get("gitea_admin_username")
    password = session.get("gitea_admin_password")
    return bool(username and password)


def get_admin_basic_auth():
    username = session.get("gitea_admin_username")
    password = session.get("gitea_admin_password")
    if not username or not password:
        return None
    return username, password


@app.route("/admin/token-login", methods=["GET", "POST"])
@login_required
def admin_token_login():
    current_user = session.get("user") or {}
    if not current_user.get("is_admin"):
        flash("Du har inte behörighet att använda admin-tokeninloggning.", "danger")
        return redirect(url_for("admin_dashboard"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        if not username or not password:
            flash("Ange både användarnamn och lösenord för Gitea-admin.", "warning")
            return redirect(url_for("admin_token_login"))

        session["gitea_admin_username"] = username
        session["gitea_admin_password"] = password
        flash("Gitea-admin inloggning sparad i sessionen.", "success")
        return redirect(url_for("admin_dashboard"))

    return render_template(
        "admin_token_login.html",
        is_admin=current_user.get("is_admin"),
        admin_basic_auth_enabled=admin_basic_auth_enabled(),
    )


@app.route("/admin/token-logout")
@login_required
def admin_token_logout():
    current_user = session.get("user") or {}
    if not current_user.get("is_admin"):
        flash(
            "Du har inte behörighet att logga ut från admin-tokeninloggningen.",
            "danger",
        )
        return redirect(url_for("admin_dashboard"))

    session.pop("gitea_admin_username", None)
    session.pop("gitea_admin_password", None)
    flash("Admin Gitea inloggning har rensats från sessionen.", "primary")
    return redirect(url_for("admin_dashboard"))


@app.route("/repos")
def repos():
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        response = gitea.get(api_base_url + "/user/repos")
        response.raise_for_status()
        repos = response.json()
        repo_info = [
            {
                "name": repo["name"],
                "owner": repo["owner"]["login"],
                "full_name": repo["full_name"],
            }
            for repo in repos
        ]

        user_info = session.get("user")

        return render_template(
            "repos.html", repo_infos=repo_info, is_admin=user_info.get("is_admin")
        )

    except HTTPError as http_err:
        flash(f"HTTP-fel vid hämtning av repositories: {http_err}", "danger")
        return redirect(url_for("home"))
    except Exception as e:
        flash(f"Något gick fel vid hämtning av repositories: {e}", "danger")
        return redirect(url_for("home"))


@app.route("/admin_dashboard")
@login_required
def admin_dashboard():
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        current_user = session.get("user") or {}
        if not current_user.get("is_admin"):
            flash("Du har inte behörighet att öppna admin-dashboarden.", "danger")
            return redirect(url_for("repos"))

        # Get the list of all users
        users = gitea.get(f"{api_base_url}/admin/users").json()

    except HTTPError as http_err:
        flash(f"HTTP-fel vid hämtning av repositories: {http_err}", "danger")
        return redirect(url_for("home"))
    except Exception as e:
        flash(f"Något gick fel vid hämtning av repositories: {e}", "danger")
        return redirect(url_for("home"))

    all_user_data = []

    # Loop through users and get the 5 latest commits for each
    for user in users:
        username = user["login"]
        user_name = user.get("full_name") or username
        user_url = user.get("html_url") or ""
        user_lastlogin = user.get("last_login") or "Aldrig"

        activities = gitea.get(
            f"{api_base_url}/users/{username}/activities/feeds?only-performed-by=true&page=1&limit=5"
        ).json()

        user_commits = []

        for activity in activities:
            if activity["op_type"] == "commit_repo":
                activity_content = json.loads(activity["content"])
                commit = activity_content["Commits"][0]
                commit_data = {
                    "repo": activity["repo"]["name"],
                    "owner": activity["repo"]["owner"]["login"],
                    "html_url": activity["repo"]["html_url"],
                    "commit_url": f"{activity['repo']['html_url']}/commit/{commit['Sha1']}",
                    "commit_message": commit["Message"],
                    "commit_date": commit["Timestamp"],
                }
                user_commits.append(commit_data)
                user_name = f"{commit['AuthorName']} ({username})"
                user_url = activity.get("act_user", {}).get("html_url", user_url)
                user_lastlogin = activity.get("act_user", {}).get(
                    "last_login", user_lastlogin
                )

        user_commits = sorted(
            user_commits, key=lambda x: x["commit_date"], reverse=True
        )[:5]

        user_filtered_data = {
            "user_name": user_name,
            "user_login": username,
            "user_url": user_url,
            "user_lastlogin": user_lastlogin,
            "commits": user_commits,
        }

        all_user_data.append(user_filtered_data)

    return render_template(
        "admin_dashboard.html",
        all_user_data=all_user_data,
        is_admin=current_user.get("is_admin"),
        admin_basic_auth_enabled=admin_basic_auth_enabled(),
    )


@app.route("/admin/users/<username>/tokens", methods=["GET", "POST"])
@login_required
def admin_user_tokens(username):
    current_user = session.get("user") or {}
    if not current_user.get("is_admin"):
        flash("Du har inte behörighet att visa tokeninformation.", "danger")
        return redirect(url_for("admin_dashboard"))

    if not admin_basic_auth_enabled():
        flash(
            "Du måste logga in med Gitea-admin-användarnamn och lösenord först.",
            "warning",
        )
        return redirect(url_for("admin_token_login"))

    created_token = None
    created_token_name = None

    if request.method == "POST":
        token_name = (request.form.get("token_name") or "").strip()
        if not token_name:
            flash("Ange ett namn för tokenet innan du skapar det.", "warning")
            return redirect(url_for("admin_user_tokens", username=username))

        selected_scopes = []
        for scope in GITEA_TOKEN_SCOPES:
            if request.form.get(f"scope_read_{scope}") == "on":
                selected_scopes.append(f"read:{scope}")
            if request.form.get(f"scope_write_{scope}") == "on":
                selected_scopes.append(f"write:{scope}")

        if not selected_scopes:
            flash("Välj minst en scope för tokenet.", "warning")
            return redirect(url_for("admin_user_tokens", username=username))

        try:
            before_request()
            username_for_auth, password_for_auth = get_admin_basic_auth()
            response = requests.post(
                f"{api_base_url}/users/{username}/tokens",
                auth=(username_for_auth, password_for_auth),
                json={"name": token_name, "scopes": selected_scopes},
                timeout=20,
            )
            response.raise_for_status()
            payload = response.json() or {}
            created_token = (
                payload.get("sha1")
                or payload.get("token")
                or payload.get("access_token")
                or payload.get("token_value")
                or ""
            )
            created_token_name = token_name
            flash("Token skapades framgångsrikt.", "success")
        except HTTPError as http_err:
            flash(f"HTTP-fel vid skapande av token: {http_err}", "danger")
            if (
                getattr(http_err, "response", None) is not None
                and http_err.response.status_code == 401
            ):
                session.pop("gitea_admin_username", None)
                session.pop("gitea_admin_password", None)
                return redirect(url_for("admin_token_login"))
            return redirect(url_for("admin_user_tokens", username=username))
        except Exception as e:
            flash(f"Något gick fel vid skapande av token: {e}", "danger")
            return redirect(url_for("admin_user_tokens", username=username))

    try:
        before_request()

        username_for_auth, password_for_auth = get_admin_basic_auth()
        response = requests.get(
            f"{api_base_url}/users/{username}/tokens",
            auth=(username_for_auth, password_for_auth),
            timeout=20,
        )
        response.raise_for_status()
        tokens = response.json() or []

        normalized_tokens = []
        for token in tokens:
            scopes = token.get("scopes") or []
            if isinstance(scopes, str):
                scopes = [scopes]
            normalized_tokens.append(
                {
                    "id": token.get("id"),
                    "name": token.get("name") or username,
                    "last_used": token.get("last_used_at") or token.get("last_used"),
                    "scopes": scopes,
                    "token_last_eight": token.get("token_last_eight") or "",
                }
            )

    except HTTPError as http_err:
        flash(f"HTTP-fel vid hämtning av tokens: {http_err}", "danger")
        if (
            getattr(http_err, "response", None) is not None
            and http_err.response.status_code == 401
        ):
            session.pop("gitea_admin_username", None)
            session.pop("gitea_admin_password", None)
            return redirect(url_for("admin_token_login"))
        return redirect(url_for("admin_dashboard"))
    except Exception as e:
        flash(f"Något gick fel vid hämtning av tokens: {e}", "danger")
        return redirect(url_for("admin_dashboard"))

    return render_template(
        "admin_user_tokens.html",
        username=username,
        tokens=normalized_tokens,
        is_admin=current_user.get("is_admin"),
        admin_basic_auth_enabled=admin_basic_auth_enabled(),
        created_token=created_token,
        created_token_name=created_token_name,
        token_scopes=GITEA_TOKEN_SCOPES,
    )


@app.route("/admin/users/<username>/tokens/<int:token_id>/delete", methods=["POST"])
@login_required
def admin_delete_user_token(username, token_id):
    current_user = session.get("user") or {}
    if not current_user.get("is_admin"):
        flash("Du har inte behörighet att ta bort tokeninformation.", "danger")
        return redirect(url_for("admin_dashboard"))

    if not admin_basic_auth_enabled():
        flash(
            "Du måste logga in med Gitea-admin-användarnamn och lösenord först.",
            "warning",
        )
        return redirect(url_for("admin_token_login"))

    try:
        before_request()
        username_for_auth, password_for_auth = get_admin_basic_auth()
        response = requests.delete(
            f"{api_base_url}/users/{username}/tokens/{token_id}",
            auth=(username_for_auth, password_for_auth),
            timeout=20,
        )
        response.raise_for_status()
        flash("Token togs bort framgångsrikt.", "success")
    except HTTPError as http_err:
        flash(f"HTTP-fel vid borttagning av token: {http_err}", "danger")
        if (
            getattr(http_err, "response", None) is not None
            and http_err.response.status_code == 401
        ):
            session.pop("gitea_admin_username", None)
            session.pop("gitea_admin_password", None)
            return redirect(url_for("admin_token_login"))
        return redirect(url_for("admin_user_tokens", username=username))
    except Exception as e:
        flash(f"Något gick fel vid borttagning av token: {e}", "danger")
        return redirect(url_for("admin_user_tokens", username=username))

    return redirect(url_for("admin_user_tokens", username=username))


@app.route("/repo/<owner>/<repo_name>/contents/", defaults={"path": ""})
@app.route("/repo/<owner>/<repo_name>/contents/<path:path>")
@login_required
def repo_content(owner, repo_name, path):
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        api_url = f"{api_base_url}/repos/{owner}/{repo_name}/file-contents"
        # Dela upp path i delar och bygg upp current_paths
        path_parts = path.split("/")
        current_paths = []
        files = []
        temp_path = ""
        sha = ""
        for part in path_parts:
            temp_path = temp_path + "/" + part if temp_path else part
            current_paths.append((temp_path, part))

        if path:
            try:
                json_path = json.dumps({"files": [path]})
                resp = gitea.get(f"{api_url}?body={json_path}")
                resp.raise_for_status()
                files = resp.json()
            except HTTPError as http_err:
                flash(
                    f"HTTP-fel vid hämtning av repository-innehåll: {http_err}",
                    "danger",
                )
                return redirect(url_for("repos"))
            except Exception as e:
                flash(
                    f"Något gick fel vid hämtning av repository-innehåll: {e}", "danger"
                )
                return redirect(url_for("repos"))

            if len(files):
                sha = files[0].get("sha")

        session["owner"] = owner  # Spara ägarnamnet i sessionen

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return render_template(
                "tree_content.html",
                owner=owner,
                repo_name=repo_name,
                path=path,
                sha=sha,
                current_paths=current_paths,
                crs_list=crs_list,
            )
        else:
            return render_template(
                "repo_content.html",
                owner=owner,
                repo_name=repo_name,
                path=path,
                sha=sha,
                current_paths=current_paths,
                crs_list=crs_list,
            )
    except HTTPError as http_err:
        flash(f"HTTP-fel vid hämtning av repository-innehåll: {http_err}", "danger")
        return redirect(url_for("repos"))
    except Exception as e:
        flash(f"Något gick fel vid hämtning av repository-innehåll: {e}", "danger")
        return redirect(url_for("repos"))


@app.route("/repo/<owner>/<repo_name>/download-folder", methods=["GET"])
@login_required
def download_folder(owner, repo_name):

    path = request.args.get("path", "")
    filename = create_archive_filename(path)

    before_request()
    gitea = OAuth2Session(client_id, token=session["oauth_token"])

    try:
        resp = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/archive/main.zip",
            params={"path": path},
            stream=True,
        )
        resp.raise_for_status()

    except HTTPError as http_err:
        flash(f"HTTP-fel vid försök att ladda ned fil: {http_err}", "danger")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )
    except Exception as e:
        flash(f"Fel inträffade vid försök att ladda ned fil: {e}", "danger")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )

    # return jsonify({"archive_url": download_link})
    return Response(
        stream_with_context(resp.iter_content(chunk_size=8192)),
        content_type=resp.headers.get("Content-Type", "application/octet-stream"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def create_archive_filename(path):
    # Ta sista delen av sökvägen
    name = path.rstrip("/").split("/")[-1]

    # Ersätt åäö och byt mellanslag mot _
    replacements = str.maketrans(
        {
            "å": "a",
            "ä": "a",
            "ö": "o",
            "Å": "A",
            "Ä": "A",
            "Ö": "O",
            " ": "_",
        }
    )

    name = name.translate(replacements)

    # Ta bort allt utom bokstäver och siffror
    name = re.sub(r"[^a-zA-Z0-9_]", "", name)

    # Fallback om namnet blev tomt
    if not name:
        name = "archive"

    # Max 13 tecken
    name = name[:13]

    # Lägg till tid
    timestamp = datetime.now(ZoneInfo("Europe/Stockholm")).strftime("%H%M%S")

    return f"{name}_{timestamp}.zip"


@app.route("/repo/<owner>/<repo_name>/download-artifacts", methods=["GET"])
@login_required
def download_artifacts(owner, repo_name):

    artifact_id = request.args.get("artifact_id", "")
    artifact_name = request.args.get("artifact_name", "export")
    filename = artifact_name + ".zip"

    before_request()
    gitea = OAuth2Session(client_id, token=session["oauth_token"])

    try:
        resp = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/actions/artifacts/{artifact_id}/zip",
            stream=True,
        )
        resp.raise_for_status()

    except HTTPError as http_err:
        flash(f"HTTP-fel vid försök att ladda ned fil: {http_err}", "danger")
        return redirect(url_for("repos"))
    except Exception as e:
        flash(f"Fel inträffade vid försök att ladda ned fil: {e}", "danger")
        return redirect(url_for("repos"))

    # return jsonify({"archive_url": download_link})
    return Response(
        stream_with_context(resp.iter_content(chunk_size=8192)),
        content_type=resp.headers.get("Content-Type", "application/octet-stream"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/repo/<repo_name>/create_folder", methods=["POST"])
@login_required
def create_folder(repo_name):
    folder_name = request.form.get("folder_name")
    path = request.form.get("path", "")
    owner = request.form.get("owner", "")

    folder_name = sanitize_folder_name(folder_name)
    if not folder_name:
        flash("Ogiltigt mappnamn.", "warning")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )

    full_path = f"{path}/{folder_name}".lstrip("/")
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        # Skicka en tom fil för att skapa en ny mapp (en tom README.md fil t.ex.)
        data = {
            "message": f"Create folder {full_path}",
            "content": "",
            "branch": "main",  # Här specificerar vi huvudgrenen, anpassa efter behov
        }
        response = gitea.post(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{full_path}/.gitkeep",
            json=data,
        )
        response.raise_for_status()

        if response.status_code == 201:
            flash("Mappen skapades framgångsrikt.", "success")
    except HTTPError as http_err:
        flash(f"HTTP-fel vid skapande av mapp: {http_err}", "danger")
        print(response.json())
    except Exception as e:
        flash(f"Något gick fel vid skapande av mapp: {e}", "danger")

    return redirect(
        url_for("repo_content", owner=owner, repo_name=repo_name, path=full_path)
    )


@app.route("/repo/<repo_name>/upload_file", methods=["POST"])
@login_required
def upload_file(repo_name):
    uploaded_file = request.files.get("file")
    path = request.form.get("path", "")
    owner = request.form.get("owner", "")
    branch = request.form.get("branch", "main")  # Standardgren är 'main'

    if not uploaded_file:
        flash("Ingen fil vald.", "warning")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )

    file_content = uploaded_file.read()  # Läser filens innehåll
    file_name = uploaded_file.filename
    full_path = f"{path}/{file_name}".lstrip("/")

    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        # Kontrollera om filen redan finns
        get_response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{full_path}",
            params={"ref": branch},
        )

        if get_response.status_code == 200:
            flash(
                "En fil med detta namn finns redan på den angivna platsen.", "warning"
            )
            return redirect(
                url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
            )

        encoded_content = base64.b64encode(file_content).decode("utf-8")

        data = {
            "message": f"Add file {full_path}",
            "content": encoded_content,
            "branch": branch,
        }

        response = gitea.post(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{full_path}",
            json=data,
        )
        response.raise_for_status()

        if response.status_code == 201:
            flash("Filen skapades framgångsrikt.", "success")
        else:
            flash("Något gick fel vid uppladdning av filen.", "danger")
    except HTTPError as http_err:
        error_detail = response.json().get("message", str(http_err))
        flash(f"HTTP-fel vid uppladdning av fil: {error_detail}", "danger")
    except Exception as e:
        flash(f"Något gick fel vid uppladdning av fil: {e}", "danger")

    return redirect(
        url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
    )


def fetch_file_info(owner, repo_name, path):
    """
    Hämtar information om en fil från Gitea API.
    """
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        # Hämta den befintliga filinformationen
        response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{path}"
        )
        response.raise_for_status()
        file_data = response.json()
        return file_data
    except HTTPError as http_err:
        raise http_err
    except Exception as e:
        raise e


def find_settings_file(
    owner, repo_name, path, setting, max_levels=3
) -> tuple[str, str]:
    """Letar efter settings.ini filen i denna mapp eller tre våningar upp.
    Returnerar tuple med settings.ini path och defaultCrs värde, annars tom sträng."""
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])
        current_path = path
        projectsSettings_path = ""
        for _ in range(max_levels):
            settings_path = os.path.join(current_path, "settings.ini")
            # Kontrollera om filen existerar
            response = gitea.get(
                f"{api_base_url}/repos/{owner}/{repo_name}/contents/{settings_path}"
            )

            if response.status_code == 200 and current_path == path:
                projectsSettings_path = settings_path

            crs = check_crs_in_settings(response, setting)
            if crs is not None:
                return projectsSettings_path, crs.rstrip("\\n")
            # Gå en nivå upp
            current_path = os.path.dirname(current_path)
        return projectsSettings_path, ""

    except HTTPError as http_err:
        raise http_err
    except Exception as e:
        raise e


def check_crs_in_settings(response, setting) -> str | None:
    """Kontrollerar om settings.ini innehåller defaultCrs= och returnerar crs."""

    if response.status_code != 200:
        return None

    # Hämta och avkoda filens innehåll
    file_data = response.json()
    file_content = base64.b64decode(file_data["content"]).decode(
        "utf-8", errors="ignore"
    )
    match = re.search(rf"{setting}=([^\s]+)", file_content)
    return match.group(1) if match else None


@app.route("/repo/<owner>/<repo_name>/check_file_exists", methods=["GET"])
@login_required
def check_file_exists(owner, repo_name):
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "Ingen fil angiven."}), 400

    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        # Kontrollera om filen redan finns
        response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{path}"
        )

        if response.status_code == 200:
            return jsonify({"exists": True})
        else:
            return jsonify({"exists": False})
    except HTTPError as http_err:
        if http_err.response.status_code == 404:
            return jsonify({"exists": False})
        return jsonify({"error": f"HTTP-fel: {http_err}"}), 500
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


@app.route("/repo/<owner>/<repo_name>/get_file_content", methods=["GET"])
@login_required
def get_file_content(repo_name, owner):
    path = request.args.get("path", "")
    editProject = request.args.get("editProject", "")
    editProject = editProject.lower() == "true"
    sha = ""
    artifacts = []
    if not path:
        return jsonify({"error": "Ingen fil angiven."}), 400

    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])
        # Hämta innehållet för den begärda filen
        _, file_content = fetch_file_content(gitea, owner, repo_name, path)

        # Kontrollera om filen är en CRD-fil
        if editProject or path.endswith(".crd"):
            # Konvertera CRD-filens innehåll till JSON
            file_content_json = crd_to_json(file_content)

            # Hämta .rw5-filens innehåll
            rw5_path = path.replace(".crd", ".rw5")
            _, rw5_content = fetch_file_content(gitea, owner, repo_name, rw5_path)

            # Bearbeta innehållet i .rw5-filen
            rw5_result = read_rw5_data(rw5_content.decode("utf-8", errors="ignore"))

            # Hämtar inställningar från settings.ini filen
            proj_settings_path, settingsCRS = find_settings_file(
                owner, repo_name, os.path.dirname(path), "defaultCrs"
            )

            # Hämta artifacts om det finns några
            artifacts = fetch_artifacts(gitea, owner, repo_name, rw5_path)

            # Returnera båda resultaten
            return jsonify(
                {
                    "content": file_content_json,
                    "info": rw5_result,
                    "settings": {
                        "proj_settings_path": proj_settings_path,
                        "settingsCRS": settingsCRS,
                    },
                    "artifacts": artifacts,
                }
            )
        else:
            # För icke-CRD-filer, returnera innehållet som text
            file_content = file_content.decode("utf-8", errors="ignore")
            return jsonify({"content": file_content})
    except HTTPError as http_err:
        return jsonify({"error": f"HTTP-fel: {http_err}"}), 500
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


@app.route("/repo/<owner>/<repo_name>/contents_json", methods=["GET"])
@login_required
def contents_json(owner, repo_name):
    """Returnerar paginerat JSON-innehåll för en specifik mapp via Gitea git trees.
    Params: path, sha, page, per_page
    """
    path = request.args.get("path", "")
    sha = request.args.get("sha", "HEAD")
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    try:
        per_page = int(request.args.get("per_page", 50))
    except ValueError:
        per_page = 50

    per_page = max(1, min(per_page, 500))

    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        tree_resp = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/git/trees/{sha}?recursive=0&page={page}&per_page={per_page}"
        )
        tree_resp.raise_for_status()

        payload = tree_resp.json()
        if isinstance(payload, dict):
            tree_items = payload.get("tree", [])
        elif isinstance(payload, list):
            tree_items = payload
        else:
            tree_items = []

        total = payload.get("total_count", len(tree_items))
        has_more = payload.get("truncated", False)

        if path.endswith("/"):
            current_path = path
        else:
            current_path = f"{path}/"
        entries = []

        for item in tree_items:
            if isinstance(item, str):
                item = {"path": item, "type": "blob", "size": 0, "sha": ""}

            if not isinstance(item, dict):
                continue

            item_path = str(item.get("path", "")).strip()
            item_type = str(item.get("type", "blob"))

            if not item_path or item_type not in {"blob", "tree"}:
                continue

            if item_path.startswith("."):
                continue

            entry = {
                "name": item_path,
                "path": current_path + item_path,
                "type": "dir" if item_type == "tree" else "file",
                "size": item.get("size", 0),
                "sha": item.get("sha", ""),
            }
            entries.append(entry)

        entries.sort(key=lambda item: (item["type"] != "dir", item["name"].lower()))

        return jsonify(
            {
                "entries": entries,
                "total": total,
                "page": page,
                "per_page": per_page,
                "has_more": has_more,
                "sha": sha,
                "path": path,
            }
        )
    except HTTPError as http_err:
        return jsonify({"error": f"HTTP-fel: {http_err}"}), 500
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


@app.route("/repo/<owner>/<repo_name>/recent_projects", methods=["GET"])
@login_required
def recent_projects(owner, repo_name):
    """Return the 10 latest unique .rw5 files from the most recent repo commits."""
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        resp = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/commits",
            params={"stat": False, "verification": False},
        )
        resp.raise_for_status()
        commits = resp.json()

        if not isinstance(commits, list):
            return jsonify({"projects": []})

        seen = set()
        projects = []

        for commit in commits:
            if len(projects) >= 10:
                break
            commit_files = commit.get("files") or []
            date_value = commit.get("created", "")
            for file_entry in commit_files:
                filename = str(file_entry.get("filename") or "").strip()
                if not filename or not filename.lower().endswith(".rw5"):
                    continue
                if filename in seen:
                    continue
                seen.add(filename)

                href = url_for(
                    "repo_content",
                    owner=owner,
                    repo_name=repo_name,
                    path=filename.rsplit("/", 1)[0],
                )

                projects.append(
                    {
                        "filename": filename.rsplit("/", 1)[-1],
                        "path": filename,
                        "date": date_value,
                        "href": href,
                    }
                )
                if len(projects) >= 10:
                    break

        return jsonify({"projects": projects})
    except HTTPError as http_err:
        return jsonify({"error": f"HTTP-fel: {http_err}"}), 500
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


@app.route("/repo/<repo_name>/edit_file", methods=["POST"])
@login_required
def edit_file(repo_name):
    path = request.form.get("path", "")
    newPath = request.form.get("newpath", "")
    owner = request.form.get("owner", "")
    newContent = request.form.get("content", "")
    action = request.form.get("actionSelect").lower()
    projCRS = request.form.get("projCRS").lower()

    if not path or not action:
        flash("Felaktiga parametrar, avbryter.", "warning")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )

    refresh()
    task = edit_file_task.apply_async(
        args=[
            repo_name,
            path,
            newPath,
            owner,
            newContent,
            action,
            projCRS,
            session["oauth_token"],
        ]
    )
    return jsonify({"task_id": task.id}), 202


@app.route("/repo/<owner>/<repo_name>/export_projekt/<path:path>", methods=["POST"])
@login_required
def export_projekt(repo_name, owner, path):
    """Ändra projektfil som kör export action i git repot."""
    project = request.form.get("project", "")
    defaultCRS = request.form.get("defaultCRS").lower()
    exportCRS = request.form.get("exportCRS").lower()
    settingsFilePath = request.form.get("settingsFilePath")

    if not project or not exportCRS:
        flash("Felaktiga parametrar, avbryter", "warning")
        return redirect(
            url_for("repo_content", owner=owner, repo_name=repo_name, path=path)
        )

    project = json.loads(project)
    path = project["path"]
    projName = project["name"]
    path = path.replace(".crd", ".rw5")
    # Extrahera mappens sökväg
    directory_path = os.path.dirname(path)
    crs_name = next(
        (crs["name"] for crs in crs_list if crs["code"].lower() == exportCRS.lower()),
        "",
    )
    commitMsg = f"Export av {projName} i {crs_name}."

    gitea = OAuth2Session(client_id, token=session["oauth_token"])

    settingsFileCommit = []
    if defaultCRS.strip() != exportCRS.strip():
        settingsFileCommit = createSettingsFile(
            gitea, owner, repo_name, settingsFilePath, directory_path, exportCRS
        )

    rw5FileCommit = []
    try:
        # Hämta filens nuvarande innehåll och SHA
        response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{path}"
        )
        response.raise_for_status()
        file_data = response.json()
        current_content = base64.b64decode(file_data["content"]).decode(
            "utf-8", errors="ignore"
        )
        if current_content[-1] == " ":
            current_content = current_content[:-1]
        else:
            current_content += " "
        rw5FileCommit = [
            {
                "operation": "update",
                "path": path,
                "content": _prepare_content(path, current_content),
                "sha": file_data["sha"],
            }
        ]
    except Exception as e:
        flash(f"Något gick fel: {str(e)}", "danger")
        return redirect(
            url_for(
                "repo_content", owner=owner, repo_name=repo_name, path=directory_path
            )
        )

    # Skapa en commit som innehåller alla ändringar
    commit_data = {
        "branch": "main",
        "message": commitMsg,
        "files": settingsFileCommit + rw5FileCommit,
    }

    # Skapa commiten via Gitea API
    try:
        commit_response = gitea.post(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents", json=commit_data
        )
        commit_response.raise_for_status()
    except Exception as e:
        flash(f"Något gick fel: {str(e)}", "danger")
        return redirect(
            url_for(
                "repo_content", owner=owner, repo_name=repo_name, path=directory_path
            )
        )

    # Ta bort settings filen efter export om den skapades av exporten
    deleteSettingsfiles = []
    for item in settingsFileCommit:
        if item.get("operation") == "create":
            deleteSettingsfiles.append(
                {
                    "operation": "delete",
                    "path": item["path"],
                }
            )

    delete_data = {
        "branch": "main",
        "message": "Radera settings fil efter export. [skip ci]",
        "files": deleteSettingsfiles,
    }

    if deleteSettingsfiles:
        try:
            delete_response = gitea.post(
                f"{api_base_url}/repos/{owner}/{repo_name}/contents", json=delete_data
            )
            delete_response.raise_for_status()
        except Exception as e:
            flash(f"Något gick fel: {str(e)}", "danger")
            return redirect(
                url_for(
                    "repo_content",
                    owner=owner,
                    repo_name=repo_name,
                    path=directory_path,
                )
            )

    # Visa ditt meddelande och återgå till rätt sida
    flash(
        f"En ny export av {projName} med koordinatsystem {crs_name} har startats.",
        "success",
    )
    return redirect(
        url_for(
            "repo_content",
            owner=owner,
            repo_name=repo_name,
            path=directory_path,
        )
    )


def createSettingsFile(
    gitea, owner, repo_name, settingsFilePath, directory_path, exportCRS
):
    """Skapa en settings fil med exportCRS koden. Returnera fil info lista."""

    # Hämta filens nuvarande innehåll och SHA
    if settingsFilePath:
        settingsFile = fetch_file_info(owner, repo_name, settingsFilePath)
        current_content = base64.b64decode(settingsFile["content"]).decode(
            "utf-8", errors="ignore"
        )
        new_content = update_default_crs(current_content, exportCRS)
        return [
            {
                "operation": "update",
                "path": settingsFilePath,
                "content": _prepare_content(settingsFilePath, new_content),
                "sha": settingsFile["sha"],
            }
        ]
    else:
        # Skapa en ny settings fil med defaultCRS
        new_content = rf"[SurveyExport]\ndefaultCrs={exportCRS}\n"
        return [
            {
                "operation": "create",
                "path": os.path.join(directory_path, "settings.ini"),
                "content": _prepare_content(settingsFilePath, new_content),
            }
        ]


def update_default_crs(current_content, new_crs_value):
    # Kolla om 'defaultCrs' finns, om den gör det, uppdatera den, annars skapa den
    if re.search(r"\s*defaultCrs\s*=", current_content, re.IGNORECASE):
        # Om den finns, uppdatera värdet
        current_content = re.sub(
            r"(\s*defaultCrs\s*=\s*)[^\n]*",
            r"\1" + new_crs_value,
            current_content,
            flags=re.IGNORECASE,
        )
    else:
        # Om den inte finns, lägg till den
        current_content += f"\ndefaultCrs={new_crs_value}\n"

    return current_content


@app.route("/repo/<owner>/<repo_name>/search", methods=["GET"])
@login_required
def search_repo(owner, repo_name):
    search_term = request.args.get("q", "").lower()
    sha = request.args.get("sha", "HEAD")

    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        filtered_items = search(gitea, owner, repo_name, sha, search_term)

        for item in filtered_items:
            if item["type"] == "blob":
                if (i := item["path"].rfind("/")) != -1:
                    path = item["path"][0:i]
                else:
                    path = ""
            elif item["type"] == "tree":
                path = item["path"]

            item["href"] = url_for(
                "repo_content",
                owner=owner,
                repo_name=repo_name,
                path=path,
            )

        return jsonify(filtered_items)
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


def search(
    gitea: OAuth2Session,
    owner: str,
    repo: str,
    sha: str,
    search_term: str,
    page: int = 0,
) -> list:
    # Hämta den befintliga filinformationen
    response = gitea.get(
        f"{api_base_url}/repos/{owner}/{repo}/git/trees/{sha}?recursive=1&page={page}"
    )
    response.raise_for_status()
    tree_data = response.json()
    result = []

    # Loopa igenom hela fil-trädet
    if not tree_data["tree"]:
        return result

    for item in tree_data["tree"]:
        if item["path"].startswith("."):
            continue

        if "/" in item["path"]:
            filedirname = item["path"].split("/")[-1]
        else:
            filedirname = item["path"]

        if search_term in filedirname.lower():
            result.append(item)

    if tree_data["truncated"]:
        result += search(gitea, owner, repo, sha, search_term, page + 1)

    return result


@app.route("/repo/<owner>/<repo_name>/actions/running", methods=["GET"])
@login_required
def running_actions(owner, repo_name):
    try:
        before_request()
        gitea = OAuth2Session(client_id, token=session["oauth_token"])

        # Be Gitea endast returnera de 5 senaste workflows
        resp = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/actions/runs",
            params={"page": 1, "limit": 5},
        )
        resp.raise_for_status()
        runs = resp.json().get("workflow_runs", [])

        running = [
            {
                "id": run["id"],
                "name": run.get("display_title"),
                "status": run.get("status"),
                # "created_at": run.get("created_at")
                "created_at": run.get("started_at"),
            }
            for run in runs
            if run.get("status") in ["running", "in_progress", "queued"]
        ]

        return jsonify(running)
    except Exception as e:
        return jsonify({"error": f"Fel: {e}"}), 500


if __name__ == "__main__":
    app.run(debug=True)
