from __future__ import annotations

from enum import StrEnum

from app.models.enums import (
    CreditNoteStatus,
    DeliveryStatus,
    DocumentProcessingStatus,
    InvoiceStatus,
    JobStatus,
    MatchStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
    PurchaseOrderStatus,
    ReconciliationStatus,
)


class InvalidStateTransitionError(ValueError):
    def __init__(self, entity: str, current: StrEnum, target: StrEnum) -> None:
        self.entity = entity
        self.current = current
        self.target = target
        super().__init__(
            f"Invalid {entity} transition from {current.value} to {target.value}"
        )


DOCUMENT_PROCESSING_TRANSITIONS: dict[DocumentProcessingStatus, frozenset[DocumentProcessingStatus]] = {
    DocumentProcessingStatus.UPLOADED: frozenset({
        DocumentProcessingStatus.QUEUED,
        DocumentProcessingStatus.PROCESSING,
        DocumentProcessingStatus.FAILED,
    }),
    DocumentProcessingStatus.QUEUED: frozenset({
        DocumentProcessingStatus.PROCESSING,
        DocumentProcessingStatus.FAILED,
    }),
    DocumentProcessingStatus.PROCESSING: frozenset({
        DocumentProcessingStatus.EXTRACTED,
        DocumentProcessingStatus.FAILED,
    }),
    DocumentProcessingStatus.EXTRACTED: frozenset(),
    DocumentProcessingStatus.FAILED: frozenset({
        DocumentProcessingStatus.QUEUED,
    }),
}

DELIVERY_TRANSITIONS: dict[DeliveryStatus, frozenset[DeliveryStatus]] = {
    DeliveryStatus.RECORDED: frozenset({
        DeliveryStatus.VERIFIED,
        DeliveryStatus.DISPUTED,
        DeliveryStatus.CANCELLED,
    }),
    DeliveryStatus.VERIFIED: frozenset({
        DeliveryStatus.DISPUTED,
    }),
    DeliveryStatus.DISPUTED: frozenset({
        DeliveryStatus.VERIFIED,
        DeliveryStatus.CANCELLED,
    }),
    DeliveryStatus.CANCELLED: frozenset(),
}

# Separate PO fulfilment and invoicing tracks avoid ambiguity when deliveries
# and split invoices arrive independently or out of order.
PO_FULFILMENT_TRANSITIONS: dict[POFulfilmentStatus, frozenset[POFulfilmentStatus]] = {
    POFulfilmentStatus.NOT_DELIVERED: frozenset({
        POFulfilmentStatus.PARTIALLY_DELIVERED,
        POFulfilmentStatus.FULLY_DELIVERED,
        POFulfilmentStatus.SHORT_CLOSED,
    }),
    POFulfilmentStatus.PARTIALLY_DELIVERED: frozenset({
        POFulfilmentStatus.PARTIALLY_DELIVERED,
        POFulfilmentStatus.FULLY_DELIVERED,
        POFulfilmentStatus.SHORT_CLOSED,
    }),
    POFulfilmentStatus.FULLY_DELIVERED: frozenset(),
    POFulfilmentStatus.SHORT_CLOSED: frozenset(),
}

PO_INVOICING_TRANSITIONS: dict[POInvoicingStatus, frozenset[POInvoicingStatus]] = {
    POInvoicingStatus.NOT_INVOICED: frozenset({
        POInvoicingStatus.PARTIALLY_INVOICED,
        POInvoicingStatus.FULLY_INVOICED,
    }),
    POInvoicingStatus.PARTIALLY_INVOICED: frozenset({
        POInvoicingStatus.NOT_INVOICED,
        POInvoicingStatus.PARTIALLY_INVOICED,
        POInvoicingStatus.FULLY_INVOICED,
    }),
    POInvoicingStatus.FULLY_INVOICED: frozenset({
        POInvoicingStatus.NOT_INVOICED,
        POInvoicingStatus.PARTIALLY_INVOICED,
    }),
}

