"""Tests for thread-local persistent HTTP session pooling and mock delegation."""

from unittest.mock import MagicMock, patch

from common import http_client


def test_http_request_uses_thread_local_session_when_unpatched(monkeypatch):
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200)
    mock_session.request.return_value = mock_resp
    monkeypatch.setattr(http_client, "get_http_session", lambda: mock_session)

    resp = http_client.http_post("https://example.invalid/order", data={"x": "1"}, timeout=5)
    assert resp is mock_resp
    mock_session.request.assert_called_once_with("POST", "https://example.invalid/order", data={"x": "1"}, timeout=5)


def test_http_request_delegates_when_requests_is_patched():
    mock_resp = MagicMock(status_code=200)
    with patch("requests.post", return_value=mock_resp) as patched_post:
        resp = http_client.http_post("https://example.invalid/limits", data={"jData": "{}"}, timeout=5)
    assert resp is mock_resp
    patched_post.assert_called_once()
