import pytest
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.ports.event_sink import EventSink, PublishResult

from ...contracts.event_sink_contract import (
    EventSinkContract,
    ids_of,
    stray_object_envelopes,
)

FIRST_BATCH = stray_object_envelopes(3)
SECOND_BATCH = stray_object_envelopes(2, first_number=3)
FIRST, SECOND, THIRD = FIRST_BATCH
UNRELATED_ID = "unrelated"


class TestRecordingSink(EventSinkContract):
    @pytest.fixture
    def event_sink(self) -> EventSink:
        return RecordingSink()

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        assert isinstance(event_sink, RecordingSink)

        return ids_of(event_sink.published)


class TestFailingSinkWithUnrelatedIds(EventSinkContract):
    @pytest.fixture
    def event_sink(self) -> EventSink:
        return FailingSink.failing({UNRELATED_ID})

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        assert isinstance(event_sink, FailingSink)

        return ids_of(event_sink.published)


class TestPublishResult:
    def test_reports_no_failures_by_default(self) -> None:
        result = PublishResult()

        assert result.failed_ids == frozenset()
        assert result.all_accepted

    def test_reports_the_failed_ids_it_was_given(self) -> None:
        result = PublishResult(frozenset({"first", "second"}))

        assert result.failed_ids == frozenset({"first", "second"})

    def test_is_not_all_accepted_when_any_id_failed(self) -> None:
        result = PublishResult(frozenset({"first"}))

        assert not result.all_accepted


class TestRecordingSinkRecording:
    def test_is_named_recording_by_default(self) -> None:
        assert RecordingSink().name == "recording"

    def test_is_named_as_requested(self) -> None:
        assert RecordingSink("audit").name == "audit"

    def test_has_published_nothing_at_first(self) -> None:
        assert RecordingSink().published == ()

    def test_records_a_batch_in_publish_order(self) -> None:
        sink = RecordingSink()

        sink.publish(FIRST_BATCH)

        assert sink.published == tuple(FIRST_BATCH)

    def test_records_batches_in_the_order_they_were_published(self) -> None:
        sink = RecordingSink()

        sink.publish(FIRST_BATCH)
        sink.publish(SECOND_BATCH)

        assert sink.published == tuple(FIRST_BATCH + SECOND_BATCH)

    def test_keeps_an_earlier_view_of_the_published_envelopes_unchanged(self) -> None:
        sink = RecordingSink()
        sink.publish(FIRST_BATCH)
        earlier_view = sink.published

        sink.publish(SECOND_BATCH)

        assert earlier_view == tuple(FIRST_BATCH)

    def test_accepts_everything(self) -> None:
        sink = RecordingSink()

        result = sink.publish(FIRST_BATCH)

        assert result.all_accepted
        assert result.failed_ids == frozenset()


class TestFailingSinkNaming:
    def test_failing_all_is_named_failing_by_default(self) -> None:
        assert FailingSink.failing_all().name == "failing"

    def test_failing_all_is_named_as_requested(self) -> None:
        assert FailingSink.failing_all(name="flaky").name == "flaky"

    def test_failing_selected_ids_is_named_failing_by_default(self) -> None:
        assert FailingSink.failing({FIRST.id}).name == "failing"

    def test_failing_selected_ids_is_named_as_requested(self) -> None:
        assert FailingSink.failing({FIRST.id}, name="flaky").name == "flaky"


class TestFailingSinkFailingAll:
    def test_reports_every_published_id_as_failed(self) -> None:
        sink = FailingSink.failing_all()

        result = sink.publish(FIRST_BATCH)

        assert result.failed_ids == frozenset(ids_of(FIRST_BATCH))

    def test_is_not_all_accepted(self) -> None:
        sink = FailingSink.failing_all()

        result = sink.publish(FIRST_BATCH)

        assert not result.all_accepted

    def test_records_nothing(self) -> None:
        sink = FailingSink.failing_all()

        sink.publish(FIRST_BATCH)

        assert sink.published == ()

    def test_accepts_an_empty_batch(self) -> None:
        sink = FailingSink.failing_all()

        result = sink.publish(())

        assert result.all_accepted

    def test_reports_only_the_ids_of_each_publish(self) -> None:
        sink = FailingSink.failing_all()
        sink.publish(FIRST_BATCH)

        result = sink.publish(SECOND_BATCH)

        assert result.failed_ids == frozenset(ids_of(SECOND_BATCH))


class TestFailingSinkFailingSelectedIds:
    def test_reports_the_selected_ids_that_were_published(self) -> None:
        sink = FailingSink.failing({FIRST.id, THIRD.id})

        result = sink.publish(FIRST_BATCH)

        assert result.failed_ids == frozenset({FIRST.id, THIRD.id})

    def test_does_not_report_selected_ids_that_were_not_published(self) -> None:
        sink = FailingSink.failing({SECOND.id, UNRELATED_ID})

        result = sink.publish(FIRST_BATCH)

        assert result.failed_ids == frozenset({SECOND.id})

    def test_is_not_all_accepted_when_a_selected_id_was_published(self) -> None:
        sink = FailingSink.failing({SECOND.id})

        result = sink.publish(FIRST_BATCH)

        assert not result.all_accepted

    def test_is_all_accepted_when_no_selected_id_was_published(self) -> None:
        sink = FailingSink.failing({UNRELATED_ID})

        result = sink.publish(FIRST_BATCH)

        assert result.all_accepted
        assert result.failed_ids == frozenset()

    def test_records_only_the_accepted_envelopes_in_publish_order(self) -> None:
        sink = FailingSink.failing({SECOND.id})

        sink.publish(FIRST_BATCH)

        assert sink.published == (FIRST, THIRD)

    def test_records_accepted_envelopes_of_every_publish(self) -> None:
        sink = FailingSink.failing({SECOND.id})

        sink.publish(FIRST_BATCH)
        sink.publish(SECOND_BATCH)

        assert sink.published == (FIRST, THIRD, *SECOND_BATCH)

    def test_records_the_accepted_envelopes_again_when_the_batch_is_published_again(
        self,
    ) -> None:
        sink = FailingSink.failing({SECOND.id})
        sink.publish(FIRST_BATCH)

        result = sink.publish(FIRST_BATCH)

        assert result.failed_ids == frozenset({SECOND.id})
        assert sink.published == (FIRST, THIRD, FIRST, THIRD)

    def test_keeps_an_earlier_view_of_the_published_envelopes_unchanged(self) -> None:
        sink = FailingSink.failing({SECOND.id})
        sink.publish(FIRST_BATCH)
        earlier_view = sink.published

        sink.publish(SECOND_BATCH)

        assert earlier_view == (FIRST, THIRD)

    def test_keeps_failing_a_selected_id_on_every_publish(self) -> None:
        sink = FailingSink.failing({FIRST.id})
        sink.publish(FIRST_BATCH)

        result = sink.publish([FIRST])

        assert result.failed_ids == frozenset({FIRST.id})
        assert sink.published == (SECOND, THIRD)

    def test_keeps_failing_ids_given_as_a_one_shot_iterable_on_every_publish(
        self,
    ) -> None:
        sink = FailingSink.failing(envelope.id for envelope in [FIRST, SECOND])
        sink.publish(FIRST_BATCH)

        result = sink.publish(FIRST_BATCH)

        assert result.failed_ids == frozenset({FIRST.id, SECOND.id})

    def test_has_published_nothing_at_first(self) -> None:
        assert FailingSink.failing({FIRST.id}).published == ()
