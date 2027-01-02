from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

NumericInput = Decimal | int | str

# Explicit ISO-4217 minor-unit policy. Unknown currencies are rejected unless a
# caller opts into an explicit fallback_decimals override.
CURRENCY_DECIMALS: dict[str, int] = {
    # 0-decimal currencies
    "CLP": 0,
    "ISK": 0,
    "JPY": 0,
    "KRW": 0,
    "PYG": 0,
    "UGX": 0,
    "VND": 0,
    # 2-decimal currencies
    "AED": 2,
    "AUD": 2,
    "BRL": 2,
    "CAD": 2,
    "CHF": 2,
    "CNY": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "IDR": 2,
    "INR": 2,
    "MXN": 2,
    "MYR": 2,
    "NZD": 2,
    "PHP": 2,
    "SAR": 2,
    "SGD": 2,
    "THB": 2,
    "USD": 2,
    "ZAR": 2,
    # 3-decimal currencies
    "BHD": 3,
    "IQD": 3,
    "JOD": 3,
    "KWD": 3,
    "LYD": 3,
    "OMR": 3,
    "TND": 3,
}

STORAGE_QUANTIZER = Decimal("0.0001")
_HUNDRED = Decimal("100")


class UnsupportedCurrencyError(ValueError):
    """Raised when a currency code is not in the configured ISO precision table."""


@dataclass(frozen=True, slots=True)
class LineAmounts:
    line_subtotal: Decimal
    tax_amount: Decimal
    line_total: Decimal

    def __post_init__(self) -> None:
        sub = to_decimal(self.line_subtotal, field_name="line_subtotal")
        tax = to_decimal(self.tax_amount, field_name="tax_amount")
        total = to_decimal(self.line_total, field_name="line_total")
        if sub + tax != total:
            raise ValueError(
                f"Inconsistent LineAmounts: line_subtotal ({sub}) + tax_amount ({tax}) != line_total ({total})"
            )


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


def get_currency_decimals(
    currency: str,
    *,
    fallback_decimals: int | None = None,
) -> int:
    code = normalize_currency_code(currency)
    if code in CURRENCY_DECIMALS:
        return CURRENCY_DECIMALS[code]
    if fallback_decimals is not None:
        if isinstance(fallback_decimals, bool) or not isinstance(fallback_decimals, int) or fallback_decimals < 0 or fallback_decimals > 4:
            raise ValueError("fallback_decimals must be an integer between 0 and 4")
        return fallback_decimals
    raise UnsupportedCurrencyError(
        f"Unsupported currency {code!r}; register its precision in CURRENCY_DECIMALS or pass fallback_decimals explicitly"
    )


def to_decimal(value: NumericInput, *, field_name: str = "value") -> Decimal:
    """Convert int/str/Decimal into a finite Decimal; reject floats and bools."""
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
    *,
    fallback_decimals: int | None = None,
) -> Decimal:
    """Round an amount to the currency's minor-unit precision at settlement."""
    decimals = get_currency_decimals(currency, fallback_decimals=fallback_decimals)
    quantizer = Decimal("1") if decimals == 0 else Decimal(10) ** -decimals
    return to_decimal(amount, field_name="amount").quantize(quantizer, rounding=rounding)


def round_storage(amount: NumericInput, rounding: str = ROUND_HALF_UP) -> Decimal:
    """Round to NUMERIC(18, 4) PostgreSQL storage precision."""
    return to_decimal(amount, field_name="amount").quantize(STORAGE_QUANTIZER, rounding=rounding)


