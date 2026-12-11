import json
import logging
from collections.abc import Sequence

from crawlio.domain.events import Envelope
from crawlio.ports.event_sink import PublishResult

DEFAULT_NAME = "log"
COMPACT_JSON_SEPARATORS = (",", ":")


class LogSink:
    def __init__(self, logger: logging.Logger, name: str = DEFAULT_NAME) -> None:
        self._logger = logger
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        for envelope in envelopes:
            self._logger.info("%s", _compact_json(envelope))

        return PublishResult()


def _compact_json(envelope: Envelope) -> str:
    return json.dumps(envelope.to_dict(), separators=COMPACT_JSON_SEPARATORS)