# Overall PO lifecycle supports repeated partial updates and invoice-before-delivery flows.
PURCHASE_ORDER_TRANSITIONS: dict[PurchaseOrderStatus, frozenset[PurchaseOrderStatus]] = {
    PurchaseOrderStatus.DRAFT: frozenset({
        PurchaseOrderStatus.ISSUED,
        PurchaseOrderStatus.CANCELLED,
    }),
    PurchaseOrderStatus.ISSUED: frozenset({
        PurchaseOrderStatus.PARTIALLY_DELIVERED,
        PurchaseOrderStatus.DELIVERED,
        PurchaseOrderStatus.PARTIALLY_INVOICED,
        PurchaseOrderStatus.INVOICED,
        PurchaseOrderStatus.CLOSED,
        PurchaseOrderStatus.CANCELLED,
    }),
    PurchaseOrderStatus.PARTIALLY_DELIVERED: frozenset({
        PurchaseOrderStatus.PARTIALLY_DELIVERED,
        PurchaseOrderStatus.DELIVERED,
        PurchaseOrderStatus.PARTIALLY_INVOICED,
        PurchaseOrderStatus.INVOICED,
        PurchaseOrderStatus.CLOSED,
    }),
    PurchaseOrderStatus.DELIVERED: frozenset({
        PurchaseOrderStatus.PARTIALLY_INVOICED,
        PurchaseOrderStatus.INVOICED,
        PurchaseOrderStatus.CLOSED,
    }),
    PurchaseOrderStatus.PARTIALLY_INVOICED: frozenset({
        PurchaseOrderStatus.ISSUED,
        PurchaseOrderStatus.PARTIALLY_INVOICED,
        PurchaseOrderStatus.PARTIALLY_DELIVERED,
        PurchaseOrderStatus.DELIVERED,
        PurchaseOrderStatus.INVOICED,
        PurchaseOrderStatus.CLOSED,
    }),
    PurchaseOrderStatus.INVOICED: frozenset({
        PurchaseOrderStatus.ISSUED,
        PurchaseOrderStatus.PARTIALLY_DELIVERED,
        PurchaseOrderStatus.DELIVERED,
        PurchaseOrderStatus.PARTIALLY_INVOICED,
        PurchaseOrderStatus.CLOSED,
    }),
    PurchaseOrderStatus.CLOSED: frozenset(),
    PurchaseOrderStatus.CANCELLED: frozenset(),
}

# Invoices must pass through deterministic verification before approval or rejection.
INVOICE_TRANSITIONS: dict[InvoiceStatus, frozenset[InvoiceStatus]] = {
    InvoiceStatus.DRAFT: frozenset({
        InvoiceStatus.PENDING_VERIFICATION,
        InvoiceStatus.CANCELLED,
    }),
    InvoiceStatus.PENDING_VERIFICATION: frozenset({
        InvoiceStatus.MATCHED,
        InvoiceStatus.DISCREPANCY_DETECTED,
        InvoiceStatus.CANCELLED,
    }),
    InvoiceStatus.MATCHED: frozenset({
        InvoiceStatus.DISCREPANCY_DETECTED,
        InvoiceStatus.APPROVED,
        InvoiceStatus.REJECTED,
    }),
    InvoiceStatus.DISCREPANCY_DETECTED: frozenset({
        InvoiceStatus.PENDING_VERIFICATION,
        InvoiceStatus.MATCHED,
        InvoiceStatus.APPROVED,
        InvoiceStatus.REJECTED,
        InvoiceStatus.CANCELLED,
    }),
    InvoiceStatus.APPROVED: frozenset(),
    InvoiceStatus.REJECTED: frozenset(),
    InvoiceStatus.CANCELLED: frozenset(),
}

CREDIT_NOTE_TRANSITIONS: dict[CreditNoteStatus, frozenset[CreditNoteStatus]] = {
    CreditNoteStatus.DRAFT: frozenset({
        CreditNoteStatus.ISSUED,
        CreditNoteStatus.CANCELLED,
    }),
    CreditNoteStatus.ISSUED: frozenset({
        CreditNoteStatus.APPLIED,
        CreditNoteStatus.CANCELLED,
    }),
    CreditNoteStatus.APPLIED: frozenset(),
    CreditNoteStatus.CANCELLED: frozenset(),
}

