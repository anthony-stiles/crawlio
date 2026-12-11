from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from zoneinfo import ZoneInfo

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_discovery import (
    CatalogedPartitions,
    ContractDirectories,
    PartitionDiscovery,
    WalkDiscovery,
    WindowedDiscovery,
)
from crawlio.application.time_windowed_layout import TimeWindowedLayout
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import PartitionState
from crawlio.ports.clock import Clock
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.state_store import StateStore


class ReconcileError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReconcileScope:
    lookback: timedelta | None
    start: datetime | None = None

    def __post_init__(self) -> None:
        if self.lookback is not None and self.start is not None:
            raise ReconcileError("a scope has a lookback or a start, not both")

    @classmethod
    def recent(cls, lookback: timedelta) -> ReconcileScope:
        if lookback <= timedelta(0):
            raise ReconcileError(f"lookback must be positive, got {lookback}")

        return cls(lookback)

    @classmethod
    def since(cls, start: datetime) -> ReconcileScope:
        if start.utcoffset() is None:
            raise ReconcileError(f"start must carry a timezone, got {start}")

        return cls(None, start.astimezone(UTC))

    @classmethod
    def all(cls) -> ReconcileScope:
        return cls(None)

    def window_start(self, now: datetime) -> datetime | None:
        if self.lookback is None:
            return self.start

        return now - self.lookback


class ReconcilePlanner:
    def __init__(
        self,
        catalog: OwnedCatalog,
        objects: ObjectStore,
        contents: PartitionContents,
        state: StateStore,
        clock: Clock,
    ) -> None:
        self._catalog = catalog
        self._objects = objects
        self._contents = contents
        self._state = state
        self._clock = clock

    def plan(
        self, contract: TableContract, scope: ReconcileScope, apply: bool
    ) -> Iterator[ReconcileItem]:
        now = self._clock.now()
        self._reject_future_start(scope, now)
        if not contract.layout.keys:
            return
        discovery = self._discovery_for(contract, scope, now)
        found = discovery.directories()
        cataloged = self._cataloged(contract, discovery)

        yield from self._registrations(
            contract, apply, found.with_data - cataloged.fitting
        )
        yield from self._emptiness(
            contract, apply, now, cataloged.fitting - found.with_data
        )
        yield from self._violations(
            contract, apply, {*found.violations, *cataloged.misfits}
        )

    @staticmethod
    def _reject_future_start(scope: ReconcileScope, now: datetime) -> None:
        if scope.start is not None and scope.start > now:
            raise ReconcileError(
                f"start {scope.start.isoformat()} is later than now {now.isoformat()}"
            )

    def _discovery_for(
        self, contract: TableContract, scope: ReconcileScope, now: datetime
    ) -> PartitionDiscovery:
        directories = ContractDirectories(contract, self._objects, self._contents)
        windowed = TimeWindowedLayout.of(contract.layout)
        window_start = scope.window_start(now)
        if window_start is None or windowed is None:
            return WalkDiscovery(directories, self._catalog)
        candidates = windowed.values_between(
            window_start, now, ZoneInfo(contract.timezone)
        )

        return WindowedDiscovery(directories, self._catalog, candidates)

    def _cataloged(
        self, contract: TableContract, discovery: PartitionDiscovery
    ) -> CatalogedPartitions:
        table = self._catalog.get_table(self._table_of(contract))
        if table is None:
            return CatalogedPartitions(frozenset(), frozenset())

        return discovery.cataloged(table)

    def _registrations(
        self, contract: TableContract, apply: bool, missing: Iterable[PartitionValues]
    ) -> Iterator[ReconcileItem]:
        for values in sorted(missing):
            yield self._partition_item(
                contract, values, ReconcileAction.REGISTER, apply
            )

    def _emptiness(
        self,
        contract: TableContract,
        apply: bool,
        now: datetime,
        without_data: Iterable[PartitionValues],
    ) -> Iterator[ReconcileItem]:
        for values in sorted(without_data):
            action = self._emptiness_action(contract, values, now)
            yield self._partition_item(contract, values, action, apply)

    def _violations(
        self, contract: TableContract, apply: bool, locations: Iterable[S3Location]
    ) -> Iterator[ReconcileItem]:
        for location in sorted(locations, key=attrgetter("uri")):
            yield ReconcileItem(
                self._table_of(contract),
                (),
                ReconcileAction.REPORT_VIOLATION,
                location,
                apply,
            )

    def _emptiness_action(
        self, contract: TableContract, values: PartitionValues, now: datetime
    ) -> ReconcileAction:
        state = self._state.find_partition(self._table_of(contract), values)
        if self._stayed_empty_beyond(contract.removal_grace, state, now):
            return ReconcileAction.REMOVE

        return ReconcileAction.MARK_EMPTY

    @staticmethod
    def _stayed_empty_beyond(
        grace: timedelta, state: PartitionState | None, now: datetime
    ) -> bool:
        if state is None or state.empty_since is None:
            return False

        return state.empty_since + grace <= now

    def _partition_item(
        self,
        contract: TableContract,
        values: PartitionValues,
        action: ReconcileAction,
        apply: bool,
    ) -> ReconcileItem:
        directory = self._contents.directory_of(contract, values)

        return ReconcileItem(self._table_of(contract), values, action, directory, apply)

    @staticmethod
    def _table_of(contract: TableContract) -> TableRef:
        return TableRef(contract.database, contract.name)
