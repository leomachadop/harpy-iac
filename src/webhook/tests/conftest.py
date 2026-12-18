import pytest

import handler


@pytest.fixture(autouse=True)
def _reset_handler_dependencies():
    handler.set_dependencies(None)
    yield
    handler.set_dependencies(None)
