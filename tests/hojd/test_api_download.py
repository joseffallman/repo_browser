from unittest.mock import Mock, patch

import pytest

from src.app import app


@pytest.fixture
def client():
    app.config["TESTING"] = True
    return app.test_client()


@patch("hojd.routes.validate_license_and_email")
@patch("hojd.routes.celery.send_task")
def test_api_download_queues_celery_task_post(mock_send_task, mock_validate, client):
    mock_validate.return_value = True
    mock_send_task.return_value.id = "mock-task-id"

    bbox = "12.0,55.0,12.01,55.001"
    headers = {"Authorization": "Bearer VALID_API_KEY_12345|test@example.com", "Content-Type": "application/json"}

    response = client.post("hojd/api/download", json={"bbox": bbox}, headers=headers)

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "mock-task-id"
    assert data["task_status_url"] is not None
    assert "rate_limit" in data

    mock_send_task.assert_called_once_with("hojd.routes.download_and_create_hojd", args=[bbox])


@patch("hojd.routes.validate_license_and_email")
@patch("hojd.routes.celery.send_task")
def test_api_download_queues_celery_task_get(mock_send_task, mock_validate, client):
    mock_validate.return_value = True
    mock_send_task.return_value.id = "mock-task-id"

    bbox = "12.0,55.0,12.01,55.001"
    headers = {"Authorization": "Bearer VALID_API_KEY_12345|test@example.com"}

    response = client.get("hojd/api/download", query_string={"bbox": bbox}, headers=headers)

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "mock-task-id"
    assert data["task_status_url"] is not None
    assert "rate_limit" in data

    mock_send_task.assert_called_once_with("hojd.routes.download_and_create_hojd", args=[bbox])


@patch("hojd.routes.celery.AsyncResult")
def test_task_status_returns_result_for_success(mock_async_result, client):
    mock_result = Mock()
    mock_result.state = "SUCCESS"
    mock_result.info = {
        "geojson": {"type": "FeatureCollection", "features": []},
        "manifest": {"items": []},
        "access_token": "token123",
        "expires_at": 1234567890,
    }
    mock_async_result.return_value = mock_result

    response = client.get("hojd/task_status/mock-task-id")

    assert response.status_code == 200
    data = response.get_json()
    assert data["state"] == "SUCCESS"
    assert data["geojson"]["type"] == "FeatureCollection"
    assert data["access_token"] == "token123"
    assert data["expires_at"] == 1234567890

    mock_async_result.assert_called_once_with("mock-task-id")
