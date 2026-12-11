from dataclasses import FrozenInstanceError

import pytest
from crawlio.domain.counts import RecordCount, RecordCountError, RecordCountQuality
from hypothesis import given
from hypothesis import strategies as st


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


class TestRecordCountConstruction:
    @pytest.mark.parametrize("value", [0, 12])
    def test_exact_carries_value_and_quality(self, value: int) -> None:
        count = RecordCount.exact(value)

        assert count.value == value
        assert count.quality is RecordCountQuality.EXACT

    def test_estimated_carries_value_and_quality(self) -> None:
        count = RecordCount.estimated(5)

        assert count.value == 5
        assert count.quality is RecordCountQuality.ESTIMATED

    def test_unknown_has_no_value(self) -> None:
        count = RecordCount.unknown()

        assert count.value is None
        assert count.quality is RecordCountQuality.UNKNOWN

    @pytest.mark.parametrize(
        ("value", "quality"),
        [
            (0, RecordCountQuality.EXACT),
            (7, RecordCountQuality.ESTIMATED),
            (None, RecordCountQuality.UNKNOWN),
        ],
    )
    def test_direct_construction_accepts_consistent_pairs(
        self, value: int | None, quality: RecordCountQuality
    ) -> None:
        count = RecordCount(value, quality)

        assert count.value == value
        assert count.quality is quality

    @given(st.integers(min_value=0))
    def test_any_non_negative_value_is_accepted(self, value: int) -> None:
        assert RecordCount.exact(value).value == value
        assert RecordCount.estimated(value).value == value


class TestRecordCountValidation:
    @pytest.mark.parametrize(
        ("value", "quality"),
        [
            (None, RecordCountQuality.EXACT),
            (None, RecordCountQuality.ESTIMATED),
            (-1, RecordCountQuality.EXACT),
            (-1, RecordCountQuality.ESTIMATED),
            (0, RecordCountQuality.UNKNOWN),
            (3, RecordCountQuality.UNKNOWN),
        ],
    )
    def test_rejects_direct_construction_with_inconsistent_pairs(
        self, value: int | None, quality: RecordCountQuality
    ) -> None:
        with pytest.raises(RecordCountError):
            RecordCount(value, quality)

    def test_rejects_negative_exact_count(self) -> None:
        with pytest.raises(RecordCountError):
            RecordCount.exact(-1)

    def test_rejects_negative_estimated_count(self) -> None:
        with pytest.raises(RecordCountError):
            RecordCount.estimated(-1)

    @given(st.integers(max_value=-1))
    def test_rejects_any_negative_value(self, value: int) -> None:
        with pytest.raises(RecordCountError):
            RecordCount.exact(value)
        with pytest.raises(RecordCountError):
            RecordCount.estimated(value)

    @pytest.mark.parametrize("flag", [True, False])
    def test_rejects_a_boolean_exact_count(self, flag: bool) -> None:
        with pytest.raises(RecordCountError):
            RecordCount.exact(flag)

    @pytest.mark.parametrize("flag", [True, False])
    def test_rejects_a_boolean_estimated_count(self, flag: bool) -> None:
        with pytest.raises(RecordCountError):
            RecordCount.estimated(flag)

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize("quality", list(RecordCountQuality))
    def test_rejects_direct_construction_with_a_boolean_value(
        self, flag: bool, quality: RecordCountQuality
    ) -> None:
        with pytest.raises(RecordCountError):
            RecordCount(flag, quality)


class TestRecordCountEquality:
    def test_counts_with_same_value_and_quality_are_equal(self) -> None:
        assert RecordCount.exact(5) == RecordCount.exact(5)
        assert RecordCount.estimated(5) == RecordCount.estimated(5)
        assert RecordCount.unknown() == RecordCount.unknown()

    def test_counts_differ_by_value(self) -> None:
        assert RecordCount.exact(5) != RecordCount.exact(6)

    def test_counts_differ_by_quality(self) -> None:
        assert RecordCount.exact(5) != RecordCount.estimated(5)

    def test_factories_equal_direct_construction(self) -> None:
        assert RecordCount.exact(5) == RecordCount(5, RecordCountQuality.EXACT)
        assert RecordCount.unknown() == RecordCount(None, RecordCountQuality.UNKNOWN)

    def test_cannot_be_modified(self) -> None:
        count = RecordCount.exact(5)

        with pytest.raises(FrozenInstanceError):
            assign(count, "value", 6)


class TestRecordCountHashing:
    def test_equal_counts_collapse_in_a_set(self) -> None:
        counts = {
            RecordCount.exact(5),
            RecordCount(5, RecordCountQuality.EXACT),
            RecordCount.estimated(5),
            RecordCount.unknown(),
            RecordCount.unknown(),
        }

        assert counts == {
            RecordCount.exact(5),
            RecordCount.estimated(5),
            RecordCount.unknown(),
        }

    def test_can_key_a_mapping_by_count(self) -> None:
        labels = {RecordCount.exact(0): "empty", RecordCount.unknown(): "unknown"}

        assert labels[RecordCount.exact(0)] == "empty"
        assert labels[RecordCount(None, RecordCountQuality.UNKNOWN)] == "unknown"
        assert RecordCount.estimated(0) not in labels

    @given(st.integers(min_value=0))
    def test_equal_counts_have_equal_hashes(self, value: int) -> None:
        assert hash(RecordCount.exact(value)) == hash(
            RecordCount(value, RecordCountQuality.EXACT)
        )


class TestRecordCountQuality:
    @pytest.mark.parametrize(
        ("quality", "text"),
        [
            (RecordCountQuality.EXACT, "exact"),
            (RecordCountQuality.ESTIMATED, "estimated"),
            (RecordCountQuality.UNKNOWN, "unknown"),
        ],
    )
    def test_serialises_to_its_string_value(
        self, quality: RecordCountQuality, text: str
    ) -> None:
        assert str(quality) == text
        assert RecordCountQuality(text) is quality
