import pytest

import handler
import power_consumer


@pytest.fixture(autouse=True)
def _reset_handler_dependencies():
    handler.set_dependencies(None)
    power_consumer.set_dependencies(None)
    yield
    handler.set_dependencies(None)
    power_consumer.set_dependencies(None)
