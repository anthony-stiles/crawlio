import pytest
from crawlio.application.ingest_history import write_of, written_after
from crawlio.domain.identity import ObjectKey, ObjectVersion, Sequencer

KEY = ObjectKey("example-lake", "lake/inventory/part-0.parquet")


def version_written_at(sequencer: str | None) -> ObjectVersion:
    return ObjectVersion(KEY, 10, "etag-1", sequencer=sequencer)


class TestWriteOf:
    def test_is_the_normalised_sequencer_the_version_carries(self) -> None:
        assert write_of(version_written_at("0055aed6")) == Sequencer("0055AED6")

    @pytest.mark.parametrize("sequencer", [None, "not-hex"])
    def test_is_unknown_without_a_usable_sequencer(self, sequencer: str | None) -> None:
        assert write_of(version_written_at(sequencer)) is None


class TestWrittenAfter:
    @pytest.mark.parametrize(
        ("sequencer", "other", "expected"),
        [
            ("0000000F", "00000003", True),
            ("00000003", "0000000F", False),
            ("0000000F", "0000000F", False),
            ("0000000F", None, True),
            ("0000000F", "not-hex", True),
            (None, "00000003", False),
            ("not-hex", "00000003", False),
            (None, None, False),
        ],
    )
    def test_needs_a_valid_sequencer_greater_than_any_valid_one_of_the_other(
        self, sequencer: str | None, other: str | None, expected: bool
    ) -> None:
        assert (
            written_after(version_written_at(sequencer), version_written_at(other))
            is expected
        )
