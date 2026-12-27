"""Paid-pack paths on POST /img/fix: Bearer tokens, tampered tokens, restore, 429.

Paywall is switched on the same way as test_billing.py (all four Stripe keys
set, then Settings rebound). Signing keys are generated at runtime so the
suite never stores secret-looking literals.
"""

import io
import secrets

import pyvips
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.jobs.registry import JobRegistry
from app.routers import images
from app.services.billing import EntitlementStore, mint_token
from app.services.ratelimit import SlidingWindowLimiter


class _FakeQueue:
    def __init__(self):
        self.published = []

    async def publish(self, job_id):
        self.published.append(job_id)


def _png_bytes(w=16, h=16) -> bytes:
    return pyvips.Image.black(w, h).add(80).cast("uchar").write_to_buffer(".png")


def _pack_files():
    """Two valid PNGs — the smallest evidence pack."""
    png = _png_bytes()
    return [
        ("files", ("a.png", io.BytesIO(png), "image/png")),
        ("files", ("b.png", io.BytesIO(png), "image/png")),
    ]


def _enable_paywall(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the Stripe paywall on and rebind Settings the way test_billing does."""
    # Runtime values keep GitGuardian from seeing hardcoded key-shaped strings.
    monkeypatch.setenv("STRIPE_SECRET_KEY", secrets.token_hex(16))
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secrets.token_hex(16))
    monkeypatch.setenv("STRIPE_PRICE_BATCH", "price_batch")
    monkeypatch.setenv("STRIPE_PRICE_PASS", "price_pass")
    monkeypatch.setenv("FIX_TOKEN_SECRET", secrets.token_hex(16))
    s = Settings()
    monkeypatch.setattr("app.core.config.settings", s)
    monkeypatch.setattr("app.services.billing.settings", s)
    monkeypatch.setattr("app.routers.images.settings", s)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(images.router)
    app.state.registry = JobRegistry()
    app.state.job_queue = _FakeQueue()
    app.state.entitlements = EntitlementStore()
    return TestClient(app)


def test_bearer_token_allows_pack_when_paywall_on(client, monkeypatch):
    """A valid Authorization Bearer token (no form token) lets a 2-file pack through."""
    _enable_paywall(monkeypatch)
    token = mint_token("batch")
    resp = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 202
    assert client.app.state.job_queue.published == [resp.json()["job_id"]]


def test_tampered_token_returns_402_and_queues_nothing(client, monkeypatch):
    """An invalid HMAC on a pack request is 402 and must not enqueue a job."""
    _enable_paywall(monkeypatch)
    token = mint_token("batch")
    # Flip the last two hex chars to a pair that is never the original suffix.
    tampered = token[:-2] + ("00" if token[-2:] != "00" else "11")
    resp = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb", "token": tampered},
    )
    assert resp.status_code == 402
    assert client.app.state.job_queue.published == []


def test_one_time_token_restored_when_pack_has_unsupported_file(client, monkeypatch):
    """Intake 400 after consume must restore the one-time token for a later pack."""
    _enable_paywall(monkeypatch)
    token = mint_token("batch")
    bad_pack = [
        ("files", ("a.png", io.BytesIO(_png_bytes()), "image/png")),
        ("files", ("notes.txt", io.BytesIO(b"not-an-image"), "text/plain")),
    ]
    denied = client.post(
        "/img/fix",
        files=bad_pack,
        data={"preset": "jpg-1mb", "token": token},
    )
    assert denied.status_code == 400
    assert client.app.state.job_queue.published == []

    # Same token still works: store.restore ran after the failed intake.
    allowed = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb", "token": token},
    )
    assert allowed.status_code == 202
    assert client.app.state.job_queue.published == [allowed.json()["job_id"]]


def test_one_time_token_restored_when_pack_exceeds_file_cap(client, monkeypatch):
    """Too many files (400) after consume must also restore the one-time token."""
    _enable_paywall(monkeypatch)
    monkeypatch.setattr(images.settings, "fix_max_files", 2)
    token = mint_token("batch")
    png = _png_bytes()
    too_many = [
        ("files", ("a.png", io.BytesIO(png), "image/png")),
        ("files", ("b.png", io.BytesIO(png), "image/png")),
        ("files", ("c.png", io.BytesIO(png), "image/png")),
    ]
    denied = client.post(
        "/img/fix",
        files=too_many,
        data={"preset": "jpg-1mb", "token": token},
    )
    assert denied.status_code == 400
    assert "Too many files" in denied.json()["detail"]
    assert client.app.state.job_queue.published == []

    allowed = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb", "token": token},
    )
    assert allowed.status_code == 202


def test_one_time_token_restored_when_pack_file_too_large(client, monkeypatch):
    """A 413 size rejection after consume must restore the one-time token."""
    _enable_paywall(monkeypatch)
    original_cap = images._max_upload_bytes
    monkeypatch.setattr(images, "_max_upload_bytes", lambda *, for_fix: 10)
    token = mint_token("batch")
    denied = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb", "token": token},
    )
    assert denied.status_code == 413
    assert client.app.state.job_queue.published == []

    # Restore the real size cap so the follow-up pack can be stored.
    monkeypatch.setattr(images, "_max_upload_bytes", original_cap)
    allowed = client.post(
        "/img/fix",
        files=_pack_files(),
        data={"preset": "jpg-1mb", "token": token},
    )
    assert allowed.status_code == 202


def test_free_fix_returns_429_when_limiter_refuses(client, monkeypatch):
    """Once the per-IP free-fix limiter refuses, /fix returns 429."""
    # Fresh limiter so this case is deterministic and cannot leak into other tests.
    monkeypatch.setattr(images, "_fix_limiter", SlidingWindowLimiter(limit=1, window_seconds=60))
    files = {"files": ("a.png", io.BytesIO(_png_bytes()), "image/png")}
    first = client.post("/img/fix", files=files, data={"preset": "jpg-1mb"})
    assert first.status_code == 202
    second = client.post(
        "/img/fix",
        files={"files": ("b.png", io.BytesIO(_png_bytes()), "image/png")},
        data={"preset": "jpg-1mb"},
    )
    assert second.status_code == 429
    assert "free fixes" in second.json()["detail"]
    assert client.app.state.job_queue.published == [first.json()["job_id"]]