def calculate_raw_line_subtotal(
    quantity: NumericInput,
    unit_price: NumericInput,
    *,
    allow_zero_qty: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    """Exact unrounded qty * unit_price for intermediate calculations."""
    qty = to_decimal(quantity, field_name="quantity")
    price = to_decimal(unit_price, field_name="unit_price")

    if not allow_negative:
        if qty < 0 or (not allow_zero_qty and qty == 0):
            raise ValueError(
                "quantity must be positive" if not allow_zero_qty else "quantity cannot be negative"
            )
        if price < 0:
            raise ValueError("unit_price cannot be negative")

    return qty * price


def calculate_line_subtotal(
    quantity: NumericInput,
    unit_price: NumericInput,
    *,
    currency: str = "INR",
    allow_zero_qty: bool = False,
    allow_negative: bool = False,
    fallback_decimals: int | None = None,
) -> Decimal:
    raw = calculate_raw_line_subtotal(
        quantity,
        unit_price,
        allow_zero_qty=allow_zero_qty,
        allow_negative=allow_negative,
    )
    return round_currency(raw, currency=currency, fallback_decimals=fallback_decimals)


def calculate_raw_tax(
    subtotal: NumericInput,
    tax_rate_percent: NumericInput,
    *,
    allow_negative: bool = False,
) -> Decimal:
    """Exact unrounded tax amount from subtotal and percentage rate."""
    sub = to_decimal(subtotal, field_name="subtotal")
    rate = to_decimal(tax_rate_percent, field_name="tax_rate_percent")

    if not allow_negative and sub < 0:
        raise ValueError("subtotal cannot be negative")
    if rate < 0 or rate > _HUNDRED:
        raise ValueError("tax_rate_percent must be between 0 and 100")

    return (sub * rate) / _HUNDRED


def calculate_tax(
    subtotal: NumericInput,
    tax_rate_percent: NumericInput,
    *,
    currency: str = "INR",
    allow_negative: bool = False,
    fallback_decimals: int | None = None,
) -> Decimal:
    raw = calculate_raw_tax(subtotal, tax_rate_percent, allow_negative=allow_negative)
    return round_currency(raw, currency=currency, fallback_decimals=fallback_decimals)


def calculate_line_amounts(
    quantity: NumericInput,
    unit_price: NumericInput,
    tax_rate_percent: NumericInput = Decimal("0"),
    *,
    currency: str = "INR",
    allow_zero_qty: bool = False,
    allow_negative: bool = False,
    fallback_decimals: int | None = None,
) -> LineAmounts:
    """Compute line subtotal, tax, and total, retaining full precision before settlement.

    Tax is calculated from the unrounded subtotal so intermediate truncation cannot
    compound across fractional quantities or sub-cent unit prices. Rounding is then
    applied at the line settlement boundary, and line_total is derived from the
    settled subtotal + settled tax so line_subtotal + tax_amount == line_total holds.
    """
    raw_subtotal = calculate_raw_line_subtotal(
        quantity,
        unit_price,
        allow_zero_qty=allow_zero_qty,
        allow_negative=allow_negative,
    )
    raw_tax = calculate_raw_tax(
        raw_subtotal,
        tax_rate_percent,
        allow_negative=allow_negative,
    )

    subtotal = round_currency(raw_subtotal, currency=currency, fallback_decimals=fallback_decimals)
    tax = round_currency(raw_tax, currency=currency, fallback_decimals=fallback_decimals)
    total = round_currency(subtotal + tax, currency=currency, fallback_decimals=fallback_decimals)
    return LineAmounts(line_subtotal=subtotal, tax_amount=tax, line_total=total)


def calculate_document_totals(
    lines: Sequence[LineAmounts],
    *,
    currency: str = "INR",
    fallback_decimals: int | None = None,
) -> DocumentAmounts:
    subtotal = Decimal("0")
    tax_total = Decimal("0")
    grand_total = Decimal("0")

    for line in lines:
        if not isinstance(line, LineAmounts):
            raise TypeError("lines must contain LineAmounts instances")
        if line.line_subtotal + line.tax_amount != line.line_total:
            raise ValueError("LineAmounts invariant violated: line_subtotal + tax_amount != line_total")
        subtotal += line.line_subtotal
        tax_total += line.tax_amount
        grand_total += line.line_total

    settled_subtotal = round_currency(subtotal, currency=currency, fallback_decimals=fallback_decimals)
    settled_tax = round_currency(tax_total, currency=currency, fallback_decimals=fallback_decimals)
    settled_total = round_currency(grand_total, currency=currency, fallback_decimals=fallback_decimals)

    if settled_subtotal + settled_tax != settled_total:
        raise ValueError(
            "Aggregated document totals are inconsistent after rounding; settle line amounts in the document currency first"
        )

    return DocumentAmounts(
        subtotal=settled_subtotal,
        tax_amount=settled_tax,
        total_amount=settled_total,
    )


def convert_currency(
    amount: NumericInput,
    fx_rate: NumericInput,
    *,
    target_currency: str = "INR",
    allow_negative: bool = False,
    precision: Literal["currency", "storage"] = "currency",
    fallback_decimals: int | None = None,
) -> Decimal:
    """Convert an amount using a positive FX rate into target or NUMERIC(18, 4) precision."""
    amt = to_decimal(amount, field_name="amount")
    rate = to_decimal(fx_rate, field_name="fx_rate")
    if not allow_negative and amt < 0:
        raise ValueError("amount cannot be negative")
    if rate <= 0:
        raise ValueError("fx_rate must be greater than zero")

    # Validate target_currency even when storing at 4dp snapshot precision.
    get_currency_decimals(target_currency, fallback_decimals=fallback_decimals)
    converted = amt * rate
    if precision == "storage":
        return round_storage(converted)
    if precision == "currency":
        return round_currency(converted, currency=target_currency, fallback_decimals=fallback_decimals)
    raise ValueError(f"Unsupported precision mode: {precision!r}")
