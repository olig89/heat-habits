"""Fixtures for the Home Assistant layer tests."""

import json
import math
import re
from pathlib import Path

import pytest

OPEN_METEO_URL = re.compile(r"^https://api\.open-meteo\.com/v1/forecast")
OPEN_METEO_REPLY = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "open_meteo" / "basic.json").read_text(encoding="utf-8"))
# The recorded reply predates temperature_2m (HH-31): add a made-up outdoor temperature per hour
# (a daily swing around 3 °C), so the forecast path is exercised.
OPEN_METEO_REPLY["hourly"]["temperature_2m"] = [
    round(3.0 + 4.0 * math.sin((t / 3600 % 24 - 9) / 24 * 2 * math.pi), 1) for t in OPEN_METEO_REPLY["hourly"]["time"]]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def open_meteo(aioclient_mock):
    """Open-Meteo answers with the recorded reply (tests never reach the network)."""
    aioclient_mock.get(OPEN_METEO_URL, json=OPEN_METEO_REPLY)
    return aioclient_mock
