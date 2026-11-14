from decimal import Decimal, ROUND_HALF_UP


MONEY_QUANTUM = Decimal("0.0001")


def money(value):
    """Return an ads amount quantized to four decimal places."""
    if value is None:
        value = 0
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
