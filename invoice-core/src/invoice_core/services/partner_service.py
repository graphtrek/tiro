from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import case, func
from sqlalchemy.orm import Session, selectinload

from invoice_core.db import BankTransaction, Customer, Invoice, Supplier, _enum_str, _PaymentStatus
from invoice_core.models import CustomerIn, CustomerUpdate, SupplierIn, SupplierUpdate
from invoice_core.services._helpers import OWN_COMPANY_NAME_FILTER
from invoice_core.timeutil import utcnow


@dataclass
class AmountByCurrency:
    currency: str
    total: float


@dataclass
class SupplierSummary:
    supplier_count: int
    invoice_count: int
    unpaid_count: int
    bank_count: int
    invoice_totals: list[AmountByCurrency]
    bank_totals: list[AmountByCurrency]


@dataclass
class SupplierRow:
    id: int
    name: str
    tax_id: str | None
    invoice_count: int
    unpaid_count: int
    bank_count: int
    last_invoice_date: date | None
    invoice_total: float | None = None
    bank_total: float | None = None


@dataclass
class PartnerInvoiceRow:
    id: int
    invoice_number: str
    invoice_date: date | None
    amount_total: float | None
    payment_status: str
    invoice_file_id: int | None
    bank_txn_db_id: int | None = None
    bank_txn_external_id: str | None = None


@dataclass
class PartnerTxnRow:
    id: int
    transaction_id: str
    bank: str
    transaction_date: datetime
    amount: float
    currency: str
    description: str | None


@dataclass
class SupplierDetail:
    id: int
    name: str
    tax_id: str | None
    address: str | None
    email: str | None
    phone: str | None
    iban: str | None
    bban: str | None
    bank_accounts: str | None
    known_names: str | None
    invoices: list[PartnerInvoiceRow] = field(default_factory=list)
    bank_transactions: list[PartnerTxnRow] = field(default_factory=list)


@dataclass
class CustomerRow:
    id: int
    name: str
    tax_id: str | None
    invoice_count: int
    unpaid_count: int
    bank_count: int
    last_invoice_date: date | None
    invoice_total: float | None = None
    bank_total: float | None = None


@dataclass
class CustomerDetail:
    id: int
    name: str
    tax_id: str | None
    address: str | None
    email: str | None
    phone: str | None
    payment_terms: int | None
    color: str | None
    iban: str | None
    bban: str | None
    bank_accounts: str | None
    known_names: str | None
    invoices: list[PartnerInvoiceRow] = field(default_factory=list)
    bank_transactions: list[PartnerTxnRow] = field(default_factory=list)


def _partner_invoice_rows(invoices: list[Invoice]) -> list[PartnerInvoiceRow]:
    """Build one PartnerInvoiceRow per invoice.

    `bank_txn_db_id`/`bank_txn_external_id` report the *most recently dated*
    linked transaction (`transaction_date` desc), not the first one inserted
    (i.e. not `i.bank_transactions[0]` in raw relationship order, which is
    PK/insert order and can disagree with date order) — this matches how
    invoice_service.py orders the same concept. `i.bank_transactions` is
    expected to already be eagerly loaded (see selectinload in get_supplier/
    get_customer) so this sort is in-Python over an already-fetched list, not
    an extra query.
    """
    rows = []
    for i in invoices:
        txns = sorted(i.bank_transactions, key=lambda t: t.transaction_date, reverse=True)
        txn = txns[0] if txns else None
        rows.append(
            PartnerInvoiceRow(
                id=i.id,
                invoice_number=i.invoice_number,
                invoice_date=i.invoice_date,
                amount_total=i.amount_total,
                payment_status=_enum_str(i.payment_status),
                invoice_file_id=i.invoice_file_id,
                bank_txn_db_id=txn.id if txn else None,
                bank_txn_external_id=txn.transaction_id if txn else None,
            )
        )
    return rows


