import base64
import json

from requests import HTTPError
from requests_oauthlib import OAuth2Session

from config import api_base_url
from crd_reader import change_point_id, crd_to_json, json_to_crd
from rw5_reader import change_jobb_name as rw5changeJobbName
from rw5_reader import change_point_id as rw5changeID
from rw5_reader import get_point as rw5get_point
from rw5_reader import (
    get_rw5_header,
    read_rw5_data,
)


class Gitea(OAuth2Session):
    def __init__(self, client_id, token):
        super().__init__(client_id=client_id, token=token)


def fetch_file_content(
    gitea: OAuth2Session, owner, repo_name, path, *, raise_on_error=False
) -> tuple[str, bytes]:
    """
    Hämtar och avkodar innehållet i en fil från Gitea API.

    :param owner: Ägaren av repot (repository)
    :param repo_name: Namnet på repot
    :param path: Sökvägen till filen i repot
    :param raise_on_error: Propagera HTTP-fel i stället för att returnera tomt innehåll
    :return: Senaste commit-SHA och avkodat filinnehåll
    :raises HTTPError: Om API-anropet misslyckas och raise_on_error är True
    """
    try:
        # Gör GET-förfrågan till Gitea API för att hämta filen
        response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/contents/{path}"
        )
        response.raise_for_status()  # Om svaret indikerar ett HTTP-fel kastas ett undantag

        # Hämta och avkoda filens innehåll
        file_data = response.json()
        file_commit_sha = file_data.get("last_commit_sha", "")
        file_content = base64.b64decode(file_data["content"])
        return file_commit_sha, file_content

    except HTTPError:
        if raise_on_error:
            raise
        return "", b""
    except Exception as e:
        # Andra potentiella fel, t.ex. avkodningsfel
        raise e


def _new_rw5_header(path: str, source: str) -> str:
    header = get_rw5_header(source)
    if not header:
        raise ValueError("Source RW5 file is missing a header")
    job_name = path.split("/")[-1].split(".")[0]
    header = rw5changeJobbName(header, job_name)
    return header if header.endswith("\n") else header + "\n"


def create_file(newPath, newContent, fromRw5Content) -> list:
    """Skapa en ny projektfil."""

    # Skapa nytt RW5 innehåll.
    newRw5Path = newPath.replace(".crd", ".rw5")
    newRw5Content = _new_rw5_header(newPath, fromRw5Content)

    # Loopa över punkterna i innehållet från blivande crd filen och lägg till dem i rw5
    newCrdJson = json.loads(newContent)
    for point in newCrdJson["points"]:
        newRw5Content += rw5get_point(fromRw5Content, point["id"])

    return [
        {
            "operation": "create",
            "path": newPath,
            "content": _prepare_content(newPath, newContent),
        },
        {
            "operation": "create",
            "path": newRw5Path,
            "content": _prepare_content(newRw5Path, newRw5Content),
        },
    ]


def _prepare_content(path: str, content: str) -> bytes:
    """Preparera innehållet för att skrivas till repot"""

    # Kontrollera om filen är en .crd-fil och konvertera om nödvändigt
    if path.endswith(".crd"):
        # Konvertera JSON-innehåll tillbaka till CRD-format
        file_content = json_to_crd(content)
        return base64.b64encode(file_content).decode("utf-8")
    else:
        # För vanliga textfiler, behandla innehållet som vanlig text
        return base64.b64encode(content.encode("utf-8")).decode("utf-8")


class CRSMISSMATCH(Exception):
    """Fel vid överensstämmelse av CRS."""


