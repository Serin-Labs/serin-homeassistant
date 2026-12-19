"""A mock Serin controller that serves the Common API from fixture files.

    from serin_mock import start_mock
    mock = await start_mock("hub")      # or "single", or a fixture path
    ...                                 # mock.url, mock.controller
    await mock.close()

Run one from the command line with `python -m serin_mock serve`.
"""

from .fixtures import FIXTURES_DIR, load_fixture
from .server import MockServer, RunningMock, start_mock
from .state import Controller

__all__ = ["FIXTURES_DIR", "Controller", "MockServer", "RunningMock", "load_fixture", "start_mock"]