# list_suppliers() and list_customers() below are intentionally near-identical
# (same stats-join shape, just Supplier vs. Customer) — with only 2 call sites,
# sharing that logic isn't worth the extra indirection. If you change one,
# check whether the other needs the same change.
def list_suppliers(db: Session) -> list[SupplierRow]:
    inv_stats = (
        db.query(
            Invoice.supplier_id,
            func.count(Invoice.id).label("inv_count"),
            func.count(case((Invoice.payment_status == _PaymentStatus.UNPAID, Invoice.id))).label(
                "unpaid_count"
            ),
            func.max(Invoice.invoice_date).label("last_date"),
            func.sum(Invoice.amount_total).label("inv_total"),
        )
        .group_by(Invoice.supplier_id)
        .all()
    )
    inv_map = {r.supplier_id: r for r in inv_stats}

    bank_stats = (
        db.query(
            BankTransaction.supplier_id,
            func.count(BankTransaction.id).label("bank_count"),
            func.sum(BankTransaction.amount).label("bank_total"),
        )
        .filter(BankTransaction.supplier_id.isnot(None))
        .group_by(BankTransaction.supplier_id)
        .all()
    )
    bank_map = {r.supplier_id: r for r in bank_stats}

    suppliers = db.query(Supplier).order_by(Supplier.name).all()
    return [
        SupplierRow(
            id=sup.id,
            name=sup.name,
            tax_id=sup.tax_id,
            invoice_count=inv_map[sup.id].inv_count if sup.id in inv_map else 0,
            unpaid_count=inv_map[sup.id].unpaid_count if sup.id in inv_map else 0,
            bank_count=bank_map[sup.id].bank_count if sup.id in bank_map else 0,
            last_invoice_date=inv_map[sup.id].last_date if sup.id in inv_map else None,
            invoice_total=inv_map[sup.id].inv_total if sup.id in inv_map else None,
            bank_total=bank_map[sup.id].bank_total if sup.id in bank_map else None,
        )
        for sup in suppliers
    ]


def get_supplier_summary(db: Session) -> SupplierSummary:
    # `excluded` is the mirror image of the filter used elsewhere: it collects
    # the IDs of suppliers that ARE our own company, so they can be subtracted
    # out of every count/sum below via `~Supplier.id.in_(excluded)`.
    excluded = db.query(Supplier.id).filter(Supplier.name.ilike(OWN_COMPANY_NAME_FILTER)).subquery()

    supplier_count = (
        db.query(func.count(Supplier.id)).filter(~Supplier.id.in_(excluded)).scalar() or 0
    )

    inv_q = (
        db.query(
            Invoice.currency,
            func.count(Invoice.id).label("cnt"),
            func.count(case((Invoice.payment_status == _PaymentStatus.UNPAID, Invoice.id))).label(
                "unpaid"
            ),
            func.sum(Invoice.amount_total).label("total"),
        )
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .filter(~Supplier.id.in_(excluded))
        .group_by(Invoice.currency)
        .all()
    )
    invoice_count = sum(r.cnt for r in inv_q)
    unpaid_count = sum(r.unpaid for r in inv_q)
    invoice_totals = [
        AmountByCurrency(currency=r.currency or "?", total=r.total or 0)
        for r in sorted(inv_q, key=lambda r: r.currency or "")
        if r.total
    ]

    bank_q = (
        db.query(
            BankTransaction.currency,
            func.count(BankTransaction.id).label("cnt"),
            func.sum(BankTransaction.amount).label("total"),
        )
        .join(Supplier, BankTransaction.supplier_id == Supplier.id)
        .filter(~Supplier.id.in_(excluded))
        .group_by(BankTransaction.currency)
        .all()
    )
    bank_count = sum(r.cnt for r in bank_q)
    bank_totals = [
        AmountByCurrency(currency=r.currency, total=r.total or 0)
        for r in sorted(bank_q, key=lambda r: r.currency)
        if r.total
    ]

    return SupplierSummary(
        supplier_count=supplier_count,
        invoice_count=invoice_count,
        unpaid_count=unpaid_count,
        bank_count=bank_count,
        invoice_totals=invoice_totals,
        bank_totals=bank_totals,
    )


