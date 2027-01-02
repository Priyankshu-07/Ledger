from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from app.ledger.money import (
    LineAmounts,
    UnsupportedCurrencyError,
    calculate_document_totals,
    calculate_line_amounts,
    get_currency_decimals,
    normalize_currency_code,
    round_currency,
    round_storage,
    to_decimal,
)
from app.models.enums import DocumentType
from app.schemas.extraction import (
    ExtractedDeliveryLine,
    ExtractedDeliveryReceipt,
    ExtractedDocument,
    ExtractedInvoice,
    ExtractedInvoiceLine,
    ExtractedPOLine,
    ExtractedPurchaseOrder,
    RowValidationError,
    compute_base_snapshots,
)

PO_REQUIRED_COLUMNS = frozenset({
    "po_number",
    "order_date",
    "line_number",
    "description",
    "ordered_quantity",
    "unit_price",
})

INVOICE_REQUIRED_COLUMNS = frozenset({
    "invoice_number",
    "invoice_date",
    "line_number",
    "description",
    "invoiced_quantity",
    "unit_price",
})

DELIVERY_REQUIRED_COLUMNS = frozenset({
    "delivery_number",
    "delivery_date",
    "line_number",
    "description",
    "received_quantity",
})


class CSVValidationError(ValueError):
    """Structured CSV parsing/validation failure carrying row-level errors."""

    def __init__(self, message: str, errors: list[RowValidationError]) -> None:
        self.message = message
        self.errors = errors
        super().__init__(message)


def _decode_csv_text(raw_bytes: bytes) -> str:
    if not raw_bytes:
        raise CSVValidationError(
            "CSV file is empty",
            [RowValidationError(message="Uploaded CSV file contains no bytes")],
        )
    if b"\x00" in raw_bytes:
        raise CSVValidationError(
            "File appears to be binary rather than valid CSV text",
            [RowValidationError(message="NUL bytes detected in uploaded CSV")],
        )
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CSVValidationError(
            "CSV file must be valid UTF-8 text",
            [RowValidationError(message="Invalid UTF-8 byte sequence")],
        ) from exc


def _read_rows(
    raw_bytes: bytes,
    required_columns: frozenset[str],
) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    text = _decode_csv_text(raw_bytes)
    stream = io.StringIO(text, newline="")

    try:
        reader = csv.DictReader(stream)
    except csv.Error as exc:
        raise CSVValidationError(
            "Malformed CSV content",
            [RowValidationError(message=f"CSV reader error: {exc}")],
        ) from exc

    if not reader.fieldnames:
        raise CSVValidationError(
            "CSV file is missing a header row",
            [RowValidationError(row_number=1, message="Missing CSV header row")],
        )

    normalized_headers = [h.strip().lower() for h in reader.fieldnames if h is not None]
    if len(normalized_headers) != len(set(normalized_headers)):
        raise CSVValidationError(
            "CSV header contains duplicate column names",
            [RowValidationError(row_number=1, message="Duplicate column names in header")],
        )

    missing = sorted(required_columns - set(normalized_headers))
    if missing:
        raise CSVValidationError(
            f"Missing required CSV columns: {', '.join(missing)}",
            [
                RowValidationError(row_number=1, field=col, message="Required column is missing")
                for col in missing
            ],
        )

    reader.fieldnames = normalized_headers
    rows: list[tuple[int, dict[str, str]]] = []
    errors: list[RowValidationError] = []

    try:
        for row_idx, raw_row in enumerate(reader, start=2):
            if None in raw_row:
                errors.append(
                    RowValidationError(
                        row_number=row_idx,
                        message="Row contains more columns than the CSV header",
                    )
                )
                continue
            if any(v is None for v in raw_row.values()):
                errors.append(
                    RowValidationError(
                        row_number=row_idx,
                        message="Row contains fewer columns than the CSV header",
                    )
                )
                continue
            cleaned = {k: v.strip() for k, v in raw_row.items()}
            if all(v == "" for v in cleaned.values()):
                continue
            rows.append((row_idx, cleaned))
    except csv.Error as exc:
        raise CSVValidationError(
            "Malformed CSV syntax",
            [RowValidationError(message=f"CSV parse error: {exc}")],
        ) from exc

    if errors:
        raise CSVValidationError("CSV contains malformed rows", errors)

    if not rows:
        raise CSVValidationError(
            "CSV contains no data rows",
            [RowValidationError(message="At least one data row is required")],
        )

    return normalized_headers, rows


