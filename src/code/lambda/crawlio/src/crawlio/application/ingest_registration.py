from collections.abc import Sequence

from crawlio.application.event_delivery import EventDelivery
from crawlio.application.ingest_work import CommittedWork, grouped
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import PartitionAvailable
from crawlio.domain.identity import PartitionRef
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.catalog import NotOwned
from crawlio.ports.clock import Clock


class TableRegistration:
    def __init__(
        self,
        registrar: PartitionRegistrar,
        delivery: EventDelivery,
        clock: Clock,
    ) -> None:
        self._registrar = registrar
        self._delivery = delivery
        self._clock = clock

    def register(self, group: Sequence[CommittedWork]) -> None:
        contract = group[0].contract
        if not contract.layout.keys:
            self._conclude_unpartitioned(group)
            return
        latest_table = group[-1].catalog_table
        partitions = grouped(group, lambda item: item.partition_values)
        try:
            self._registrar.register(
                latest_table, self._catalog_partitions(contract, partitions)
            )
        except NotOwned:
            self._ignore(group)
            return
        for values, items in partitions.items():
            self._announce(latest_table, values, items)

    @staticmethod
    def _catalog_partitions(
        contract: TableContract, partitions: dict[PartitionValues, list[CommittedWork]]
    ) -> list[CatalogPartition]:
        return [
            CatalogPartition(values, PartitionContents.directory_of(contract, values))
            for values in partitions
        ]

    @staticmethod
    def _conclude_unpartitioned(group: Sequence[CommittedWork]) -> None:
        for item in group:
            item.work.conclude(item.committed_receipt(None))

    @staticmethod
    def _ignore(group: Sequence[CommittedWork]) -> None:
        for item in group:
            item.work.conclude(item.receipt(ReceiptStatus.IGNORED))

    def _announce(
        self,
        table: CatalogTable,
        values: PartitionValues,
        items: Sequence[CommittedWork],
    ) -> None:
        partition = PartitionRef(table.ref, table.partition_keys, values)
        announcements = PartitionAvailable.announcements(
            partition,
            PartitionContents.directory_of(items[0].contract, values),
            [item.registered_object for item in items],
            self._clock.now(),
        )
        items_by_version = {item.version: item for item in items}
        for announcement in announcements:
            listed = [items_by_version[each.version] for each in announcement.objects]
            self._stage(announcement, partition, listed)

    def _stage(
        self,
        announcement: PartitionAvailable,
        partition: PartitionRef,
        listed: Sequence[CommittedWork],
    ) -> None:
        first = listed[0]
        envelopes = self._delivery.wrap(
            (announcement,), first.work.provenance(first.contract)
        )
        for item in listed:
            item.work.envelopes += envelopes
            item.work.conclude(item.committed_receipt(partition))
