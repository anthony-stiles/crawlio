from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor

from crawlio.application.ingest_work import LocatedWork
from crawlio.application.object_integrity import FencedInspection, ObjectIntegrity


class ParallelInspection:
    def __init__(self, integrity: ObjectIntegrity, max_workers: int) -> None:
        self._integrity = integrity
        self._max_workers = max_workers

    def inspect_all(
        self, items: Sequence[LocatedWork]
    ) -> list[Future[FencedInspection]]:
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            return [pool.submit(self._inspect, item) for item in items]

    def _inspect(self, item: LocatedWork) -> FencedInspection:
        return self._integrity.inspect_fenced(item.contract, item.version)
