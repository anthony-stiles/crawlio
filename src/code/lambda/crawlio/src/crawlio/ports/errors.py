class TransientError(Exception):
    def __init__(self, operation: str, error_code: str) -> None:
        super().__init__(f"{operation} failed transiently: {error_code}")
        self.operation = operation
        self.error_code = error_code


class OperatorActionRequired(Exception):
    def __init__(self, operation: str, error_code: str) -> None:
        super().__init__(f"{operation} needs operator action: {error_code}")
        self.operation = operation
        self.error_code = error_code
