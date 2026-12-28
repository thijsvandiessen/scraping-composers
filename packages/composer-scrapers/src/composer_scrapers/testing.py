"""Shared test support for the scrapers."""

from __future__ import annotations

from .base import FetchOptions

#: What an adapter needs to open a session: a contact email. No mirror, so a
#: test never writes one to disk.
TEST_OPTIONS = FetchOptions(contact_email="test-contact@example.com")
