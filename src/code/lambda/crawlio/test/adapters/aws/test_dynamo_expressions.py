from collections.abc import Iterator, Mapping

import boto3
import pytest
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError
from crawlio.adapters.aws.dynamo_expressions import RequestExpressions
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table

TABLE_NAME = "expressions"
ITEM_KEY = {"pk": "item"}
CONDITION_FAILED = "ConditionalCheckFailedException"
STORED_STATUS = "registered"
STORED_TOKEN = "first"
UPDATED_TOKEN = "second"


@pytest.fixture
def table(aws_session: boto3.Session) -> Iterator[Table]:
    with mock_aws():
        created = aws_session.resource("dynamodb").create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        created.put_item(
            Item={**ITEM_KEY, "status": STORED_STATUS, "token": STORED_TOKEN}
        )
        yield created


def stored_item(table: Table) -> Mapping[str, object]:
    return table.get_item(Key=ITEM_KEY, ConsistentRead=True)["Item"]


def update_token(table: Table, expressions: RequestExpressions, condition: str) -> None:
    table.update_item(
        Key=ITEM_KEY,
        UpdateExpression="SET #token = :token",
        ConditionExpression=condition,
        ExpressionAttributeNames=expressions.names,
        ExpressionAttributeValues=expressions.values,
    )


def refused_update(
    table: Table, expressions: RequestExpressions, condition: str
) -> str:
    with pytest.raises(ClientError) as raised:
        update_token(table, expressions, condition)

    return str(raised.value.response["Error"]["Code"])


def updating_the_token() -> RequestExpressions:
    return RequestExpressions({"#token": "token"}, {":token": UPDATED_TOKEN})


class TestRequestExpressions:
    def test_an_update_keeps_its_own_placeholders_beside_those_of_its_condition(
        self, table: Table
    ) -> None:
        expressions = updating_the_token()
        condition = expressions.condition(Attr("status").eq(STORED_STATUS))

        update_token(table, expressions, condition)

        assert stored_item(table) == {
            **ITEM_KEY,
            "status": STORED_STATUS,
            "token": UPDATED_TOKEN,
        }

    def test_a_failing_condition_leaves_the_item_untouched(self, table: Table) -> None:
        expressions = updating_the_token()
        condition = expressions.condition(Attr("status").eq("committed"))

        code = refused_update(table, expressions, condition)

        assert code == CONDITION_FAILED
        assert stored_item(table)["token"] == STORED_TOKEN

    @pytest.mark.parametrize(
        ("names", "values", "colliding"),
        [
            pytest.param({"#n0": "token"}, {}, "#n0", id="name-of-the-first-condition"),
            pytest.param({"#n1": "token"}, {}, "#n1", id="name-of-a-later-condition"),
            pytest.param(
                {}, {":v0": UPDATED_TOKEN}, ":v0", id="value-of-the-first-condition"
            ),
            pytest.param(
                {}, {":v1": UPDATED_TOKEN}, ":v1", id="value-of-a-later-condition"
            ),
        ],
    )
    def test_a_placeholder_supplied_up_front_that_a_condition_would_reuse_is_refused_by_name(
        self,
        names: Mapping[str, str],
        values: Mapping[str, str],
        colliding: str,
    ) -> None:
        supplied_names = dict(names)
        supplied_values = dict(values)
        expressions = RequestExpressions(names, values)

        with pytest.raises(ValueError) as raised:
            expressions.condition(Attr("status").eq(STORED_STATUS))
            expressions.condition(Attr("token").eq(STORED_TOKEN))

        assert colliding in str(raised.value)
        assert names == supplied_names
        assert values == supplied_values

    def test_placeholders_supplied_up_front_that_do_not_collide_are_merged_with_those_of_the_condition(
        self,
    ) -> None:
        expressions = updating_the_token()

        expressions.condition(Attr("status").eq(STORED_STATUS))

        assert expressions.names["#token"] == "token"
        assert expressions.values[":token"] == UPDATED_TOKEN
        assert len(expressions.names) == 2
        assert len(expressions.values) == 2

    @pytest.mark.parametrize(
        ("status", "token", "applies"),
        [
            pytest.param(STORED_STATUS, STORED_TOKEN, True, id="both-hold"),
            pytest.param("committed", STORED_TOKEN, False, id="only-the-second-holds"),
            pytest.param(STORED_STATUS, "other", False, id="only-the-first-holds"),
        ],
    )
    def test_two_conditions_built_by_one_instance_each_keep_their_own_operands(
        self, table: Table, status: str, token: str, applies: bool
    ) -> None:
        expressions = updating_the_token()
        on_status = expressions.condition(Attr("status").eq(status))
        on_token = expressions.condition(Attr("token").eq(token))
        condition = f"({on_status}) AND ({on_token})"

        if applies:
            update_token(table, expressions, condition)
        else:
            assert refused_update(table, expressions, condition) == CONDITION_FAILED

        assert stored_item(table)["token"] == (
            UPDATED_TOKEN if applies else STORED_TOKEN
        )

    @pytest.mark.parametrize(
        ("status", "expected_count"),
        [
            pytest.param(STORED_STATUS, 1, id="matching-filter"),
            pytest.param("committed", 0, id="filter-without-a-match"),
        ],
    )
    def test_a_key_condition_and_a_filter_of_one_instance_resolve_together(
        self, table: Table, status: str, expected_count: int
    ) -> None:
        expressions = RequestExpressions()
        key_condition = expressions.key_condition(Key("pk").eq(ITEM_KEY["pk"]))
        filter_condition = expressions.condition(Attr("status").eq(status))

        response = table.query(
            KeyConditionExpression=key_condition,
            FilterExpression=filter_condition,
            ExpressionAttributeNames=expressions.names,
            ExpressionAttributeValues=expressions.values,
        )

        assert response["Count"] == expected_count

    def test_the_placeholders_given_up_front_are_not_modified_by_building_a_condition(
        self,
    ) -> None:
        names = {"#token": "token"}
        values = {":token": UPDATED_TOKEN}
        expressions = RequestExpressions(names, values)

        expressions.condition(Attr("status").eq(STORED_STATUS))

        assert names == {"#token": "token"}
        assert values == {":token": UPDATED_TOKEN}

    def test_an_instance_registers_only_the_placeholders_of_its_own_conditions(
        self,
    ) -> None:
        RequestExpressions().condition(Attr("status").eq(STORED_STATUS))

        untouched = RequestExpressions()

        assert untouched.names == {}
        assert untouched.values == {}
