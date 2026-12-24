"""Shared fixtures: run the integration inside a real Home Assistant."""
from unittest.mock import patch

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/p2000 in every test."""
    yield


@pytest.fixture(autouse=True)
def no_live_stream():
    """No real connection to the V-P2000 stream; tests feed it by hand."""
    with patch("custom_components.p2000.stream.P2000Stream.start"):
        yield
