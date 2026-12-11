import pytest
from crawlio.ports.errors import OperatorActionRequired, TransientError

OPERATION = "put_object"
ERROR_CODE = "SlowDown"
BLANK = ""


class TestTransientError:
    def test_is_named_exactly_as_step_functions_matches_it(self) -> None:
        assert TransientError.__name__ == "TransientError"

    def test_keeps_the_operation_and_error_code(self) -> None:
        error = TransientError(OPERATION, ERROR_CODE)

        assert error.operation == OPERATION
        assert error.error_code == ERROR_CODE

    def test_message_names_the_operation_and_error_code(self) -> None:
        error = TransientError(OPERATION, ERROR_CODE)

        assert str(error) == "put_object failed transiently: SlowDown"

    def test_builds_from_blank_values_without_raising(self) -> None:
        error = TransientError(BLANK, BLANK)

        assert str(error) == " failed transiently: "

    def test_can_be_raised_and_caught_by_its_own_type(self) -> None:
        with pytest.raises(TransientError) as caught:
            raise TransientError(OPERATION, ERROR_CODE)

        assert caught.value.operation == OPERATION
        assert caught.value.error_code == ERROR_CODE

    def test_is_not_caught_as_operator_action_required(self) -> None:
        with pytest.raises(TransientError), pytest.raises(OperatorActionRequired):
            raise TransientError(OPERATION, ERROR_CODE)

    def test_is_not_caught_as_a_value_error(self) -> None:
        with pytest.raises(TransientError), pytest.raises(ValueError):
            raise TransientError(OPERATION, ERROR_CODE)


class TestOperatorActionRequired:
    def test_keeps_the_operation_and_error_code(self) -> None:
        error = OperatorActionRequired(OPERATION, ERROR_CODE)

        assert error.operation == OPERATION
        assert error.error_code == ERROR_CODE

    def test_message_names_the_operation_and_error_code(self) -> None:
        error = OperatorActionRequired(OPERATION, ERROR_CODE)

        assert str(error) == "put_object needs operator action: SlowDown"

    def test_builds_from_blank_values_without_raising(self) -> None:
        error = OperatorActionRequired(BLANK, BLANK)

        assert str(error) == " needs operator action: "

    def test_can_be_raised_and_caught_by_its_own_type(self) -> None:
        with pytest.raises(OperatorActionRequired) as caught:
            raise OperatorActionRequired(OPERATION, ERROR_CODE)

        assert caught.value.operation == OPERATION
        assert caught.value.error_code == ERROR_CODE

    def test_is_not_caught_as_transient_error(self) -> None:
        with pytest.raises(OperatorActionRequired), pytest.raises(TransientError):
            raise OperatorActionRequired(OPERATION, ERROR_CODE)

    def test_is_not_caught_as_a_value_error(self) -> None:
        with pytest.raises(OperatorActionRequired), pytest.raises(ValueError):
            raise OperatorActionRequired(OPERATION, ERROR_CODE)
