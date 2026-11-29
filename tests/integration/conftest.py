"""Fixtures for the Home Assistant layer tests."""

import json
import re
from pathlib import Path

import pytest

OPEN_METEO_URL = re.compile(r"^https://api\.open-meteo\.com/v1/forecast")
OPEN_METEO_REPLY = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "open_meteo" / "basic.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def open_meteo(aioclient_mock):
    """Open-Meteo answers with the recorded reply (tests never reach the network)."""
    aioclient_mock.get(OPEN_METEO_URL, json=OPEN_METEO_REPLY)
    return aioclient_mock