def _parse_required_str(row: dict[str, str], field: str, row_num: int, errors: list[RowValidationError]) -> str:
    val = row.get(field, "").strip()
    if not val:
        errors.append(RowValidationError(row_number=row_num, field=field, message="Required value is blank"))
    return val


def _parse_optional_str(row: dict[str, str], field: str) -> str | None:
    val = row.get(field, "").strip()
    return val if val else None


def _parse_date(
    row: dict[str, str],
    field: str,
    row_num: int,
    errors: list[RowValidationError],
    *,
    required: bool = True,
) -> date | None:
    raw = row.get(field, "").strip()
    if not raw:
        if required:
            errors.append(RowValidationError(row_number=row_num, field=field, message="Required date is blank"))
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        errors.append(
            RowValidationError(
                row_number=row_num,
                field=field,
                message=f"Invalid ISO date {raw!r}; expected YYYY-MM-DD",
            )
        )
        return None


def _parse_int(
    row: dict[str, str],
    field: str,
    row_num: int,
    errors: list[RowValidationError],
    *,
    min_value: int = 1,
) -> int | None:
    raw = row.get(field, "").strip()
    if not raw:
        errors.append(RowValidationError(row_number=row_num, field=field, message="Required integer is blank"))
        return None
    try:
        val = int(raw)
    except ValueError:
        errors.append(RowValidationError(row_number=row_num, field=field, message=f"Invalid integer: {raw!r}"))
        return None
    if val < min_value:
        errors.append(
            RowValidationError(row_number=row_num, field=field, message=f"Value must be >= {min_value}")
        )
        return None
    return val


def _parse_decimal(
    row: dict[str, str],
    field: str,
    row_num: int,
    errors: list[RowValidationError],
    *,
    required: bool = True,
    default: Decimal | None = None,
) -> Decimal | None:
    raw = row.get(field, "").strip()
    if not raw:
        if required and default is None:
            errors.append(RowValidationError(row_number=row_num, field=field, message="Required number is blank"))
            return None
        return default
    try:
        return to_decimal(raw, field_name=field)
    except (TypeError, ValueError) as exc:
        errors.append(RowValidationError(row_number=row_num, field=field, message=str(exc)))
        return None


def _parse_bool(row: dict[str, str], field: str, row_num: int, errors: list[RowValidationError]) -> bool:
    raw = row.get(field, "").strip().lower()
    if not raw:
        return False
    if raw in {"true", "1", "yes"}:
        return True
    if raw in {"false", "0", "no"}:
        return False
    errors.append(
        RowValidationError(row_number=row_num, field=field, message=f"Invalid boolean value: {raw!r}")
    )
    return False


def _validate_currency(
    raw: str | None,
    field: str,
    row_num: int,
    errors: list[RowValidationError],
    *,
    default: str = "INR",
) -> str:
    candidate = raw if raw else default
    try:
        code = normalize_currency_code(candidate)
        get_currency_decimals(code)
        return code
    except (TypeError, ValueError, UnsupportedCurrencyError) as exc:
        errors.append(RowValidationError(row_number=row_num, field=field, message=str(exc)))
        return default


def _check_consistent_header(
    rows: list[tuple[int, dict[str, str]]],
    fields: Sequence[str],
    errors: list[RowValidationError],
) -> None:
    if len(rows) <= 1:
        return
    first_row = rows[0][1]
    for row_num, row in rows[1:]:
        for f in fields:
            v0 = first_row.get(f, "").strip()
            v1 = row.get(f, "").strip()
            if v1 and v0 and v1 != v0:
                errors.append(
                    RowValidationError(
                        row_number=row_num,
                        field=f,
                        message=f"Header field {f!r} ({v1!r}) does not match row 2 ({v0!r})",
                    )
                )


