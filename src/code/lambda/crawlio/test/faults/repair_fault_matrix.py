from dataclasses import dataclass
from datetime import timedelta

from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.schema import Schema

from ..application.application_fixtures import INVENTORY_SCHEMA
from ..application.ingest_fixtures import CONTRACT, MANUAL_CONTRACT, STRICT_CONTRACT
from .convergence import EVENTS
from .fault_matrix import (
    BOOTSTRAP_CONTRACT,
    CORRUPT,
    INVENTORY_FIRST,
    INVENTORY_SECOND,
    WITH_QUANTITY,
    StoredObject,
)

REGISTER = ReconcileAction.REGISTER
MARK_EMPTY = ReconcileAction.MARK_EMPTY
REMOVE = ReconcileAction.REMOVE
REPORT_VIOLATION = ReconcileAction.REPORT_VIOLATION

AVAILABLE = EventType.PARTITION_AVAILABLE
CHANGED = EventType.SCHEMA_CHANGED
PROPOSED = EventType.SCHEMA_CHANGE_PROPOSED
QUARANTINED = EventType.SCHEMA_QUARANTINED
REJECTED = EventType.OBJECT_REJECTED
EMPTY_CANDIDATE = EventType.PARTITION_EMPTY_CANDIDATE
REMOVED = EventType.PARTITION_REMOVED
VIOLATION = EventType.LAYOUT_VIOLATION

GET_TABLE = PortCall.CATALOG_GET_TABLE
CREATE_TABLE = PortCall.CATALOG_CREATE_TABLE
UPDATE_SCHEMA = PortCall.CATALOG_UPDATE_SCHEMA
GET_PARTITIONS = PortCall.CATALOG_GET_PARTITIONS
CREATE_PARTITIONS = PortCall.CATALOG_CREATE_PARTITIONS
DELETE_PARTITIONS = PortCall.CATALOG_DELETE_PARTITIONS
REMEMBER_SCHEMA = PortCall.STATE_REMEMBER_SCHEMA
RECORD_CHANGE = PortCall.STATE_RECORD_CHANGE
ADD_CHANGE = PortCall.STATE_ADD_CHANGE
FIND_CHANGE = PortCall.STATE_FIND_CHANGE
CHANGES = PortCall.STATE_CHANGES
FIND_PARTITION = PortCall.STATE_FIND_PARTITION
SAVE_PARTITION = PortCall.STATE_SAVE_PARTITION
PUBLISH = PortCall.SINK_PUBLISH
OPEN_OBJECT = PortCall.OBJECTS_OPEN
LIST_OBJECTS = PortCall.OBJECTS_LIST_OBJECTS

REDECIDES_INSTEAD_OF_REPLAYING_INTENT = (
    "deferred req17 (repair intent): repair re-decides instead of replaying intent, so the quarantine event "
    "the fault-free run published is never published"
)
REPAIR_GAP_INVARIANTS = (EVENTS,)
GRACE = CONTRACT.removal_grace

INSPECTED = (GET_TABLE, LIST_OBJECTS, OPEN_OBJECT)
REGISTERED_PARTITION = (FIND_PARTITION, SAVE_PARTITION)


@dataclass(frozen=True, slots=True)
class RepairFlow:
    name: str
    contract: TableContract
    table: Schema | None
    stored: tuple[StoredObject, ...]
    cataloged: bool
    empty_for: timedelta | None
    action: ReconcileAction
    outcomes: tuple[RepairOutcome, ...]
    emitted: tuple[EventType, ...]
    trace: tuple[PortCall, ...]
    created_before_retry: Schema | None = None

    @property
    def first_emitted(self) -> tuple[EventType, ...]:
        if self.created_before_retry is None:
            return self.emitted

        return self.emitted[:1]


