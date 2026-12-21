"""Upload filename sanitization for download, ZIP, and fixer report names."""

import pytest

from app.routers.images import _safe_name

FALLBACK = "image-1.png"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        # Plain names and names with spaces or parentheses stay intact.
        ("photo.png", "photo.png"),
        ("My Photo (1).png", "My Photo (1).png"),
        # POSIX paths keep only the final component.
        ("folder/photo.png", "photo.png"),
        ("/tmp/uploads/photo.png", "photo.png"),
        # Windows paths are reduced even on POSIX hosts.
        (r"C:\Users\alice\photo.png", "photo.png"),
        (r"..\..\evil.png", "evil.png"),
        (r"folder\photo.png", "photo.png"),
        # Traversal and unusable names fall back.
        (None, FALLBACK),
        ("", FALLBACK),
        (".", FALLBACK),
        ("..", FALLBACK),
        ("/", FALLBACK),
        ("\\", FALLBACK),
        ("folder/..", FALLBACK),
        (r"..\..", FALLBACK),
    ],
)
def test_safe_name(filename, expected):
    # Each case must yield a basename or the provided fallback.
    assert _safe_name(filename, FALLBACK) == expected
