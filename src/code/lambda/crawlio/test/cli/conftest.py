import logging
from collections.abc import Iterator

import pytest

from ..adapters.aws.conftest import block_real_aws_calls, fake_aws_credentials

__all__ = ["block_real_aws_calls", "fake_aws_credentials", "restore_logging"]

CRAWLIO_LOGGER_NAME = "crawlio"


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    crawlio = logging.getLogger(CRAWLIO_LOGGER_NAME)
    root_handlers = root.handlers[:]
    root_level, crawlio_level = root.level, crawlio.level

    yield

    root.handlers[:] = root_handlers
    root.setLevel(root_level)
    crawlio.setLevel(crawlio_level)
