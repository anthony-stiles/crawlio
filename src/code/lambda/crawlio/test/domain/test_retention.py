from datetime import timedelta

from crawlio.domain.retention import MAXIMUM_RECONCILE_LOOKBACK, RECEIPT_TTL


class TestReconcileLookbackLimit:
    def test_leaves_one_day_of_margin_before_receipts_expire(self) -> None:
        margin = RECEIPT_TTL - MAXIMUM_RECONCILE_LOOKBACK

        assert margin == timedelta(days=1)

    def test_is_shorter_than_the_receipt_ttl(self) -> None:
        assert timedelta(0) < MAXIMUM_RECONCILE_LOOKBACK < RECEIPT_TTL
