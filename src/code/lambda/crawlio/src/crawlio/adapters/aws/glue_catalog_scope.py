from typing import TypedDict


class CatalogScope(TypedDict, total=False):
    CatalogId: str


def catalog_scope(catalog_id: str | None) -> CatalogScope:
    if catalog_id is None:
        return {}

    return {"CatalogId": catalog_id}
