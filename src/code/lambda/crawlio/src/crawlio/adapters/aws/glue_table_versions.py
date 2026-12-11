from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING

from crawlio.adapters.aws.glue_catalog_scope import catalog_scope
from crawlio.adapters.aws.glue_table_input import GlueTableSnapshot
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef

if TYPE_CHECKING:
    from mypy_boto3_glue import GlueClient
    from mypy_boto3_glue.type_defs import (
        GetTableVersionsResponseTypeDef,
        TableTypeDef,
        TableVersionErrorTypeDef,
        TableVersionTypeDef,
    )

VERSIONS_PER_DELETION = 100
NOT_FOUND_CODE = "EntityNotFoundException"


class GlueTableVersionsError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class VersionFailure:
    version_id: str
    code: str
    message: str

    @classmethod
    def of(cls, error: TableVersionErrorTypeDef) -> VersionFailure:
        detail = error.get("ErrorDetail", {})

        return cls(
            error.get("VersionId", ""),
            detail.get("ErrorCode", ""),
            detail.get("ErrorMessage", ""),
        )

    def __str__(self) -> str:
        return f"{self.version_id} {self.code}: {self.message}"


def updated_at_of(table: TableTypeDef) -> datetime:
    return table.get("UpdateTime") or table["CreateTime"]


def table_version_of(version: TableVersionTypeDef) -> TableVersion:
    table = version["Table"]

    return TableVersion(
        version["VersionId"],
        updated_at_of(table),
        GlueTableSnapshot.from_table(table).text,
    )


def failures_excluding(
    errors: Sequence[TableVersionErrorTypeDef], ignored_code: str
) -> list[VersionFailure]:
    failures = [VersionFailure.of(error) for error in errors]

    return [failure for failure in failures if failure.code != ignored_code]


def describe_failures(ref: TableRef, failures: Sequence[VersionFailure]) -> str:
    details = "; ".join(str(failure) for failure in failures)

    return f"could not delete versions of table {ref.qualified_name}: {details}"


class GlueTableVersions:
    def __init__(self, client: GlueClient, catalog_id: str | None = None) -> None:
        self._client = client
        self._exceptions = client.exceptions
        self._scope = catalog_scope(catalog_id)

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        for page in self._version_pages(ref):
            for version in page["TableVersions"]:
                yield table_version_of(version)

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        failures = self._deletion_failures(ref, version_ids)
        if failures:
            raise GlueTableVersionsError(describe_failures(ref, failures))

    def _version_pages(
        self, ref: TableRef
    ) -> Iterator[GetTableVersionsResponseTypeDef]:
        paginator = self._client.get_paginator("get_table_versions")
        try:
            yield from paginator.paginate(
                DatabaseName=ref.database, TableName=ref.name, **self._scope
            )
        except self._exceptions.EntityNotFoundException:
            return

    def _deletion_failures(
        self, ref: TableRef, version_ids: Sequence[str]
    ) -> list[VersionFailure]:
        failures: list[VersionFailure] = []
        for chunk in batched(
            dict.fromkeys(version_ids), VERSIONS_PER_DELETION, strict=False
        ):
            try:
                response = self._client.batch_delete_table_version(
                    DatabaseName=ref.database,
                    TableName=ref.name,
                    VersionIds=list(chunk),
                    **self._scope,
                )
            except self._exceptions.EntityNotFoundException:
                return []
            failures += failures_excluding(response.get("Errors", ()), NOT_FOUND_CODE)

        return failures