# Confirmed matches can still be rejected before financial approval if an error is caught.
MATCH_TRANSITIONS: dict[MatchStatus, frozenset[MatchStatus]] = {
    MatchStatus.PROPOSED: frozenset({
        MatchStatus.CONFIRMED,
        MatchStatus.REJECTED,
    }),
    MatchStatus.CONFIRMED: frozenset({
        MatchStatus.REJECTED,
    }),
    MatchStatus.REJECTED: frozenset(),
}

# Deterministic outcomes (MATCHED / DISCREPANCY_FOUND) can be queued in PENDING_REVIEW
# or finalized directly by human reviewers into APPROVED or REJECTED.
RECONCILIATION_TRANSITIONS: dict[ReconciliationStatus, frozenset[ReconciliationStatus]] = {
    ReconciliationStatus.MATCHED: frozenset({
        ReconciliationStatus.PENDING_REVIEW,
        ReconciliationStatus.DISCREPANCY_FOUND,
        ReconciliationStatus.APPROVED,
        ReconciliationStatus.REJECTED,
    }),
    ReconciliationStatus.DISCREPANCY_FOUND: frozenset({
        ReconciliationStatus.MATCHED,
        ReconciliationStatus.PENDING_REVIEW,
        ReconciliationStatus.APPROVED,
        ReconciliationStatus.REJECTED,
    }),
    ReconciliationStatus.PENDING_REVIEW: frozenset({
        ReconciliationStatus.APPROVED,
        ReconciliationStatus.REJECTED,
    }),
    ReconciliationStatus.APPROVED: frozenset(),
    ReconciliationStatus.REJECTED: frozenset(),
}

JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({
        JobStatus.PROCESSING,
        JobStatus.FAILED,
    }),
    JobStatus.PROCESSING: frozenset({
        JobStatus.COMPLETED,
        JobStatus.RETRYING,
        JobStatus.FAILED,
    }),
    JobStatus.RETRYING: frozenset({
        JobStatus.PROCESSING,
        JobStatus.FAILED,
    }),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.FAILED: frozenset({
        JobStatus.PENDING,
    }),
}

_TRANSITION_REGISTRY: dict[type[StrEnum], tuple[str, dict[StrEnum, frozenset[StrEnum]]]] = {
    DocumentProcessingStatus: ("document", DOCUMENT_PROCESSING_TRANSITIONS),  # type: ignore[dict-item]
    DeliveryStatus: ("delivery", DELIVERY_TRANSITIONS),  # type: ignore[dict-item]
    POFulfilmentStatus: ("po_fulfilment", PO_FULFILMENT_TRANSITIONS),  # type: ignore[dict-item]
    POInvoicingStatus: ("po_invoicing", PO_INVOICING_TRANSITIONS),  # type: ignore[dict-item]
    PurchaseOrderStatus: ("purchase_order", PURCHASE_ORDER_TRANSITIONS),  # type: ignore[dict-item]
    InvoiceStatus: ("invoice", INVOICE_TRANSITIONS),  # type: ignore[dict-item]
    CreditNoteStatus: ("credit_note", CREDIT_NOTE_TRANSITIONS),  # type: ignore[dict-item]
    MatchStatus: ("match", MATCH_TRANSITIONS),  # type: ignore[dict-item]
    ReconciliationStatus: ("reconciliation", RECONCILIATION_TRANSITIONS),  # type: ignore[dict-item]
    JobStatus: ("job", JOB_TRANSITIONS),  # type: ignore[dict-item]
}


def can_transition(current: StrEnum, target: StrEnum) -> bool:
    if type(current) is not type(target):
        raise TypeError("current and target statuses must be the same enum type")
    entry = _TRANSITION_REGISTRY.get(type(current))
    if entry is None:
        raise TypeError(f"No state machine registered for {type(current).__name__}")
    _, transitions = entry
    return target in transitions.get(current, frozenset())


def transition_status[E: StrEnum](current: E, target: E) -> E:
    """Validate and return the next status, rejecting disallowed transitions."""
    if type(current) is not type(target):
        raise TypeError("current and target statuses must be the same enum type")
    entry = _TRANSITION_REGISTRY.get(type(current))
    if entry is None:
        raise TypeError(f"No state machine registered for {type(current).__name__}")
    entity_name, transitions = entry
    if target not in transitions.get(current, frozenset()):
        raise InvalidStateTransitionError(entity_name, current, target)
    return target
