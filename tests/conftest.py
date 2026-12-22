"""Shared fixtures: run the integration inside a real Home Assistant."""
import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/p2000 in every test."""
    yield
