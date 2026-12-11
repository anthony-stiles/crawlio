from dataclasses import dataclass

__all__ = ["CUT_MARKER", "MAXIMUM_MESSAGE_LENGTH", "BoundedMessageError", "BoundedText"]

MAXIMUM_MESSAGE_LENGTH = 1_000
CUT_MARKER = "... [truncated]"


@dataclass(frozen=True, slots=True)
class BoundedText:
    text: str

    @property
    def shortened(self) -> str:
        return self.shortened_to(MAXIMUM_MESSAGE_LENGTH)

    def shortened_to(self, maximum_length: int) -> str:
        if len(self.text) <= maximum_length:
            return self.text
        kept_length = max(maximum_length - len(CUT_MARKER), 0)

        return self.text[:kept_length] + CUT_MARKER


class BoundedMessageError(ValueError):
    def __init__(self, message: str) -> None:
        super().__init__(BoundedText(message).shortened)
