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


@pytest.mark.parametrize("empty_crd", [True, False])
@pytest.mark.parametrize("empty_rw5", [True, False])
def test_copy_points_to_empty_project_files(monkeypatch, empty_crd, empty_rw5):
    source_rw5 = (
        "JB,NMsource,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 TM\n"
        "GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
        "--GS,PN1,N 1,E 2,EL3,--point\n"
        "--TM14:45:53\n"
    )
    target_header = (
        "JB,NMtarget,DT01-01-2020,TM12:00:00\n"
        "--Projection: SWEDEN/SWEREF 99 TM"
    )
    point = {"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}
    source_header = {"format": "alphanumeric", "date": "source"}
    target_crd_header = {"format": "alphanumeric", "date": "target"}
    content = json.dumps({"header": source_header, "points": [point]})

    def encoded(content):
        return base64.b64encode(content).decode("ascii")

    files = {
        "source.crd": {"sha": "source-sha"},
        "source.rw5": {"content": encoded(source_rw5.encode())},
        "target.crd": {
            "path": "target.crd",
            "sha": "target-sha",
            "content": encoded(
                b"" if empty_crd else json_to_crd(
                    json.dumps({"header": target_crd_header, "points": []})
                )
            ),
        },
        "target.rw5": {
            "path": "target.rw5",
            "content": encoded(b"" if empty_rw5 else target_header.encode()),
        },
    }
    session = Mock()
    session.get.side_effect = lambda url: Mock(
        json=Mock(return_value=files[url.rsplit("/", 1)[-1]])
    )
    monkeypatch.setattr(tasks, "OAuth2Session", Mock(return_value=session))

    result = tasks.edit_file_task.apply(
        args=["repo", "source.crd", "target.crd", "owner", content, "append", "EPSG:3006", {}],
        throw=True,
    ).get()

    assert result["status"] == "success"
    crd_file, rw5_file = session.post.call_args.kwargs["json"]["files"]
    assert crd_file["operation"] == rw5_file["operation"] == "update"
    assert crd_file["sha"] == "target-sha"
    crd = json.loads(crd_to_json(base64.b64decode(crd_file["content"])))
    assert crd["header"]["date"] == ("source" if empty_crd else "target")
    assert crd["points"] == [point]
    rw5 = base64.b64decode(rw5_file["content"]).decode()
    expected_header = (
        source_rw5.split("GPS,")[0].replace("NMsource", "NMtarget").rstrip("\n")
        if empty_rw5 else target_header
    )
    assert rw5 == expected_header + "\nGPS," + source_rw5.split("GPS,", 1)[1]


def test_copy_points_preserves_headerless_rw5_content_and_checks_crs():
    from gitea import CRSMISSMATCH, append_file

    def encoded(content):
        return base64.b64encode(content).decode("ascii")

    point = {"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}
    content = json.dumps({"header": {"format": "alphanumeric"}, "points": [point]})
    source_rw5 = (
        "JB,NMsource,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 13 30\n"
        "GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    )
    crd = {"path": "target.crd", "sha": "sha", "content": ""}
    rw5 = {"path": "target.rw5", "content": encoded(b"existing record\n")}

    with pytest.raises(CRSMISSMATCH):
        append_file(content, source_rw5, "EPSG:3006", crd, rw5)

    files = append_file(content, source_rw5, "EPSG:3008", crd, rw5)
    result = base64.b64decode(files[1]["content"]).decode()
    assert result == source_rw5.split("GPS,")[0].replace("NMsource", "NMtarget") + (
        "existing record\nGPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    )


def test_copy_points_to_empty_rw5_keeps_existing_crd_points():
    from gitea import append_file

    point = {"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}
    content = json.dumps({"header": {"format": "alphanumeric"}, "points": [point]})
    crd = {
        "path": "target.crd", "sha": "sha",
        "content": base64.b64encode(json_to_crd(content)).decode("ascii"),
    }
    rw5 = {"path": "target.rw5", "content": ""}
    source_rw5 = (
        "JB,NMsource,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 TM\n"
        "GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    )

    files = append_file(content, source_rw5, "EPSG:3006", crd, rw5)
    result_crd = json.loads(crd_to_json(base64.b64decode(files[0]["content"])))
    result_rw5 = base64.b64decode(files[1]["content"]).decode()
    assert [point["id"] for point in result_crd["points"]] == ["1", "2"]
    assert "GPS,PN2," in result_rw5


@pytest.mark.parametrize(
    ("target_ids", "source_ids", "expected_ids"),
    [
        (["2", "100", "8"], ["50", "10", "15"], ["141", "101", "106"]),
        (["1", "2", "3"], ["3", "4"], ["4", "5"]),
        (["1", "2"], ["10", "12"], ["10", "12"]),
        ([], ["50", "10"], ["50", "10"]),
    ],
)
def test_append_points_uses_smallest_needed_id_increase(
    target_ids, source_ids, expected_ids
):
    from gitea import append_file

    def point(point_id, label):
        return {"id": point_id, "nor": float(point_id), "eas": 2.0, "elv": 3.0, "des": label}

    def record(point_id, label):
        return (
            f"GPS,PN{point_id},LA56.0,LN14.0,EL1.0,--{label}\n"
            f"--GS,PN{point_id},N 1,E 2,EL3,--{label}\n"
        )

    header = "JB,NMsource,DT03-17-2021,TM14:45:50\n--Projection: SWEDEN/SWEREF 99 TM\n"
    source_points = [point(point_id, f"source-{index}") for index, point_id in enumerate(source_ids)]
    target_points = [point(point_id, f"target-{index}") for index, point_id in enumerate(target_ids)]
    source = json.dumps({"header": {"format": "alphanumeric"}, "points": source_points})
    target = json.dumps({"header": {"format": "alphanumeric"}, "points": target_points})
    source_rw5 = header + "".join(record(p["id"], p["des"]) for p in source_points)
    target_rw5 = header + "".join(record(p["id"], p["des"]) for p in target_points)
    crd = {
        "path": "target.crd", "sha": "sha",
        "content": base64.b64encode(json_to_crd(target)).decode("ascii"),
    }
    rw5 = {"path": "target.rw5", "content": base64.b64encode(target_rw5.encode()).decode("ascii")}

    files = append_file(source, source_rw5, "EPSG:3006", crd, rw5)

    result_crd = json.loads(crd_to_json(base64.b64decode(files[0]["content"])))
    result_rw5 = base64.b64decode(files[1]["content"]).decode()
    expected_points = target_points + [
        {**p, "id": point_id} for p, point_id in zip(source_points, expected_ids)
    ]
    assert result_crd["points"] == expected_points
    assert result_rw5 == target_rw5 + "".join(
        record(point_id, p["des"]) for p, point_id in zip(source_points, expected_ids)
    )


@pytest.mark.parametrize("status_code", [404, 403])
def test_copy_points_when_target_rw5_fetch_fails(monkeypatch, status_code):
    source_rw5 = (
        "JB,NMsource,DT03-17-2021,TM14:45:50\n"
        "--Projection: SWEDEN/SWEREF 99 TM\n"
        "GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    )
    point = {"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}
    content = json.dumps({"header": {"format": "alphanumeric"}, "points": [point]})
    missing_response = Mock(status_code=status_code)
    missing_response.raise_for_status.side_effect = HTTPError("RW5 unavailable")
    session = Mock()
    session.get.side_effect = [
        Mock(json=Mock(return_value={"sha": "source-sha"})),
        Mock(json=Mock(return_value={
            "content": base64.b64encode(source_rw5.encode()).decode("ascii")
        })),
        Mock(json=Mock(return_value={"path": "target.crd", "sha": "sha", "content": ""})),
        missing_response,
    ]
    monkeypatch.setattr(tasks, "OAuth2Session", Mock(return_value=session))

    result = tasks.edit_file_task.apply(
        args=["repo", "source.crd", "target.crd", "owner", content, "append", "EPSG:3006", {}],
        throw=True,
    ).get()

    if status_code == 403:
        assert result["status"] == "failed"
        session.post.assert_not_called()
    else:
        assert result["status"] == "success"
        crd, rw5 = session.post.call_args.kwargs["json"]["files"]
        assert crd["operation"] == "update"
        assert rw5["operation"] == "create"
        assert rw5["path"] == "target.rw5"
        assert base64.b64decode(rw5["content"]).decode() == source_rw5.replace(
            "NMsource", "NMtarget"
        )


@pytest.mark.parametrize("action", ["create", "append"])
def test_copy_points_rejects_missing_source_header_when_needed(monkeypatch, action):
    source_rw5 = b"GPS,PN1,LA56.0,LN14.0,EL1.0,--point\n"
    content = json.dumps({
        "header": {"format": "alphanumeric"},
        "points": [{"id": "1", "nor": 1.0, "eas": 2.0, "elv": 3.0, "des": "point"}],
    })
    session = Mock()
    session.get.side_effect = [
        Mock(json=Mock(return_value={"sha": "source-sha"})),
        Mock(json=Mock(return_value={
            "content": base64.b64encode(source_rw5).decode("ascii")
        })),
        Mock(json=Mock(return_value={"path": "target.crd", "sha": "sha", "content": ""})),
        Mock(json=Mock(return_value={"path": "target.rw5", "content": ""})),
    ]
    monkeypatch.setattr(tasks, "OAuth2Session", Mock(return_value=session))

    with pytest.raises(ValueError, match="missing a header"):
        tasks.edit_file_task.apply(
            args=["repo", "source.crd", "target.crd", "owner", content, action, "EPSG:3006", {}],
            throw=True,
        )
    session.post.assert_not_called()
