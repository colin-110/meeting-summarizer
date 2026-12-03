"""Smoke tests only talk to the deployed server, so they skip the local
MongoDB and Redis setup in tests/conftest.py (same fixture names, no-ops here)."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def _services():
    yield


@pytest.fixture(autouse=True)
def _isolated_data():
    yield
