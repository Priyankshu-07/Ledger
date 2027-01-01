from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

NumericInput = Decimal | int | str

# Minor-unit decimal places per ISO-4217 currency.
CURRENCY_DECIMALS: dict[str, int] = {
    "AED": 2,
    "AUD": 2,
    "BHD": 3,
    "CAD": 2,
    "EUR": 2,
    "GBP": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "OMR": 3,
    "SGD": 2,
    "USD": 2,
}
DEFAULT_CURRENCY_DECIMALS = 2
STORAGE_QUANTIZER = Decimal("0.0001")
_HUNDRED = Decimal("100")


@dataclass(frozen=True, slots=True)
class LineAmounts:
    line_subtotal: Decimal
    tax_amount: Decimal
    line_total: Decimal


@dataclass(frozen=True, slots=True)
class DocumentAmounts:
    subtotal: Decimal
    tax_amount: Decimal
    total_amount: Decimal


def normalize_currency_code(currency: str) -> str:
    if not isinstance(currency, str):
        raise TypeError("currency must be a 3-letter ISO string")
    code = currency.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError(f"Invalid ISO currency code: {currency!r}")
    return code


def get_currency_decimals(currency: str) -> int:
    code = normalize_currency_code(currency)
    return CURRENCY_DECIMALS.get(code, DEFAULT_CURRENCY_DECIMALS)


def to_decimal(value: NumericInput, *, field_name: str = "value") -> Decimal:
    """Convert int/str/Decimal into a finite Decimal; reject floats explicitly."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} cannot be a bool")
    if isinstance(value, float):
        raise TypeError(
            f"{field_name} cannot be a float; pass Decimal, int, or str to avoid binary rounding drift"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{field_name} cannot be blank")
        try:
            result = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal value for {field_name}: {value!r}") from exc
    else:
        raise TypeError(f"Unsupported type for {field_name}: {type(value).__name__}")

    if not result.is_finite():
        raise ValueError(f"{field_name} must be a finite number")
    return result


def round_currency(
    amount: NumericInput,
    currency: str = "INR",
    rounding: str = ROUND_HALF_UP,
) -> Decimal:
    decimals = get_currency_decimals(currency)
    quantizer = Decimal("1") if decimals == 0 else Decimal(10) ** -decimals
    return to_decimal(amount, field_name="amount").quantize(quantizer, rounding=rounding)


def round_storage(amount: NumericInput, rounding: str = ROUND_HALF_UP) -> Decimal:
    """Round to NUMERIC(18, 4) database storage precision."""
    return to_decimal(amount, field_name="amount").quantize(STORAGE_QUANTIZER, rounding=rounding)


def calculate_line_subtotal(
    quantity: NumericInput,
    unit_price: NumericInput,
    *,
    currency: str = "INR",
    allow_zero_qty: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    qty = to_decimal(quantity, field_name="quantity")
    price = to_decimal(unit_price, field_name="unit_price")

    if not allow_negative:
        if qty < 0 or (not allow_zero_qty and qty == 0):
            raise ValueError("quantity must be positive" if not allow_zero_qty else "quantity cannot be negative")
        if price < 0:
            raise ValueError("unit_price cannot be negative")

    return round_currency(qty * price, currency=currency)


def calculate_tax(
    subtotal: NumericInput,
    tax_rate_percent: NumericInput,
    *,
    currency: str = "INR",
    allow_negative: bool = False,
) -> Decimal:
    sub = to_decimal(subtotal, field_name="subtotal")
    rate = to_decimal(tax_rate_percent, field_name="tax_rate_percent")

    if not allow_negative and sub < 0:
        raise ValueError("subtotal cannot be negative")
    if rate < 0 or rate > _HUNDRED:
        raise ValueError("tax_rate_percent must be between 0 and 100")

    return round_currency((sub * rate) / _HUNDRED, currency=currency)


def calculate_line_amounts(
    quantity: NumericInput,
    unit_price: NumericInput,
    tax_rate_percent: NumericInput = Decimal("0"),
    *,
    currency: str = "INR",
    allow_zero_qty: bool = False,
    allow_negative: bool = False,
) -> LineAmounts:
    subtotal = calculate_line_subtotal(
        quantity,
        unit_price,
        currency=currency,
        allow_zero_qty=allow_zero_qty,
        allow_negative=allow_negative,
    )
    tax = calculate_tax(
        subtotal,
        tax_rate_percent,
        currency=currency,
        allow_negative=allow_negative,
    )
    total = round_currency(subtotal + tax, currency=currency)
    return LineAmounts(line_subtotal=subtotal, tax_amount=tax, line_total=total)


def calculate_document_totals(
    lines: Sequence[LineAmounts],
    *,
    currency: str = "INR",
) -> DocumentAmounts:
    subtotal = Decimal("0")
    tax_total = Decimal("0")
    grand_total = Decimal("0")

    for line in lines:
        subtotal += line.line_subtotal
        tax_total += line.tax_amount
        grand_total += line.line_total

    return DocumentAmounts(
        subtotal=round_currency(subtotal, currency=currency),
        tax_amount=round_currency(tax_total, currency=currency),
        total_amount=round_currency(grand_total, currency=currency),
    )


def convert_currency(
    amount: NumericInput,
    fx_rate: NumericInput,
    *,
    target_currency: str = "INR",
) -> Decimal:
    amt = to_decimal(amount, field_name="amount")
    rate = to_decimal(fx_rate, field_name="fx_rate")
    if rate <= 0:
        raise ValueError("fx_rate must be greater than zero")
    return round_currency(amt * rate, currency=target_currency)
