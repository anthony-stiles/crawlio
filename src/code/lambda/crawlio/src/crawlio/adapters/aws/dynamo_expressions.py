from collections.abc import Mapping
from typing import TYPE_CHECKING

from boto3.dynamodb.conditions import ConditionBase, ConditionExpressionBuilder

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef


class RequestExpressions:
    def __init__(
        self,
        names: Mapping[str, str] | None = None,
        values: Mapping[str, TableAttributeValueTypeDef] | None = None,
    ) -> None:
        self._builder = ConditionExpressionBuilder()
        self.names: dict[str, str] = dict(names or {})
        self.values: dict[str, TableAttributeValueTypeDef] = dict(values or {})

    def condition(self, condition: ConditionBase) -> str:
        return self._expression_of(condition, is_key_condition=False)

    def key_condition(self, condition: ConditionBase) -> str:
        return self._expression_of(condition, is_key_condition=True)

    def _expression_of(self, condition: ConditionBase, is_key_condition: bool) -> str:
        built = self._builder.build_expression(condition, is_key_condition)
        _require_unclaimed(self.names, built.attribute_name_placeholders)
        _require_unclaimed(self.values, built.attribute_value_placeholders)
        self.names.update(built.attribute_name_placeholders)
        self.values.update(built.attribute_value_placeholders)

        return built.condition_expression


def _require_unclaimed(
    declared: Mapping[str, object], built: Mapping[str, object]
) -> None:
    colliding = sorted(declared.keys() & built.keys())
    if colliding:
        raise ValueError(
            f"expression placeholder already declared: {', '.join(colliding)}"
        )
