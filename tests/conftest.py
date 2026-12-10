import pytest


@pytest.fixture(autouse=True)
def _no_real_net_checks(monkeypatch):
    """Connection checks are off in tests (always online) unless a test passes its own NetMonitor."""
    monkeypatch.setenv('LS_NET_CHECK_URLS', '')
