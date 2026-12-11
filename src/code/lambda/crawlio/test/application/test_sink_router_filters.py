import pytest
from crawlio.application.sink_router import SinkFilter
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, EventType

from .sink_router_fixtures import event_type_filter, make_envelope

EVENT_TYPES = list(EventType)
ORIGINS = list(EventOrigin)
MODES = list(TableMode)
LISTED_TYPES = [EventType.PARTITION_AVAILABLE, EventType.SCHEMA_CHANGED]
UNLISTED_TYPES = [
    event_type for event_type in EventType if event_type not in LISTED_TYPES
]


class TestSinkFilterMatching:
    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    @pytest.mark.parametrize("origin", ORIGINS)
    @pytest.mark.parametrize("mode", MODES)
    def test_an_empty_filter_matches_every_envelope(
        self, event_type: EventType, origin: EventOrigin, mode: TableMode
    ) -> None:
        envelope = make_envelope("e1", event_type, origin, mode)

        assert SinkFilter().matches(envelope)

    @pytest.mark.parametrize("event_type", LISTED_TYPES)
    @pytest.mark.parametrize("origin", ORIGINS)
    @pytest.mark.parametrize("mode", MODES)
    def test_an_event_type_filter_matches_each_listed_type_whatever_the_origin_and_mode(
        self, event_type: EventType, origin: EventOrigin, mode: TableMode
    ) -> None:
        sink_filter = event_type_filter(*LISTED_TYPES)

        assert sink_filter.matches(make_envelope("e1", event_type, origin, mode))

    @pytest.mark.parametrize("event_type", UNLISTED_TYPES)
    def test_an_event_type_filter_rejects_every_unlisted_type(
        self, event_type: EventType
    ) -> None:
        sink_filter = event_type_filter(*LISTED_TYPES)

        assert not sink_filter.matches(make_envelope("e1", event_type))

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_an_origin_filter_matches_the_listed_origin_whatever_the_event_type(
        self, event_type: EventType
    ) -> None:
        sink_filter = SinkFilter(origins=frozenset({EventOrigin.RECONCILE}))

        assert sink_filter.matches(
            make_envelope("e1", event_type, origin=EventOrigin.RECONCILE)
        )

    def test_an_origin_filter_rejects_an_unlisted_origin(self) -> None:
        sink_filter = SinkFilter(origins=frozenset({EventOrigin.RECONCILE}))

        assert not sink_filter.matches(
            make_envelope("e1", origin=EventOrigin.NOTIFICATION)
        )

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_a_mode_filter_matches_the_listed_mode_whatever_the_event_type(
        self, event_type: EventType
    ) -> None:
        sink_filter = SinkFilter(modes=frozenset({TableMode.SHADOW}))

        assert sink_filter.matches(
            make_envelope("e1", event_type, mode=TableMode.SHADOW)
        )

    def test_a_mode_filter_rejects_an_unlisted_mode(self) -> None:
        sink_filter = SinkFilter(modes=frozenset({TableMode.SHADOW}))

        assert not sink_filter.matches(make_envelope("e1", mode=TableMode.ACTIVE))

    def test_a_filter_listing_every_origin_and_mode_matches_everything(self) -> None:
        sink_filter = SinkFilter(origins=frozenset(ORIGINS), modes=frozenset(MODES))

        assert sink_filter.matches(
            make_envelope("e1", origin=EventOrigin.RECONCILE, mode=TableMode.SHADOW)
        )

    @pytest.mark.parametrize(
        "sink_filter",
        [
            pytest.param(SinkFilter(event_types=frozenset()), id="event-types"),
            pytest.param(SinkFilter(origins=frozenset()), id="origins"),
            pytest.param(SinkFilter(modes=frozenset()), id="modes"),
        ],
    )
    def test_a_dimension_listing_nothing_matches_no_envelope(
        self, sink_filter: SinkFilter
    ) -> None:
        envelope = make_envelope("e1")

        assert not sink_filter.matches(envelope)


class TestSinkFilterCombinedDimensions:
    COMBINED = SinkFilter(
        event_types=frozenset(LISTED_TYPES),
        origins=frozenset({EventOrigin.RECONCILE}),
        modes=frozenset({TableMode.ACTIVE}),
    )

    @pytest.mark.parametrize("event_type", LISTED_TYPES)
    def test_matches_when_every_dimension_matches(self, event_type: EventType) -> None:
        envelope = make_envelope(
            "e1", event_type, EventOrigin.RECONCILE, TableMode.ACTIVE
        )

        assert self.COMBINED.matches(envelope)

    @pytest.mark.parametrize(
        ("event_type", "origin", "mode"),
        [
            pytest.param(
                EventType.LAYOUT_VIOLATION,
                EventOrigin.RECONCILE,
                TableMode.ACTIVE,
                id="only-the-event-type-differs",
            ),
            pytest.param(
                EventType.PARTITION_AVAILABLE,
                EventOrigin.NOTIFICATION,
                TableMode.ACTIVE,
                id="only-the-origin-differs",
            ),
            pytest.param(
                EventType.PARTITION_AVAILABLE,
                EventOrigin.RECONCILE,
                TableMode.SHADOW,
                id="only-the-mode-differs",
            ),
            pytest.param(
                EventType.LAYOUT_VIOLATION,
                EventOrigin.NOTIFICATION,
                TableMode.SHADOW,
                id="every-dimension-differs",
            ),
        ],
    )
    def test_rejects_an_envelope_that_misses_any_dimension(
        self, event_type: EventType, origin: EventOrigin, mode: TableMode
    ) -> None:
        envelope = make_envelope("e1", event_type, origin, mode)

        assert not self.COMBINED.matches(envelope)
