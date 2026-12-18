"""Form-field rejections on /img routes and the IP / Bearer header helpers.

Bad parameters must be refused with a 400 before anything is queued, and the
rate-limit key must only honour X-Forwarded-For when the deploy trusts it.
"""

import io
from types import SimpleNamespace

import pyvips
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.jobs.registry import JobRegistry
from app.routers import images


class _FakeQueue:
    def __init__(self):
        self.published = []

    async def publish(self, job_id):
        self.published.append(job_id)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(images.router)
    app.state.registry = JobRegistry()
    app.state.job_queue = _FakeQueue()
    return TestClient(app)


def _png_file():
    data = pyvips.Image.black(8, 8).add(80).cast("uchar").write_to_buffer(".png")
    return {"files": ("a.png", io.BytesIO(data), "image/png")}


def _assert_rejected(client, resp, detail):
    assert resp.status_code == 400
    assert resp.json()["detail"] == detail
    assert client.app.state.job_queue.published == []


@pytest.mark.parametrize("quality", ["0", "101"])
def test_convert_rejects_quality_out_of_range(client, quality):
    resp = client.post("/img/convert", files=_png_file(), data={"target": "jpeg", "quality": quality})
    _assert_rejected(client, resp, "Quality must be between 1 and 100.")


def test_rotate_rejects_non_right_angle(client):
    resp = client.post("/img/rotate", files=_png_file(), data={"rotation": "45"})
    _assert_rejected(client, resp, "Rotation must be 0, 90, 180, or 270.")


def test_rotate_rejects_unknown_flip(client):
    resp = client.post("/img/rotate", files=_png_file(), data={"rotation": "90", "flip": "diagonal"})
    _assert_rejected(client, resp, "Invalid flip.")


def test_resize_rejects_invalid_mode(client):
    resp = client.post("/img/resize", files=_png_file(), data={"mode": "stretch"})
    _assert_rejected(client, resp, "Invalid resize mode.")


@pytest.mark.parametrize("percent", [None, "0", "-1", "1001"])
def test_resize_rejects_invalid_percent(client, percent):
    data = {"mode": "percent"}
    if percent is not None:
        data["percent"] = percent
    resp = client.post("/img/resize", files=_png_file(), data=data)
    _assert_rejected(client, resp, "Percent must be between 0 and 1000.")


def test_resize_rejects_unknown_preset(client):
    resp = client.post("/img/resize", files=_png_file(), data={"mode": "preset", "preset": "999"})
    _assert_rejected(client, resp, "Unknown size preset.")


def test_resize_rejects_missing_width_and_height(client):
    resp = client.post("/img/resize", files=_png_file(), data={"mode": "dimensions"})
    _assert_rejected(client, resp, "A width or height is required.")


@pytest.mark.parametrize("data", [{"width": "100"}, {"height": "80"}])
def test_resize_rejects_unlocked_single_dimension(client, data):
    resp = client.post(
        "/img/resize",
        files=_png_file(),
        data={"mode": "dimensions", "lock_aspect": "false", **data},
    )
    _assert_rejected(client, resp, "Both width and height are required when aspect is unlocked.")


@pytest.mark.parametrize(
    "data",
    [
        {"mode": "dimensions", "width": "0"},  # zero width alone
        {"mode": "dimensions", "height": "0"},  # zero height alone
        {"mode": "dimensions", "width": "-10"},  # negative width
        {"mode": "dimensions", "height": "-4"},  # negative height
        {"mode": "dimensions", "width": "0", "height": "100"},  # zero paired with a valid height
        {"mode": "dimensions", "width": "-5", "height": "100"},  # negative paired with a valid height
        {"mode": "dimensions", "width": "100", "height": "0"},  # valid width paired with zero height
        {"mode": "dimensions", "width": "100", "height": "-1", "lock_aspect": "false"},
    ],
)
def test_resize_rejects_non_positive_dimensions(client, data):
    resp = client.post("/img/resize", files=_png_file(), data=data)
    _assert_rejected(client, resp, "Width and height must be positive.")


def test_crop_rejects_unknown_mode(client):
    resp = client.post("/img/crop", files=_png_file(), data={"mode": "circle"})
    _assert_rejected(client, resp, "Invalid crop mode.")


@pytest.mark.parametrize(
    "rect",
    [
        "",  # missing
        "not json",
        '{"x": 0, "y": 0, "width": 4}',  # missing height
        '{"x": 0, "y": 0, "width": "wide", "height": 4}',  # not a number
        '{"x": 0, "y": 0, "width": 0, "height": 4}',  # zero width
        '{"x": -1, "y": 0, "width": 4, "height": 4}',  # negative origin
    ],
)
def test_crop_rejects_invalid_rect(client, rect):
    data = {"mode": "rect"}
    if rect:
        data["rect"] = rect
    resp = client.post("/img/crop", files=_png_file(), data=data)
    _assert_rejected(client, resp, "Invalid crop rectangle.")


def test_crop_rect_accepts_valid_box(client):
    resp = client.post(
        "/img/crop", files=_png_file(), data={"mode": "rect", "rect": '{"x": 1, "y": 1, "width": 4, "height": 4}'}
    )
    assert resp.status_code == 202
    assert client.app.state.job_queue.published == [resp.json()["job_id"]]


def _request(host, forwarded=None):
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    client_info = None if host is None else SimpleNamespace(host=host)
    return SimpleNamespace(headers=headers, client=client_info)


def test_client_ip_ignores_forwarded_header_by_default(monkeypatch):
    monkeypatch.setattr(images.settings, "trust_forwarded_ip", False)
    assert images._client_ip(_request("10.0.0.5", "203.0.113.9")) == "10.0.0.5"


def test_client_ip_uses_first_forwarded_hop_when_trusted(monkeypatch):
    monkeypatch.setattr(images.settings, "trust_forwarded_ip", True)
    req = _request("10.0.0.5", " 203.0.113.9 , 10.0.0.1")
    assert images._client_ip(req) == "203.0.113.9"


def test_client_ip_trusted_but_blank_first_hop_is_unknown(monkeypatch):
    monkeypatch.setattr(images.settings, "trust_forwarded_ip", True)
    assert images._client_ip(_request("10.0.0.5", " , 10.0.0.1")) == "unknown"


def test_client_ip_falls_back_to_unknown_without_client(monkeypatch):
    monkeypatch.setattr(images.settings, "trust_forwarded_ip", False)
    assert images._client_ip(_request(None)) == "unknown"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("", None),
        ("Bearer abc123", "abc123"),
        ("bearer  abc123 ", "abc123"),
        ("Basic abc123", None),
        ("Bearer ", None),
        ("Bearer", None),
    ],
)
def test_bearer_token_parsing(header, expected):
    assert images._bearer_token(header) == expected
