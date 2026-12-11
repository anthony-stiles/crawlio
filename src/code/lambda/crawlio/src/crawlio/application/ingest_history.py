from dataclasses import dataclass, replace

from crawlio.domain.identity import IdentityError, ObjectVersion, Sequencer
from crawlio.domain.state import ObjectReceipts, Receipt


def write_of(version: ObjectVersion) -> Sequencer | None:
    if version.sequencer is None:
        return None
    try:
        return Sequencer(version.sequencer)
    except IdentityError:
        return None


def stored_write_of(receipt: Receipt) -> Sequencer | None:
    if receipt.sequencer is not None:
        return receipt.sequencer

    return write_of(receipt.version)


def written_after(version: ObjectVersion, other: ObjectVersion) -> bool:
    write = write_of(version)
    if write is None:
        return False
    other_write = write_of(other)

    return other_write is None or write > other_write


def seen_as_late_as(version: ObjectVersion, other: ObjectVersion) -> ObjectVersion:
    moments = [
        moment
        for moment in (version.last_modified, other.last_modified)
        if moment is not None
    ]
    if not moments:
        return version

    return replace(version, last_modified=max(moments))


@dataclass(frozen=True, slots=True)
class ReceiptHistory:
    receipts: ObjectReceipts
    notified: ObjectVersion

    @property
    def is_finalized(self) -> bool:
        return any(self._finalizes(receipt) for receipt in self.receipts.final)

    @property
    def in_flight_version(self) -> ObjectVersion | None:
        return next(
            (
                version
                for version in self.receipts.in_flight
                if self._announces(version, write_of(version))
            ),
            None,
        )

    def _finalizes(self, receipt: Receipt) -> bool:
        return self._announces(
            receipt.version, stored_write_of(receipt)
        ) or self._is_outdated_by(receipt)

    def _is_outdated_by(self, receipt: Receipt) -> bool:
        notified_write = write_of(self.notified)

        return (
            self._names(receipt.version)
            and notified_write is not None
            and receipt.sequencer is not None
            and receipt.sequencer > notified_write
        )

    def _announces(self, stored: ObjectVersion, stored_write: Sequencer | None) -> bool:
        notified_write = write_of(self.notified)

        return (
            self._names(stored)
            and notified_write is not None
            and notified_write == stored_write
        )

    def _names(self, stored: ObjectVersion) -> bool:
        return (
            stored.key == self.notified.key
            and stored.etag == self.notified.etag
            and (
                self.notified.version_id is None
                or stored.version_id == self.notified.version_id
            )
        )
