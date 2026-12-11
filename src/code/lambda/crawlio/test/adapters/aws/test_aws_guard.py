import boto3
import pytest
from botocore.stub import Stubber
from moto import mock_aws

from .conftest import FAKE_CREDENTIAL_VALUE, REGION, RealAwsCallBlocked

BUCKET = "example-lake"


class TestRealAwsGuard:
    def test_blocks_a_call_that_would_reach_the_network(self) -> None:
        client = boto3.client("s3", region_name=REGION)

        with pytest.raises(RealAwsCallBlocked, match="GET https://s3"):
            client.list_buckets()

    def test_allows_the_same_call_inside_moto(self) -> None:
        with mock_aws():
            client = boto3.client("s3", region_name=REGION)

            response = client.list_buckets()

        assert response["Buckets"] == []

    def test_allows_a_stubbed_call(self) -> None:
        client = boto3.client("s3", region_name=REGION)
        stubber = Stubber(client)
        stubber.add_response("list_buckets", {"Buckets": []})

        with stubber:
            response = client.list_buckets()

        assert response["Buckets"] == []
        stubber.assert_no_pending_responses()

    def test_resolves_only_the_fake_credentials(self) -> None:
        credentials = boto3.Session().get_credentials()

        assert credentials is not None
        assert credentials.access_key == FAKE_CREDENTIAL_VALUE
        assert credentials.secret_key == FAKE_CREDENTIAL_VALUE
        assert credentials.token == FAKE_CREDENTIAL_VALUE

    def test_resolves_the_fake_region(self) -> None:
        assert boto3.Session().region_name == REGION


class TestSharedAwsSession:
    def test_clients_use_the_fake_region(self, aws_session: boto3.Session) -> None:
        client = aws_session.client("s3")

        assert client.meta.region_name == REGION

    def test_resolves_the_fake_credentials(self, aws_session: boto3.Session) -> None:
        credentials = aws_session.get_credentials()

        assert credentials is not None
        assert credentials.access_key == FAKE_CREDENTIAL_VALUE
        assert credentials.secret_key == FAKE_CREDENTIAL_VALUE

    def test_blocks_a_call_outside_moto(self, aws_session: boto3.Session) -> None:
        client = aws_session.client("s3")

        with pytest.raises(RealAwsCallBlocked):
            client.list_buckets()

    def test_isolates_state_between_moto_scopes(
        self, aws_session: boto3.Session
    ) -> None:
        with mock_aws():
            aws_session.client("s3").create_bucket(Bucket=BUCKET)

        with mock_aws():
            response = aws_session.client("s3").list_buckets()

        assert response["Buckets"] == []
