import pytest
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved

KEY = "lake/orders/part-0.parquet"
GENERATIONS = [
    pytest.param("v:3", id="version-id-generation"),
    pytest.param("e:abc", id="etag-generation"),
]


def caught_as_generation_change(error: Exception) -> bool:
    try:
        raise error
    except ObjectGenerationChanged:
        return True

    return False


def caught_as_removal(error: Exception) -> bool:
    try:
        raise error
    except ObjectRemoved:
        return True

    return False


def caught_as_ordinary_exception(error: Exception) -> bool:
    try:
        raise error
    except Exception:
        return True

    return False


class TestObjectRemoved:
    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_exposes_the_key_and_the_expected_generation(self, generation: str) -> None:
        removal = ObjectRemoved(KEY, generation)

        assert removal.key == KEY
        assert removal.expected_generation == generation

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_message_names_the_key_and_the_removed_generation(
        self, generation: str
    ) -> None:
        removal = ObjectRemoved(KEY, generation)

        assert str(removal) == f"object {KEY} generation {generation} was removed"

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_carries_its_fields_when_raised_and_caught(self, generation: str) -> None:
        with pytest.raises(ObjectRemoved) as raised:
            raise ObjectRemoved(KEY, generation)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == generation


class TestRemovalAndGenerationChangeAreDistinctOutcomes:
    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_removal_handler_catches_a_removal(self, generation: str) -> None:
        removal = ObjectRemoved(KEY, generation)

        assert caught_as_removal(removal)

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_generation_change_handler_catches_a_generation_change(
        self, generation: str
    ) -> None:
        generation_change = ObjectGenerationChanged(KEY, generation)

        assert caught_as_generation_change(generation_change)

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_generation_change_handler_does_not_catch_a_removal(
        self, generation: str
    ) -> None:
        removal = ObjectRemoved(KEY, generation)

        with pytest.raises(ObjectRemoved) as raised:
            caught_as_generation_change(removal)

        assert raised.value is removal

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_removal_handler_does_not_catch_a_generation_change(
        self, generation: str
    ) -> None:
        generation_change = ObjectGenerationChanged(KEY, generation)

        with pytest.raises(ObjectGenerationChanged) as raised:
            caught_as_removal(generation_change)

        assert raised.value is generation_change


class TestOrdinaryExceptions:
    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_removal_is_caught_by_an_exception_handler(self, generation: str) -> None:
        removal = ObjectRemoved(KEY, generation)

        assert caught_as_ordinary_exception(removal)

    @pytest.mark.parametrize("generation", GENERATIONS)
    def test_a_generation_change_is_caught_by_an_exception_handler(
        self, generation: str
    ) -> None:
        generation_change = ObjectGenerationChanged(KEY, generation)

        assert caught_as_ordinary_exception(generation_change)