def _parse_po_csv(raw_bytes: bytes) -> ExtractedPurchaseOrder:
    _, rows = _read_rows(raw_bytes, PO_REQUIRED_COLUMNS)
    errors: list[RowValidationError] = []
    _check_consistent_header(
        rows,
        (
            "po_number",
            "order_date",
            "expected_delivery_date",
            "currency",
            "base_currency",
            "fx_rate",
            "subtotal",
            "header_tax_amount",
            "total_amount",
        ),
        errors,
    )

    first_row_num, first = rows[0]
    po_number = _parse_required_str(first, "po_number", first_row_num, errors)
    order_date = _parse_date(first, "order_date", first_row_num, errors, required=True)
    expected_delivery_date = _parse_date(first, "expected_delivery_date", first_row_num, errors, required=False)
    currency = _validate_currency(_parse_optional_str(first, "currency"), "currency", first_row_num, errors)
    base_currency = _validate_currency(
        _parse_optional_str(first, "base_currency"),
        "base_currency",
        first_row_num,
        errors,
        default=currency,
    )
    fx_rate = _parse_decimal(
        first, "fx_rate", first_row_num, errors, required=False, default=Decimal("1.00000000")
    )
    fx_rate_date = _parse_date(first, "fx_rate_date", first_row_num, errors, required=False)
    fx_rate_source = _parse_optional_str(first, "fx_rate_source")
    notes = _parse_optional_str(first, "notes")

    if fx_rate is not None:
        if fx_rate <= 0:
            errors.append(RowValidationError(row_number=first_row_num, field="fx_rate", message="fx_rate must be positive"))
        elif currency == base_currency and fx_rate != Decimal("1"):
            errors.append(
                RowValidationError(
                    row_number=first_row_num,
                    field="fx_rate",
                    message="fx_rate must equal 1 when currency matches base_currency",
                )
            )

    seen_lines: set[int] = set()
    items: list[ExtractedPOLine] = []
    line_amounts_list: list[LineAmounts] = []

    for row_num, row in rows:
        line_num = _parse_int(row, "line_number", row_num, errors, min_value=1)
        if line_num is not None:
            if line_num in seen_lines:
                errors.append(
                    RowValidationError(
                        row_number=row_num,
                        field="line_number",
                        message=f"Duplicate line_number {line_num} in purchase order CSV",
                    )
                )
            seen_lines.add(line_num)

        desc = _parse_required_str(row, "description", row_num, errors)
        sku = _parse_optional_str(row, "sku")
        unit = _parse_optional_str(row, "unit") or "UNIT"
        qty = _parse_decimal(row, "ordered_quantity", row_num, errors, required=True)
        unit_price = _parse_decimal(row, "unit_price", row_num, errors, required=True)
        tax_rate = _parse_decimal(row, "tax_rate", row_num, errors, required=False, default=Decimal("0"))

        opt_sub = _parse_decimal(row, "line_subtotal", row_num, errors, required=False)
        opt_tax = _parse_decimal(row, "tax_amount", row_num, errors, required=False)
        opt_total = _parse_decimal(row, "line_total", row_num, errors, required=False)
        po_line_num_raw = _parse_optional_str(row, "po_line_number")
        po_line_num = (
            _parse_int(row, "po_line_number", row_num, errors, min_value=1)
            if po_line_num_raw is not None
            else None
        )

        if line_num is None or qty is None or unit_price is None or tax_rate is None or not desc:
            continue

        try:
            computed = calculate_line_amounts(qty, unit_price, tax_rate, currency=currency)
        except (TypeError, ValueError) as exc:
            errors.append(RowValidationError(row_number=row_num, message=str(exc)))
            continue

        if opt_sub is not None and round_currency(opt_sub, currency=currency) != computed.line_subtotal:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="line_subtotal",
                    message=f"line_subtotal {opt_sub} does not match expected {computed.line_subtotal}",
                )
            )
        if opt_tax is not None and round_currency(opt_tax, currency=currency) != computed.tax_amount:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="tax_amount",
                    message=f"tax_amount {opt_tax} does not match expected {computed.tax_amount}",
                )
            )
        if opt_total is not None and round_currency(opt_total, currency=currency) != computed.line_total:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="line_total",
                    message=f"line_total {opt_total} does not match expected {computed.line_total}",
                )
            )

        line_amounts_list.append(computed)
        items.append(
            ExtractedPOLine(
                line_number=line_num,
                sku=sku,
                description=desc,
                unit=unit,
                ordered_quantity=round_storage(qty),
                unit_price=round_storage(unit_price),
                tax_rate=tax_rate,
                line_subtotal=computed.line_subtotal,
                tax_amount=computed.tax_amount,
                line_total=computed.line_total,
            )
        )

    if errors or order_date is None or fx_rate is None:
        raise CSVValidationError("Purchase order CSV validation failed", errors)

    doc_totals = calculate_document_totals(line_amounts_list, currency=currency)
    opt_h_sub = _parse_decimal(first, "subtotal", first_row_num, errors, required=False)
    opt_h_tax = _parse_decimal(first, "header_tax_amount", first_row_num, errors, required=False)
    opt_h_total = _parse_decimal(first, "total_amount", first_row_num, errors, required=False)

    if opt_h_sub is not None and round_currency(opt_h_sub, currency=currency) != doc_totals.subtotal:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="subtotal",
                message=f"Header subtotal {opt_h_sub} does not match sum of lines {doc_totals.subtotal}",
            )
        )
    if opt_h_tax is not None and round_currency(opt_h_tax, currency=currency) != doc_totals.tax_amount:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="header_tax_amount",
                message=f"Header tax {opt_h_tax} does not match sum of line taxes {doc_totals.tax_amount}",
            )
        )
    if opt_h_total is not None and round_currency(opt_h_total, currency=currency) != doc_totals.total_amount:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="total_amount",
                message=f"Header total {opt_h_total} does not match computed total {doc_totals.total_amount}",
            )
        )

    if errors:
        raise CSVValidationError("Purchase order CSV validation failed", errors)

    base_sub, base_tax, base_total = compute_base_snapshots(
        doc_totals.subtotal,
        doc_totals.tax_amount,
        doc_totals.total_amount,
        currency=currency,
        base_currency=base_currency,
        fx_rate=fx_rate,
    )

    return ExtractedPurchaseOrder(
        po_number=po_number,
        order_date=order_date,
        expected_delivery_date=expected_delivery_date,
        currency=currency,
        base_currency=base_currency,
        fx_rate=fx_rate,
        fx_rate_date=fx_rate_date,
        fx_rate_source=fx_rate_source,
        subtotal=doc_totals.subtotal,
        tax_amount=doc_totals.tax_amount,
        total_amount=doc_totals.total_amount,
        base_subtotal=base_sub,
        base_tax_amount=base_tax,
        base_total_amount=base_total,
        notes=notes,
        items=items,
    )


