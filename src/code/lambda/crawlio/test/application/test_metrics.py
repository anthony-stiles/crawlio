import operator
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from enum import StrEnum

import pytest
from crawlio.application.metrics import (
    METRIC_CATALOG,
    METRIC_NAMESPACE,
    MetricDimension,
    MetricName,
    MetricSpec,
    MetricUnit,
)

WIRE_CATALOG = {
    MetricName("OldestPublishingReceiptAgeSeconds"): MetricSpec(
        name=MetricName("OldestPublishingReceiptAgeSeconds"),
        unit=MetricUnit("Seconds"),
        dimensions=(MetricDimension("ObjectsTable"),),
        per_table=False,
    ),
    MetricName("StuckChanges"): MetricSpec(
        name=MetricName("StuckChanges"),
        unit=MetricUnit("Count"),
        dimensions=(),
        per_table=True,
    ),
}


WIRE_SPELLINGS = [
    (MetricName, {"OldestPublishingReceiptAgeSeconds", "StuckChanges"}),
    (MetricUnit, {"Seconds", "Count"}),
    (MetricDimension, {"ObjectsTable", "Table"}),
]
EVERY_ENUM_MEMBER: list[StrEnum] = [*MetricName, *MetricUnit, *MetricDimension]


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def assign_item(container: object, key: object, value: object) -> None:
    setter: Callable[..., None] = operator.setitem
    setter(container, key, value)


def delete_item(container: object, key: object) -> None:
    deleter: Callable[..., None] = operator.delitem
    deleter(container, key)


class TestMetricCatalog:
    def test_pins_the_wire_contract_shared_with_emitters_and_alarms(self) -> None:
        assert METRIC_CATALOG == WIRE_CATALOG

    def test_namespace_is_crawlio(self) -> None:
        assert METRIC_NAMESPACE == "Crawlio"

    def test_holds_exactly_one_spec_for_every_metric_name_keyed_by_itself(
        self,
    ) -> None:
        named_by_spec = {name: spec.name for name, spec in METRIC_CATALOG.items()}

        assert named_by_spec == {name: name for name in MetricName}

    def test_is_typed_with_enum_members_rather_than_plain_strings(self) -> None:
        specs = list(METRIC_CATALOG.values())

        assert all(type(name) is MetricName for name in METRIC_CATALOG)
        assert all(type(spec.name) is MetricName for spec in specs)
        assert all(type(spec.unit) is MetricUnit for spec in specs)
        assert all(
            type(dimension) is MetricDimension
            for spec in specs
            for dimension in spec.dimensions
        )

    def test_rejects_adding_or_replacing_a_spec(self) -> None:
        replacement = WIRE_CATALOG[MetricName.STUCK_CHANGES]

        with pytest.raises(TypeError):
            assign_item(METRIC_CATALOG, MetricName.STUCK_CHANGES, replacement)

    def test_rejects_removing_a_spec(self) -> None:
        with pytest.raises(TypeError):
            delete_item(METRIC_CATALOG, MetricName.STUCK_CHANGES)


class TestWireSpellings:
    @pytest.mark.parametrize(("enumeration", "wire_values"), WIRE_SPELLINGS)
    def test_each_enumeration_offers_exactly_its_wire_values(
        self, enumeration: type[StrEnum], wire_values: set[str]
    ) -> None:
        assert {member.value for member in enumeration} == wire_values

    @pytest.mark.parametrize("member", EVERY_ENUM_MEMBER)
    def test_members_render_as_their_wire_value_when_formatted(
        self, member: StrEnum
    ) -> None:
        assert str(member) == member.value
        assert f"{member}" == member.value


class TestMetricSpec:
    @pytest.mark.parametrize("field_name", ["name", "unit", "dimensions", "per_table"])
    def test_cannot_be_modified(self, field_name: str) -> None:
        spec = METRIC_CATALOG[MetricName.STUCK_CHANGES]

        with pytest.raises(FrozenInstanceError):
            assign(spec, field_name, None)