def get_supplier(db: Session, supplier_id: int) -> SupplierDetail | None:
    sup = db.query(Supplier).filter_by(id=supplier_id).first()
    if not sup:
        return None
    # selectinload(Invoice.bank_transactions): _partner_invoice_rows reads
    # i.bank_transactions[0] per invoice — without eager loading that's one
    # extra query per invoice (N+1).
    invoices = (
        db.query(Invoice)
        .options(selectinload(Invoice.bank_transactions))
        .filter(Invoice.supplier_id == supplier_id)
        .order_by(Invoice.invoice_date.desc().nullslast())
        .all()
    )
    bank_txns = (
        db.query(BankTransaction)
        .filter(BankTransaction.supplier_id == supplier_id)
        .order_by(BankTransaction.transaction_date.desc())
        .all()
    )
    return SupplierDetail(
        id=sup.id,
        name=sup.name,
        tax_id=sup.tax_id,
        address=sup.address,
        email=sup.email,
        phone=sup.phone,
        iban=sup.iban,
        bban=sup.bban,
        bank_accounts=sup.bank_accounts,
        known_names=sup.known_names,
        invoices=_partner_invoice_rows(invoices),
        bank_transactions=[
            PartnerTxnRow(
                id=t.id,
                transaction_id=t.transaction_id,
                bank=t.bank,
                transaction_date=t.transaction_date,
                amount=t.amount,
                currency=t.currency,
                description=t.description,
            )
            for t in bank_txns
        ],
    )


def list_customers(db: Session) -> list[CustomerRow]:
    inv_stats = (
        db.query(
            Invoice.customer_id,
            func.count(Invoice.id).label("inv_count"),
            func.count(case((Invoice.payment_status == _PaymentStatus.UNPAID, Invoice.id))).label(
                "unpaid_count"
            ),
            func.max(Invoice.invoice_date).label("last_date"),
            func.sum(Invoice.amount_total).label("inv_total"),
        )
        .group_by(Invoice.customer_id)
        .all()
    )
    inv_map = {r.customer_id: r for r in inv_stats}

    bank_stats = (
        db.query(
            BankTransaction.customer_id,
            func.count(BankTransaction.id).label("bank_count"),
            func.sum(BankTransaction.amount).label("bank_total"),
        )
        .filter(BankTransaction.customer_id.isnot(None))
        .group_by(BankTransaction.customer_id)
        .all()
    )
    bank_map = {r.customer_id: r for r in bank_stats}

    customers = db.query(Customer).order_by(Customer.name).all()
    return [
        CustomerRow(
            id=cust.id,
            name=cust.name,
            tax_id=cust.tax_id,
            invoice_count=inv_map[cust.id].inv_count if cust.id in inv_map else 0,
            unpaid_count=inv_map[cust.id].unpaid_count if cust.id in inv_map else 0,
            bank_count=bank_map[cust.id].bank_count if cust.id in bank_map else 0,
            last_invoice_date=inv_map[cust.id].last_date if cust.id in inv_map else None,
            invoice_total=inv_map[cust.id].inv_total if cust.id in inv_map else None,
            bank_total=bank_map[cust.id].bank_total if cust.id in bank_map else None,
        )
        for cust in customers
    ]


def get_customer(db: Session, customer_id: int) -> CustomerDetail | None:
    cust = db.query(Customer).filter_by(id=customer_id).first()
    if not cust:
        return None
    # selectinload: see get_supplier — _partner_invoice_rows touches
    # i.bank_transactions[0] per row.
    invoices = (
        db.query(Invoice)
        .options(selectinload(Invoice.bank_transactions))
        .filter(Invoice.customer_id == customer_id)
        .order_by(Invoice.invoice_date.desc().nullslast())
        .all()
    )
    bank_txns = (
        db.query(BankTransaction)
        .filter(BankTransaction.customer_id == customer_id)
        .order_by(BankTransaction.transaction_date.desc())
        .all()
    )
    return CustomerDetail(
        id=cust.id,
        name=cust.name,
        tax_id=cust.tax_id,
        address=cust.address,
        email=cust.email,
        phone=cust.phone,
        payment_terms=cust.payment_terms,
        color=cust.color,
        iban=cust.iban,
        bban=cust.bban,
        bank_accounts=cust.bank_accounts,
        known_names=cust.known_names,
        invoices=_partner_invoice_rows(invoices),
        bank_transactions=[
            PartnerTxnRow(
                id=t.id,
                transaction_id=t.transaction_id,
                bank=t.bank,
                transaction_date=t.transaction_date,
                amount=t.amount,
                currency=t.currency,
                description=t.description,
            )
            for t in bank_txns
        ],
    )


