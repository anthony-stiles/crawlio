from collections.abc import Collection
from enum import StrEnum

import pytest

from .e2e_orders_arrivals import Order
from .e2e_orders_flavours import REPEATABLE_FLAVOURS, Flavour
from .e2e_orders_rewrites import Change, Rewrite
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY

type Case = tuple[Flavour, Order]

FLAVOUR_IDS = [str(flavour) for flavour in REPEATABLE_FLAVOURS]


def every_flavour_and(
    argument: str,
    variants: type[StrEnum],
    awaiting_f2b: Collection[tuple[Flavour, StrEnum]] = frozenset(),
) -> pytest.MarkDecorator:
    cases = [
        pytest.param(
            flavour,
            variant,
            id=f"{flavour}-{variant}",
            marks=AWAITING_F2B_RECONCILE_REPLAY
            if (flavour, variant) in awaiting_f2b
            else (),
        )
        for flavour in REPEATABLE_FLAVOURS
        for variant in variants
    ]

    return pytest.mark.parametrize(f"flavour, {argument}", cases)


def every_flavour_and_change(
    awaiting_f2b: Collection[tuple[Flavour, Change]] = frozenset(),
) -> pytest.MarkDecorator:
    return every_flavour_and("change", Change, awaiting_f2b)


def every_flavour_and_rewrite(
    awaiting_f2b: Collection[tuple[Flavour, Rewrite]] = frozenset(),
) -> pytest.MarkDecorator:
    return every_flavour_and("rewrite", Rewrite, awaiting_f2b)


def every_flavour_and_order(
    awaiting_f2b: Collection[Case] = frozenset(),
) -> pytest.MarkDecorator:
    return every_flavour_and("order", Order, awaiting_f2b)


def every_flavour() -> pytest.MarkDecorator:
    return pytest.mark.parametrize("flavour", REPEATABLE_FLAVOURS, ids=FLAVOUR_IDS)


def cases_of(*orders: Order) -> frozenset[Case]:
    return frozenset(
        (flavour, order) for flavour in REPEATABLE_FLAVOURS for order in orders
    )
