from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def no_llm_key_check_over_the_network():
    with mock.patch("app.routes.llm_key_rejected", new=mock.AsyncMock(return_value=False)):
        yield
