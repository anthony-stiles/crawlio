from collections.abc import Iterator
from datetime import timedelta

import pytest
from crawlio.adapters.system.embedded_metrics import METRICS_LOGGER_NAME
from crawlio.application.metrics import MetricName
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.handlers import reconcile
from crawlio.handlers.lambda_runtime import LazyRuntime
from crawlio.handlers.settings import DRY_RUN_VARIABLE, LOG_LEVEL_VARIABLE
from crawlio.ports.errors import TransientError
from moto import mock_aws

from .aws_fixtures import MotoLake, new_session, runtime_environment, runtime_settings
from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import INVENTORY_REF, config_document
from .test_lambda_runtime import ColdStart, restored_root_logger
from .test_plan_table_stuck_changes import (
    PlanTableRig,
    QueryRecordingStateStore,
    table_event,
)


class StateStoreFailingAfterResults(QueryRecordingStateStore):
    def __init__(self, failure: TransientError) -> None:
        super().__init__()
        self._failure = failure

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        yield from super().changes(ref, status)
        raise self._failure


class TestPlanTableStateQuery:
    def test_does_not_log_a_partial_count_when_iteration_fails(self) -> None:
        failure = TransientError("dynamodb:Query", "ThrottlingException")
        rig = PlanTableRig(state=StateStoreFailingAfterResults(failure))
        rig.seed_change("stuck", timedelta(hours=2))

        with pytest.raises(TransientError) as raised:
            rig.plan_table()

        assert raised.value is failure
        assert rig.state.queries == [(INVENTORY_REF, ChangeStatus.APPLYING)]
        assert rig.log.counts == []
        assert rig.archive.names == []


class TestPlanTableLambdaMetrics:
    def test_writes_zero_once_per_invocation_with_error_logging_and_dry_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        environment = runtime_environment(
            {LOG_LEVEL_VARIABLE: "ERROR", DRY_RUN_VARIABLE: "true"}
        )
        cold_start = ColdStart(environment)
        monkeypatch.setattr(
            reconcile, "LAMBDA_RUNTIME", LazyRuntime(cold_start.builder.build)
        )
        with mock_aws(), restored_root_logger():
            lake = MotoLake.create(new_session(), runtime_settings())
            lake.put_config(config_document())
            lake.create_inventory_table()

            reconcile.plan_table(table_event(), FakeLambdaContext())
            reconcile.plan_table(
                table_event(), FakeLambdaContext(aws_request_id="request-2")
            )

        assert cold_start.session_requests == 1
        entries = cold_start.entries_of(METRICS_LOGGER_NAME)
        assert [entry["level"] for entry in entries] == ["INFO", "INFO"]
        assert [entry[MetricName.STUCK_CHANGES.value] for entry in entries] == [0, 0]
