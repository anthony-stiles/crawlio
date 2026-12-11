import math
import random
from datetime import timedelta
from typing import Protocol

FIRST_RETRY_CAP = timedelta(seconds=60)
LONGEST_RETRY_CAP = timedelta(hours=1)
_FIRST_CAPS_IN_LONGEST_CAP = LONGEST_RETRY_CAP // FIRST_RETRY_CAP
_DOUBLINGS_TO_REACH_LONGEST_CAP = (_FIRST_CAPS_IN_LONGEST_CAP - 1).bit_length()


class RetryBackoffError(ValueError):
    pass


class UniformSource(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


class RetryBackoff:
    def __init__(self, randomness: UniformSource | None = None) -> None:
        self._randomness = (
            randomness if randomness is not None else random.SystemRandom()
        )

    def cap_for(self, receive_count: int) -> timedelta:
        self._require_positive_integer(receive_count)
        doublings = receive_count - 1
        if doublings >= _DOUBLINGS_TO_REACH_LONGEST_CAP:
            return LONGEST_RETRY_CAP

        growth_factor = 1 << doublings

        return min(FIRST_RETRY_CAP * growth_factor, LONGEST_RETRY_CAP)

    def delay_for(self, receive_count: int) -> timedelta:
        cap = self.cap_for(receive_count)
        random_share = self._draw_share_within(cap / 2)

        return cap / 2 + timedelta(seconds=random_share)

    def _draw_share_within(self, upper_half: timedelta) -> float:
        longest_share = upper_half.total_seconds()
        drawn_share = self._randomness.uniform(0.0, longest_share)
        share = self._no_share_when_not_a_number(drawn_share)

        return min(max(share, 0.0), longest_share)

    def _no_share_when_not_a_number(self, drawn_share: float) -> float:
        is_not_a_number = isinstance(drawn_share, float) and math.isnan(drawn_share)

        return 0.0 if is_not_a_number else drawn_share

    def _require_positive_integer(self, receive_count: int) -> None:
        is_integer = isinstance(receive_count, int) and not isinstance(
            receive_count, bool
        )
        if not is_integer or receive_count < 1:
            raise RetryBackoffError(
                f"receive count must be a positive integer, got {receive_count!r}"
            )
