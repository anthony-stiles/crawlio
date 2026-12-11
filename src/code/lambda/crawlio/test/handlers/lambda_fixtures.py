from dataclasses import dataclass

GENEROUS_REMAINING_MILLISECONDS = 900_000
REQUEST_ID = "request-1"


@dataclass(slots=True)
class FakeLambdaContext:
    remaining_milliseconds: int = GENEROUS_REMAINING_MILLISECONDS
    aws_request_id: str = REQUEST_ID

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_milliseconds


@dataclass(slots=True)
class CountingLambdaContext:
    remaining_milliseconds: int = GENEROUS_REMAINING_MILLISECONDS
    aws_request_id: str = REQUEST_ID
    consultations: int = 0

    def get_remaining_time_in_millis(self) -> int:
        self.consultations += 1

        return self.remaining_milliseconds
