import base64
import json
from unittest.mock import Mock

import pytest
from requests import HTTPError

import tasks
from crd_reader import crd_to_json, json_to_crd


@pytest.mark.parametrize("action", ["create", "append"])
def test_copy_points_to_project(monkeypatch, action):
    source_rw5 = (
        "JB,NMsource,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 TM\n"
        "GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    )
    target_rw5 = (
        "JB,NMtarget,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 TM\n"
        "GPS,PN1,LA55.0,LN13.0,EL2.0,--existing\n"
    )
    point = {"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}
    content = json.dumps({"header": {"format": "alphanumeric"}, "points": [point]})
    target_content = json.dumps(
        {"header": {"format": "alphanumeric"}, "points": [{**point, "des": "existing"}]}
    )

    def encoded(content):
        return base64.b64encode(content).decode("ascii")

    files = {
        "source.crd": {"sha": "source-sha"},
        "source.rw5": {
            "last_commit_sha": "commit-sha",
            "content": encoded(source_rw5.encode()),
        },
        "target.crd": {
            "path": "target.crd",
            "sha": "target-sha",
            "content": encoded(json_to_crd(target_content)),
        },
        "target.rw5": {"path": "target.rw5", "content": encoded(target_rw5.encode())},
    }

    session = Mock()
    session.get.side_effect = lambda url: Mock(
        json=Mock(return_value=files[url.rsplit("/", 1)[-1]])
    )
    monkeypatch.setattr(tasks, "OAuth2Session", Mock(return_value=session))

    result = tasks.edit_file_task.apply(
        args=[
            "repo", "source.crd", "target.crd", "owner",
            content, action, "EPSG:3006", {},
        ],
        throw=True,
    ).get()

    assert result["status"] == "success"
    committed = session.post.call_args.kwargs["json"]["files"]
    assert [file["path"] for file in committed] == ["target.crd", "target.rw5"]
    assert all(
        file["operation"] == ("create" if action == "create" else "update")
        for file in committed
    )

    crd = json.loads(crd_to_json(base64.b64decode(committed[0]["content"])))
    rw5 = base64.b64decode(committed[1]["content"]).decode()
    if action == "create":
        assert [p["id"] for p in crd["points"]] == ["1"]
        assert "JB,NMtarget," in rw5
        assert "GPS,PN1,LA56.0,LN14.0,EL1.0,--point" in rw5
    else:
        assert [p["id"] for p in crd["points"]] == ["1", "2"]
        assert "GPS,PN1,LA55.0,LN13.0,EL2.0,--existing" in rw5
        assert "GPS,PN2,LA56.0,LN14.0,EL1.0,--point" in rw5


@pytest.mark.parametrize("action", ["create", "append"])
@pytest.mark.parametrize("failure", ["http", "empty"])
def test_copy_points_stops_when_source_rw5_is_unavailable(monkeypatch, action, failure):
    source_crd = Mock(json=Mock(return_value={"sha": "source-sha"}))
    source_rw5 = Mock(json=Mock(return_value={"content": ""}))
    if failure == "http":
        source_rw5.raise_for_status.side_effect = HTTPError("RW5 unavailable")

    session = Mock()
    session.get.side_effect = [source_crd, source_rw5]
    monkeypatch.setattr(tasks, "OAuth2Session", Mock(return_value=session))

    with pytest.raises(HTTPError if failure == "http" else ValueError):
        tasks.edit_file_task.apply(
            args=["repo", "source.crd", "target.crd", "owner", "{}", action, "EPSG:3006", {}],
            throw=True,
        )

    session.post.assert_not_called()