def _parse_invoice_csv(raw_bytes: bytes) -> ExtractedInvoice:
    _, rows = _read_rows(raw_bytes, INVOICE_REQUIRED_COLUMNS)
    errors: list[RowValidationError] = []
    _check_consistent_header(
        rows,
        (
            "invoice_number",
            "invoice_date",
            "due_date",
            "po_number_ref",
            "currency",
            "base_currency",
            "fx_rate",
            "subtotal",
            "header_tax_amount",
            "total_amount",
            "is_final_invoice",
        ),
        errors,
    )

    first_row_num, first = rows[0]
    invoice_number = _parse_required_str(first, "invoice_number", first_row_num, errors)
    po_number_ref = _parse_optional_str(first, "po_number_ref")
    invoice_date = _parse_date(first, "invoice_date", first_row_num, errors, required=True)
    due_date = _parse_date(first, "due_date", first_row_num, errors, required=False)
    currency = _validate_currency(_parse_optional_str(first, "currency"), "currency", first_row_num, errors)
    base_currency = _validate_currency(
        _parse_optional_str(first, "base_currency"),
        "base_currency",
        first_row_num,
        errors,
        default=currency,
    )
    fx_rate = _parse_decimal(
        first, "fx_rate", first_row_num, errors, required=False, default=Decimal("1.00000000")
    )
    fx_rate_date = _parse_date(first, "fx_rate_date", first_row_num, errors, required=False)
    fx_rate_source = _parse_optional_str(first, "fx_rate_source")
    is_final_invoice = _parse_bool(first, "is_final_invoice", first_row_num, errors)

    if fx_rate is not None:
        if fx_rate <= 0:
            errors.append(RowValidationError(row_number=first_row_num, field="fx_rate", message="fx_rate must be positive"))
        elif currency == base_currency and fx_rate != Decimal("1"):
            errors.append(
                RowValidationError(
                    row_number=first_row_num,
                    field="fx_rate",
                    message="fx_rate must equal 1 when currency matches base_currency",
                )
            )

    seen_lines: set[int] = set()
    items: list[ExtractedInvoiceLine] = []
    line_amounts_list: list[LineAmounts] = []

    for row_num, row in rows:
        line_num = _parse_int(row, "line_number", row_num, errors, min_value=1)
        if line_num is not None:
            if line_num in seen_lines:
                errors.append(
                    RowValidationError(
                        row_number=row_num,
                        field="line_number",
                        message=f"Duplicate line_number {line_num} in invoice CSV",
                    )
                )
            seen_lines.add(line_num)

        desc = _parse_required_str(row, "description", row_num, errors)
        sku = _parse_optional_str(row, "sku")
        unit = _parse_optional_str(row, "unit") or "UNIT"
        qty = _parse_decimal(row, "invoiced_quantity", row_num, errors, required=True)
        unit_price = _parse_decimal(row, "unit_price", row_num, errors, required=True)
        tax_rate = _parse_decimal(row, "tax_rate", row_num, errors, required=False, default=Decimal("0"))

        opt_sub = _parse_decimal(row, "line_subtotal", row_num, errors, required=False)
        opt_tax = _parse_decimal(row, "tax_amount", row_num, errors, required=False)
        opt_total = _parse_decimal(row, "line_total", row_num, errors, required=False)
        po_line_num_raw = _parse_optional_str(row, "po_line_number")
        po_line_num = (
            _parse_int(row, "po_line_number", row_num, errors, min_value=1)
            if po_line_num_raw is not None
            else None
        )

        if line_num is None or qty is None or unit_price is None or tax_rate is None or not desc:
            continue

        try:
            computed = calculate_line_amounts(qty, unit_price, tax_rate, currency=currency)
        except (TypeError, ValueError) as exc:
            errors.append(RowValidationError(row_number=row_num, message=str(exc)))
            continue

        if opt_sub is not None and round_currency(opt_sub, currency=currency) != computed.line_subtotal:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="line_subtotal",
                    message=f"line_subtotal {opt_sub} does not match expected {computed.line_subtotal}",
                )
            )
        if opt_tax is not None and round_currency(opt_tax, currency=currency) != computed.tax_amount:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="tax_amount",
                    message=f"tax_amount {opt_tax} does not match expected {computed.tax_amount}",
                )
            )
        if opt_total is not None and round_currency(opt_total, currency=currency) != computed.line_total:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="line_total",
                    message=f"line_total {opt_total} does not match expected {computed.line_total}",
                )
            )

        line_amounts_list.append(computed)
        items.append(
            ExtractedInvoiceLine(
                line_number=line_num,
                sku=sku,
                description=desc,
                unit=unit,
                invoiced_quantity=round_storage(qty),
                unit_price=round_storage(unit_price),
                tax_rate=tax_rate,
                line_subtotal=computed.line_subtotal,
                tax_amount=computed.tax_amount,
                line_total=computed.line_total,
                po_line_number=po_line_num,
            )
        )

    if errors or invoice_date is None or fx_rate is None:
        raise CSVValidationError("Invoice CSV validation failed", errors)

    doc_totals = calculate_document_totals(line_amounts_list, currency=currency)
    opt_h_sub = _parse_decimal(first, "subtotal", first_row_num, errors, required=False)
    opt_h_tax = _parse_decimal(first, "header_tax_amount", first_row_num, errors, required=False)
    opt_h_total = _parse_decimal(first, "total_amount", first_row_num, errors, required=False)

    if opt_h_sub is not None and round_currency(opt_h_sub, currency=currency) != doc_totals.subtotal:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="subtotal",
                message=f"Header subtotal {opt_h_sub} does not match sum of lines {doc_totals.subtotal}",
            )
        )
    if opt_h_tax is not None and round_currency(opt_h_tax, currency=currency) != doc_totals.tax_amount:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="header_tax_amount",
                message=f"Header tax {opt_h_tax} does not match sum of line taxes {doc_totals.tax_amount}",
            )
        )
    if opt_h_total is not None and round_currency(opt_h_total, currency=currency) != doc_totals.total_amount:
        errors.append(
            RowValidationError(
                row_number=first_row_num,
                field="total_amount",
                message=f"Header total {opt_h_total} does not match computed total {doc_totals.total_amount}",
            )
        )

    if errors:
        raise CSVValidationError("Invoice CSV validation failed", errors)

    base_sub, base_tax, base_total = compute_base_snapshots(
        doc_totals.subtotal,
        doc_totals.tax_amount,
        doc_totals.total_amount,
        currency=currency,
        base_currency=base_currency,
        fx_rate=fx_rate,
    )

    return ExtractedInvoice(
        invoice_number=invoice_number,
        po_number_ref=po_number_ref,
        invoice_date=invoice_date,
        due_date=due_date,
        currency=currency,
        base_currency=base_currency,
        fx_rate=fx_rate,
        fx_rate_date=fx_rate_date,
        fx_rate_source=fx_rate_source,
        subtotal=doc_totals.subtotal,
        tax_amount=doc_totals.tax_amount,
        total_amount=doc_totals.total_amount,
        base_subtotal=base_sub,
        base_tax_amount=base_tax,
        base_total_amount=base_total,
        is_final_invoice=is_final_invoice,
        items=items,
    )


