"""No test uses the channels, keys or settings of the shell it was started in: a faked failure
sends an alert, and unless the test replaces the sender a real channel would get it."""

import os

import pytest
from fieldkit import testing

offline = pytest.fixture(autouse=True)(testing.offline)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in [
        n for n in os.environ if n.startswith(("OKIMONO_", "APPRISE_", "APNS_", "APP_VERSION"))
    ]:
        monkeypatch.delenv(name)
