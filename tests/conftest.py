"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def _delete_form_on(monkeypatch):
    """Tests expect the delete form, whatever this computer's own bridge.json says."""
    from abletonlivemcp import server

    real = server.load_config
    monkeypatch.setattr(
        server, "load_config", lambda: {k: v for k, v in real().items() if k != "confirm_deletes"}
    )