REPAIR_FLOWS = (
    RepairFlow(
        name="register-new-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(INVENTORY_FIRST,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(AVAILABLE,),
        trace=(
            *INSPECTED,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            CREATE_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
        ),
    ),
    RepairFlow(
        name="register-two-objects",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(INVENTORY_FIRST, INVENTORY_SECOND),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(AVAILABLE,),
        trace=(
            *INSPECTED,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            CREATE_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
        ),
    ),
    RepairFlow(
        name="register-cataloged-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(INVENTORY_FIRST,),
        cataloged=True,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(AVAILABLE,),
        trace=(
            *INSPECTED,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
        ),
    ),
    RepairFlow(
        name="register-bootstrap",
        contract=BOOTSTRAP_CONTRACT,
        table=None,
        stored=(INVENTORY_FIRST,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(CHANGED, AVAILABLE),
        trace=(
            *INSPECTED,
            GET_TABLE,
            FIND_CHANGE,
            ADD_CHANGE,
            CREATE_TABLE,
            GET_TABLE,
            REMEMBER_SCHEMA,
            GET_PARTITIONS,
            CREATE_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
            CHANGES,
            RECORD_CHANGE,
        ),
    ),
    RepairFlow(
        name="register-evolve",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(WITH_QUANTITY,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(CHANGED, AVAILABLE),
        trace=(
            *INSPECTED,
            GET_TABLE,
            FIND_CHANGE,
            ADD_CHANGE,
            UPDATE_SCHEMA,
            GET_TABLE,
            REMEMBER_SCHEMA,
            GET_PARTITIONS,
            CREATE_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
            CHANGES,
            RECORD_CHANGE,
        ),
    ),
    RepairFlow(
        name="register-propose",
        contract=MANUAL_CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(WITH_QUANTITY,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REGISTERED,),
        emitted=(PROPOSED, AVAILABLE),
        trace=(
            *INSPECTED,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            GET_PARTITIONS,
            CREATE_PARTITIONS,
            *REGISTERED_PARTITION,
            PUBLISH,
        ),
    ),
    RepairFlow(
        name="register-quarantine",
        contract=STRICT_CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(WITH_QUANTITY,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.QUARANTINED,),
        emitted=(QUARANTINED,),
        trace=(*INSPECTED, GET_TABLE, CHANGES, ADD_CHANGE, PUBLISH),
    ),
    RepairFlow(
        name="register-corrupt-object",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(CORRUPT,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.REJECTED,),
        emitted=(REJECTED,),
        trace=(*INSPECTED, PUBLISH),
    ),
    RepairFlow(
        name="register-table-missing",
        contract=MANUAL_CONTRACT,
        table=None,
        stored=(INVENTORY_FIRST,),
        cataloged=False,
        empty_for=None,
        action=REGISTER,
        outcomes=(RepairOutcome.QUARANTINED, RepairOutcome.REGISTERED),
        emitted=(QUARANTINED, AVAILABLE),
        trace=(*INSPECTED, GET_TABLE, PUBLISH),
        created_before_retry=INVENTORY_SCHEMA,
    ),
    RepairFlow(
        name="mark-empty",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(),
        cataloged=True,
        empty_for=None,
        action=MARK_EMPTY,
        outcomes=(RepairOutcome.MARKED_EMPTY,),
        emitted=(EMPTY_CANDIDATE,),
        trace=(
            GET_TABLE,
            GET_PARTITIONS,
            LIST_OBJECTS,
            FIND_PARTITION,
            SAVE_PARTITION,
            PUBLISH,
        ),
    ),
    RepairFlow(
        name="remove-expired-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(),
        cataloged=True,
        empty_for=GRACE,
        action=REMOVE,
        outcomes=(RepairOutcome.REMOVED,),
        emitted=(REMOVED,),
        trace=(
            GET_TABLE,
            FIND_PARTITION,
            LIST_OBJECTS,
            GET_PARTITIONS,
            SAVE_PARTITION,
            DELETE_PARTITIONS,
            PUBLISH,
            SAVE_PARTITION,
        ),
    ),
    RepairFlow(
        name="remove-uncataloged-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(),
        cataloged=False,
        empty_for=GRACE,
        action=REMOVE,
        outcomes=(RepairOutcome.REMOVED,),
        emitted=(REMOVED,),
        trace=(
            GET_TABLE,
            FIND_PARTITION,
            LIST_OBJECTS,
            GET_PARTITIONS,
            PUBLISH,
            SAVE_PARTITION,
        ),
    ),
    RepairFlow(
        name="report-violation",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        stored=(),
        cataloged=False,
        empty_for=None,
        action=REPORT_VIOLATION,
        outcomes=(RepairOutcome.REPORTED,),
        emitted=(VIOLATION,),
        trace=(GET_TABLE, PUBLISH),
    ),
)

TABLE_MISSING_POINTS_BEFORE_DELIVERY = (
    "before catalog.get_table #1",
    "after catalog.get_table #1",
    "before objects.list_objects #1",
    "after objects.list_objects #1",
    "before objects.open #1",
    "after objects.open #1",
    "before catalog.get_table #2",
    "after catalog.get_table #2",
    "before sink.publish #1",
)
KNOWN_REPAIR_GAPS: dict[tuple[str, str], str] = {
    **{
        ("register-table-missing", point): REDECIDES_INSTEAD_OF_REPLAYING_INTENT
        for point in TABLE_MISSING_POINTS_BEFORE_DELIVERY
    },
    (
        "register-table-missing",
        f"refused {QUARANTINED.value}",
    ): REDECIDES_INSTEAD_OF_REPLAYING_INTENT,
}
