"""Wire capacities only; domain and extraction values remain independently defined."""

from pydantic import BeforeValidator


def wire_money(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("Expected a bounded decimal string")
    return value


def wire_name(value):
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError("Expected a bounded resource name")
    return value


def bounded_items(limit):
    def validate(value):
        if not isinstance(value, (list, tuple)) or len(value) > limit:
            raise ValueError("Command array exceeds its technical capacity")
        return value

    return BeforeValidator(validate)