# ── Manual create/edit/delete ────────────────────────────────────────────────


def _name_taken(model, db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = db.query(model).filter(func.lower(model.name) == name.lower())
    if exclude_id is not None:
        query = query.filter(model.id != exclude_id)
    return query.first() is not None


def _tax_id_taken(model, db: Session, tax_id: str | None, exclude_id: int | None = None) -> bool:
    if not tax_id:
        return False
    query = db.query(model).filter(model.tax_id == tax_id)
    if exclude_id is not None:
        query = query.filter(model.id != exclude_id)
    return query.first() is not None


def _has_linked_records(model, db: Session, partner_id: int) -> bool:
    field_name = "supplier_id" if model is Supplier else "customer_id"
    if db.query(Invoice).filter(getattr(Invoice, field_name) == partner_id).first() is not None:
        return True
    return (
        db.query(BankTransaction).filter(getattr(BankTransaction, field_name) == partner_id).first()
        is not None
    )


def create_supplier(db: Session, payload: SupplierIn) -> Supplier:
    if _name_taken(Supplier, db, payload.name):
        raise ValueError(f"Supplier '{payload.name}' already exists")
    if _tax_id_taken(Supplier, db, payload.tax_id):
        raise ValueError(f"Supplier with tax_id '{payload.tax_id}' already exists")
    record = Supplier(**payload.model_dump())
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def update_supplier(db: Session, supplier_id: int, payload: SupplierUpdate) -> Supplier | None:
    record = db.query(Supplier).filter(Supplier.id == supplier_id).one_or_none()
    if record is None:
        return None
    if _name_taken(Supplier, db, payload.name, exclude_id=supplier_id):
        raise ValueError(f"Supplier '{payload.name}' already exists")
    if _tax_id_taken(Supplier, db, payload.tax_id, exclude_id=supplier_id):
        raise ValueError(f"Supplier with tax_id '{payload.tax_id}' already exists")
    for key, value in payload.model_dump().items():
        setattr(record, key, value)
    record.updated_at = utcnow()
    db.commit()
    db.refresh(record)
    return record


def delete_supplier(db: Session, supplier_id: int) -> bool:
    record = db.query(Supplier).filter(Supplier.id == supplier_id).one_or_none()
    if record is None:
        return False
    if _has_linked_records(Supplier, db, supplier_id):
        raise ValueError("Cannot delete a supplier with linked invoices or bank transactions")
    db.delete(record)
    db.commit()
    return True


def create_customer(db: Session, payload: CustomerIn) -> Customer:
    if _name_taken(Customer, db, payload.name):
        raise ValueError(f"Customer '{payload.name}' already exists")
    if _tax_id_taken(Customer, db, payload.tax_id):
        raise ValueError(f"Customer with tax_id '{payload.tax_id}' already exists")
    record = Customer(**payload.model_dump())
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def update_customer(db: Session, customer_id: int, payload: CustomerUpdate) -> Customer | None:
    record = db.query(Customer).filter(Customer.id == customer_id).one_or_none()
    if record is None:
        return None
    if _name_taken(Customer, db, payload.name, exclude_id=customer_id):
        raise ValueError(f"Customer '{payload.name}' already exists")
    if _tax_id_taken(Customer, db, payload.tax_id, exclude_id=customer_id):
        raise ValueError(f"Customer with tax_id '{payload.tax_id}' already exists")
    for key, value in payload.model_dump().items():
        setattr(record, key, value)
    record.updated_at = utcnow()
    db.commit()
    db.refresh(record)
    return record


def delete_customer(db: Session, customer_id: int) -> bool:
    record = db.query(Customer).filter(Customer.id == customer_id).one_or_none()
    if record is None:
        return False
    if _has_linked_records(Customer, db, customer_id):
        raise ValueError("Cannot delete a customer with linked invoices or bank transactions")
    db.delete(record)
    db.commit()
    return True