def _parse_delivery_csv(raw_bytes: bytes) -> ExtractedDeliveryReceipt:
    _, rows = _read_rows(raw_bytes, DELIVERY_REQUIRED_COLUMNS)
    errors: list[RowValidationError] = []
    _check_consistent_header(
        rows,
        ("delivery_number", "delivery_date", "po_number_ref"),
        errors,
    )

    first_row_num, first = rows[0]
    delivery_number = _parse_required_str(first, "delivery_number", first_row_num, errors)
    po_number_ref = _parse_optional_str(first, "po_number_ref")
    delivery_date = _parse_date(first, "delivery_date", first_row_num, errors, required=True)
    notes = _parse_optional_str(first, "notes")

    seen_lines: set[int] = set()
    items: list[ExtractedDeliveryLine] = []

    for row_num, row in rows:
        line_num = _parse_int(row, "line_number", row_num, errors, min_value=1)
        if line_num is not None:
            if line_num in seen_lines:
                errors.append(
                    RowValidationError(
                        row_number=row_num,
                        field="line_number",
                        message=f"Duplicate line_number {line_num} in delivery CSV",
                    )
                )
            seen_lines.add(line_num)

        desc = _parse_required_str(row, "description", row_num, errors)
        sku = _parse_optional_str(row, "sku")
        unit = _parse_optional_str(row, "unit") or "UNIT"
        received = _parse_decimal(row, "received_quantity", row_num, errors, required=True)
        damaged = _parse_decimal(
            row, "damaged_quantity", row_num, errors, required=False, default=Decimal("0")
        )

        if line_num is None or received is None or damaged is None or not desc:
            continue

        if received < 0:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="received_quantity",
                    message="received_quantity cannot be negative",
                )
            )
            continue
        if damaged < 0:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="damaged_quantity",
                    message="damaged_quantity cannot be negative",
                )
            )
            continue
        if damaged > received:
            errors.append(
                RowValidationError(
                    row_number=row_num,
                    field="damaged_quantity",
                    message=f"damaged_quantity ({damaged}) cannot exceed received_quantity ({received})",
                )
            )
            continue

        items.append(
            ExtractedDeliveryLine(
                line_number=line_num,
                sku=sku,
                description=desc,
                unit=unit,
                received_quantity=round_storage(received),
                damaged_quantity=round_storage(damaged),
            )
        )

    if errors or delivery_date is None:
        raise CSVValidationError("Delivery receipt CSV validation failed", errors)

    return ExtractedDeliveryReceipt(
        delivery_number=delivery_number,
        po_number_ref=po_number_ref,
        delivery_date=delivery_date,
        notes=notes,
        items=items,
    )


def parse_csv_document(raw_bytes: bytes, document_type: DocumentType) -> ExtractedDocument:
    """Parse and validate a supported CSV document into structured Pydantic models."""
    if document_type == DocumentType.PURCHASE_ORDER:
        return _parse_po_csv(raw_bytes)
    if document_type == DocumentType.INVOICE:
        return _parse_invoice_csv(raw_bytes)
    if document_type == DocumentType.DELIVERY_RECEIPT:
        return _parse_delivery_csv(raw_bytes)
    raise CSVValidationError(
        f"CSV ingestion is not supported for document_type {document_type.value} in M2",
        [RowValidationError(field="document_type", message=f"Unsupported document_type: {document_type.value}")],
    )
