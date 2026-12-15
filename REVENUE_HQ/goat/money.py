"""Exact money arithmetic: integer minor units + ISO currency. Floats are rejected."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

EXPONENT = {"USD": 2, "EUR": 2, "GBP": 2, "CAD": 2, "AUD": 2, "BRL": 2, "MXN": 2, "CNY": 2, "JPY": 0}
SYMBOL = {"USD": "$", "EUR": "EUR ", "GBP": "GBP ", "BRL": "R$", "JPY": "JPY "}


class MoneyError(ValueError):
    pass


def _exp(currency: str) -> int:
    cur = (currency or "USD").upper()
    if cur not in EXPONENT:
        raise MoneyError(f"unsupported currency {currency!r}")
    return EXPONENT[cur]


def to_minor(value, currency: str = "USD") -> int | None:
    """Parse a decimal string/Decimal/int (major units) into integer minor units.

    None/'' -> None (unknown). Floats raise. Excess precision raises (no silent rounding).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise MoneyError("boolean is not money")
    if isinstance(value, float):
        raise MoneyError("floats are not accepted for money; pass a decimal string")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    else:
        s = str(value).strip().replace(",", "").replace("$", "").replace("USD", "").strip()
        if s == "":
            return None
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise MoneyError(f"not a decimal amount: {value!r}") from e
    if not d.is_finite():
        raise MoneyError(f"not a finite amount: {value!r}")
    scaled = d.scaleb(_exp(currency))
    if scaled != scaled.to_integral_value():
        raise MoneyError(f"{value!r} has more precision than {currency} allows")
    return int(scaled)


def fmt(minor, currency: str = "USD", unknown: str = "UNVERIFIED") -> str:
    if minor is None:
        return unknown
    exp = _exp(currency)
    d = Decimal(int(minor)).scaleb(-exp)
    sign = "-" if d < 0 else ""
    d = abs(d)
    q = f"{d:,.{exp}f}"
    return f"{sign}{SYMBOL.get(currency.upper(), currency.upper() + ' ')}{q}"


def to_decimal_str(minor, currency: str = "USD") -> str | None:
    if minor is None:
        return None
    return str(Decimal(int(minor)).scaleb(-_exp(currency)).quantize(Decimal(1).scaleb(-_exp(currency))))