def append_file(newContent, fromRw5Content, projCRS: str, toCRDfile, toRw5file) -> list:
    """Lägg till nytt innehåll i slutet av en fil"""

    toRw5Content = base64.b64decode(toRw5file["content"]).decode(
        "utf-8", errors="ignore"
    )
    if not get_rw5_header(toRw5Content):
        toRw5Content = _new_rw5_header(toCRDfile["path"], fromRw5Content) + toRw5Content

    # Kontrollera CRS.
    current_rw5_info = read_rw5_data(toRw5Content)
    if current_rw5_info["CRS"].lower() != projCRS.lower():
        raise CRSMISSMATCH(f"Filen {toCRDfile} har ett annat koordinatsystem.")
        # flash(f"Filen {toCRDfile} har ett annat koordinatsystem.", "warning")
        # return []

    # Hämta punkter från rw5-filen.
    newCrdJson = json.loads(newContent)
    rw5Points = ""
    for point in newCrdJson["points"]:
        rw5Points += rw5get_point(fromRw5Content, point["id"])

    toCRDBytes = base64.b64decode(toCRDfile["content"])
    if toCRDBytes:
        toCRDContent = json.loads(crd_to_json(toCRDBytes))
    else:
        toCRDContent = {"header": newCrdJson["header"], "points": []}

    if toCRDContent["points"] and newCrdJson["points"]:
        max_existing_id = max(int(point["id"]) for point in toCRDContent["points"])
        min_new_id = min(int(point["id"]) for point in newCrdJson["points"])
        id_increase = max(0, max_existing_id + 1 - min_new_id)
        rw5Points = rw5changeID(rw5Points, id_increase)
        change_point_id(newCrdJson, id_increase)

    # Lägg på nya rw5 punkter och crd punkter till befintliga filer.
    if rw5Points and toRw5Content and not toRw5Content.endswith("\n"):
        toRw5Content += "\n"
    toRw5Content += rw5Points
    toCRDContent["points"] += newCrdJson["points"]

    # Convertera CRD till sträng
    toCRDStr = json.dumps(toCRDContent)

    return [
        {
            "operation": "update",
            "path": toCRDfile["path"],
            "content": _prepare_content(toCRDfile["path"], toCRDStr),
            "sha": toCRDfile["sha"],
        },
        {
            "operation": toRw5file.get("operation", "update"),
            "path": toRw5file["path"],
            "content": _prepare_content(toRw5file["path"], toRw5Content),
        },
    ]


def fetch_artifacts(gitea: OAuth2Session, owner, repo_name, path) -> list:
    """
    Hämtar artifacts om det finns några som tillhör senaste commiten för denna fil från Gitea API.

    :param owner: Ägaren av repot (repository)
    :param repo_name: Namnet på repot
    :param path: Sökvägen till rw5 filen i repot
    :raises HTTPError: Om det uppstår fel vid API-anropet
    """
    artifacts = []
    try:
        # Gör GET-förfrågan till Gitea API för att hämta commits för filen.
        response = gitea.get(
            f"{api_base_url}/repos/{owner}/{repo_name}/commits",
            params={
                "path": path,
                "stat": False,
                "verification": False,
                "files": False,
            },
        )
        response.raise_for_status()
        commits_data = response.json()

        # loop over the 5 latest commits and fetch artifacts for each commit
        for commit in commits_data[:5]:
            commit_sha = commit.get("sha", None)
            if commit_sha is None:
                continue

            artifacts_id = read_commit_status(gitea, owner, repo_name, commit_sha, path)

            for id in artifacts_id:
                # Gör GET-förfrågan till Gitea API för att hämta artifact information.
                response = gitea.get(
                    f"{api_base_url}/repos/{owner}/{repo_name}/actions/artifacts/{id}"
                )
                response.raise_for_status()
                if response.status_code != 200:
                    continue

                artifact_info = response.json()
                if artifact_info.get("expired", False):
                    continue
                artifacts.append(artifact_info)

        return artifacts

    except HTTPError as http_err:
        # Om det uppstår ett HTTP-fel, kan vi logga eller hantera det
        # Returnera en tom sträng även om filen inte finns.
        return []
        raise http_err
    except Exception as e:
        # Andra potentiella fel, t.ex. avkodningsfel
        raise e


def read_commit_status(gitea, owner, repo_name, commit_sha, path) -> list:
    """Read commit statuses and extract artifacts IDs from the description.

    commit_sha: The SHA of the commit to read statuses for.
    path: The path to the file in the repository."""

    # Make a GET request for commit statuses.
    response = gitea.get(
        f"{api_base_url}/repos/{owner}/{repo_name}/statuses/{commit_sha}"
    )
    response.raise_for_status()
    if response.status_code != 200:
        return []
    commit_statuses = response.json()

    artifacts_id = []
    for commit_status in commit_statuses:
        if commit_status.get("context") != "Artifacts":
            continue

        target_url = commit_status.get("target_url", "")
        desc = commit_status.get("description", "").lower()
        if not target_url and not desc:
            continue

        if target_url.lower() != path.lower():
            continue

        id = desc.split("id:")[-1].strip() if "id:" in desc else None
        try:
            id = int(id)
        except ValueError:
            continue

        if id not in artifacts_id:
            artifacts_id.append(id)

    return artifacts_id
