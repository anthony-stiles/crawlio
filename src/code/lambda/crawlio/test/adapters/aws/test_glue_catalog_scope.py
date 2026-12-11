import pytest
from crawlio.adapters.aws.glue_catalog_scope import CatalogScope, catalog_scope


class TestCatalogScope:
    def test_default_catalog_adds_nothing_to_a_request(self) -> None:
        assert catalog_scope(None) == {}

    @pytest.mark.parametrize("catalog_id", ["123456789012", "210987654321"])
    def test_explicit_catalog_is_sent_as_the_catalog_id(self, catalog_id: str) -> None:
        expected: CatalogScope = {"CatalogId": catalog_id}

        assert catalog_scope(catalog_id) == expected

    def test_every_call_returns_its_own_mapping(self) -> None:
        tampered = catalog_scope(None)
        tampered["CatalogId"] = "999999999999"

        assert catalog_scope(None) == {}
