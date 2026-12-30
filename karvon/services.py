"""Business rules of the terminal.

Both the REST API and the web UI call these functions. Nothing here knows about HTTP.
Every function works inside the caller's session and only flushes; the caller commits.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from karvon import notify
from karvon.models import (
    AuditEvent,
    Charge,
    Driver,
    Operation,
    OperationStatus,
    OperationType,
    StockLot,
    Tariff,
    Vehicle,
    Visit,
    VisitStatus,
    WeighTicket,
    YardSlot,
    YardZone,
    as_utc,
    utcnow,
)

PARKING_TARIFF = "parking_day"
WEIGHBRIDGE_TARIFF = "weighbridge"

ON_SITE = (VisitStatus.registered, VisitStatus.parked, VisitStatus.in_operation)
OPEN_OPERATION = (OperationStatus.planned, OperationStatus.in_progress)


class DomainError(Exception):
    """A business rule was violated. `code` is stable and safe to show to API clients."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class NotFound(DomainError):
    def __init__(self, what: str, ident: object) -> None:
        super().__init__("not_found", f"{what} {ident} not found")


def get[T](session: Session, model: type[T], ident: object) -> T:
    obj = session.get(model, ident)
    if obj is None:
        raise NotFound(model.__name__, ident)
    return obj


def audit(
    session: Session,
    action: str,
    visit: Visit | None = None,
    details: str | None = None,
    op: Operation | None = None,
) -> None:
    """Record who did what, and queue a Telegram message for it (see karvon/notify.py).

    The web/API layer puts the logged-in user in `session.info`.
    """
    notify.queue_event(session, action, visit, op)
    actor = session.info.get("actor")
    session.add(
        AuditEvent(
            user_id=actor.id if actor else None,
            username=actor.username if actor else "system",
            action=action,
            visit=visit,
            details=details,
        )
    )


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# --- gate --------------------------------------------------------------------


@dataclass
class GateInData:
    plate_number: str
    driver_name: str
    driver_passport: str
    trailer_number: str | None = None
    country: str | None = None
    driver_phone: str | None = None
    tir_carnet_number: str | None = None
    cmr_number: str | None = None
    cargo_description: str | None = None
    sender: str | None = None
    consignee: str | None = None
    loading_place: str | None = None
    delivery_place: str | None = None


def gate_in(session: Session, data: GateInData) -> Visit:
    plate = data.plate_number.strip().upper()
    if not plate:
        raise DomainError("invalid_plate", "Plate number is required")

    country = data.country
    if country and not (len(country) == 2 and country.isascii() and country.isalpha()):
        raise DomainError("invalid_country", "Country code must contain exactly two letters (A-Z)")

    vehicle = session.scalar(select(Vehicle).where(Vehicle.plate_number == plate))
    if vehicle is None:
        vehicle = Vehicle(plate_number=plate)
        session.add(vehicle)
    vehicle.trailer_number = data.trailer_number or vehicle.trailer_number
    if country:
        vehicle.country = country.upper()

    on_site = session.scalar(
        select(Visit).where(Visit.vehicle == vehicle, Visit.status.not_in([VisitStatus.exited]))
    )
    if on_site is not None:
        raise DomainError("already_on_site", f"Vehicle {plate} is already in visit {on_site.id}")

    passport = data.driver_passport.strip().upper()
    driver = session.scalar(select(Driver).where(Driver.passport_number == passport))
    if driver is None:
        driver = Driver(passport_number=passport, full_name=data.driver_name.strip())
        session.add(driver)
    driver.full_name = data.driver_name.strip() or driver.full_name
    driver.phone = data.driver_phone or driver.phone

    visit = Visit(
        vehicle=vehicle,
        driver=driver,
        tir_carnet_number=data.tir_carnet_number,
        cmr_number=data.cmr_number,
        cargo_description=data.cargo_description,
        sender=data.sender,
        consignee=data.consignee,
        loading_place=data.loading_place,
        delivery_place=data.delivery_place,
    )
    session.add(visit)
    audit(session, "gate_in", visit, plate)
    session.flush()
    return visit


# Fields of a visit that go on its documents and can be filled in after gate-in.
DOCUMENT_FIELDS = (
    "cmr_number",
    "tir_carnet_number",
    "cargo_description",
    "sender",
    "consignee",
    "loading_place",
    "delivery_place",
)


def update_documents(session: Session, visit_id: int, values: dict[str, str | None]) -> Visit:
    """Set shipping details (CMR number, sender, consignee, places...). Empty means unknown."""
    visit = get(session, Visit, visit_id)
    changed = []
    for name in DOCUMENT_FIELDS:
        if name not in values:
            continue
        value = (values[name] or "").strip() or None
        if getattr(visit, name) != value:
            setattr(visit, name, value)
            changed.append(name)
    if changed:
        audit(session, "documents", visit, ", ".join(changed))
    session.flush()
    return visit


def request_exit(session: Session, visit_id: int) -> Visit:
    """Check exit rules, add the parking charge and move the visit to payment."""
    visit = get(session, Visit, visit_id)
    if visit.status not in (VisitStatus.registered, VisitStatus.parked):
        raise DomainError("bad_status", f"Cannot request exit from status {visit.status.value}")

    for op in visit.operations:
        if op.status in OPEN_OPERATION:
            raise DomainError("open_operation", f"Operation {op.id} is not finished")
        if op.status == OperationStatus.completed and not op.customs_cleared:
            raise DomainError("customs_pending", f"Operation {op.id} is not customs cleared")

    days = parking_days(visit)
    if days > 0:
        _add_charge(session, visit, PARKING_TARIFF, Decimal(days), f"Parking, {days} day(s)")

    visit.status = VisitStatus.cleared if visit.total_due == 0 else VisitStatus.awaiting_payment
    audit(session, "request_exit", visit, f"{visit.total_due}")
    session.flush()
    return visit


def gate_out(session: Session, visit_id: int) -> Visit:
    visit = get(session, Visit, visit_id)
    if visit.status != VisitStatus.cleared:
        raise DomainError("not_cleared", "Visit must be cleared before the vehicle leaves")
    visit.slot = None
    visit.status = VisitStatus.exited
    visit.exited_at = utcnow()
    audit(session, "gate_out", visit)
    session.flush()
    return visit


def parking_days(visit: Visit) -> int:
    """Started days on site. Any stay counts as at least one day."""
    end = as_utc(visit.exited_at) if visit.exited_at else utcnow()
    seconds = (end - as_utc(visit.arrived_at)).total_seconds()
    return max(1, math.ceil(seconds / 86400))


LONG_STAY = timedelta(hours=48)


def time_on_site(visit: Visit) -> timedelta:
    """Exact time between arrival and exit (or now, while the vehicle is still on site)."""
    end = as_utc(visit.exited_at) if visit.exited_at else utcnow()
    return max(timedelta(0), end - as_utc(visit.arrived_at))


def format_duration(
    delta: timedelta, day: str = "{n}d", hour: str = "{n}h", minute: str = "{n}m"
) -> str:
    """Short label such as `2d 3h`, `5h 10m` or `45m`; pass translated unit patterns."""
    minutes = int(delta.total_seconds() // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        parts = [day.format(n=days), hour.format(n=hours)]
    elif hours:
        parts = [hour.format(n=hours), minute.format(n=mins)]
    else:
        parts = [minute.format(n=mins)]
    return " ".join(parts)


# --- yard --------------------------------------------------------------------


def free_slots(session: Session) -> list[YardSlot]:
    taken = select(Visit.slot_id).where(Visit.slot_id.is_not(None))
    return list(
        session.scalars(select(YardSlot).where(YardSlot.id.not_in(taken)).order_by(YardSlot.id))
    )


def park(session: Session, visit_id: int, slot_id: int | None = None) -> Visit:
    """Put the vehicle in a slot. Without `slot_id` the first free slot is used."""
    visit = get(session, Visit, visit_id)
    if visit.status not in (VisitStatus.registered, VisitStatus.parked):
        raise DomainError("bad_status", f"Cannot park a visit in status {visit.status.value}")

    if slot_id is None:
        slots = free_slots(session)
        if not slots:
            raise DomainError("yard_full", "No free yard slots")
        slot = slots[0]
    else:
        slot = get(session, YardSlot, slot_id)
        if slot.visit is not None and slot.visit.id != visit.id:
            raise DomainError("slot_taken", f"Slot {slot.label} is occupied")

    visit.slot = slot
    visit.status = VisitStatus.parked
    audit(session, "park", visit, slot.label)
    session.flush()
    return visit


def yard_map(session: Session) -> dict:
    """Zones with occupancy, plus vehicles on site that have no slot yet."""
    zones = list(session.scalars(select(YardZone).order_by(YardZone.code)))
    total = sum(len(z.slots) for z in zones)
    occupied = sum(1 for z in zones for s in z.slots if s.visit is not None)
    waiting = list(
        session.scalars(
            select(Visit)
            .where(Visit.status == VisitStatus.registered, Visit.slot_id.is_(None))
            .order_by(Visit.arrived_at)
        )
    )
    return {"zones": zones, "total": total, "occupied": occupied, "waiting": waiting}


# --- operations --------------------------------------------------------------


def _op_details(op: Operation) -> str:
    return f"#{op.id} {op.type.value}, {op.weight_kg} kg"


@dataclass
class OperationData:
    type: OperationType
    weight_kg: Decimal
    cargo_owner: str | None = None
    notes: str | None = None
    target_visit_id: int | None = None
    stock_lot_id: int | None = None


def plan_operation(session: Session, visit_id: int, data: OperationData) -> Operation:
    visit = get(session, Visit, visit_id)
    if visit.status not in ON_SITE:
        raise DomainError("bad_status", f"Visit {visit.id} is not on site")
    if data.weight_kg <= 0:
        raise DomainError("invalid_weight", "Weight must be positive")

    op = Operation(
        visit=visit,
        type=data.type,
        weight_kg=data.weight_kg,
        cargo_owner=data.cargo_owner,
        notes=data.notes,
    )
    session.add(op)

    if data.type == OperationType.direct_transfer:
        if data.target_visit_id is None:
            raise DomainError("target_required", "Direct transfer needs a receiving vehicle")
        if data.target_visit_id == visit.id:
            raise DomainError("same_vehicle", "Cannot transfer goods to the same vehicle")
        target = get(session, Visit, data.target_visit_id)
        if target.status not in ON_SITE:
            raise DomainError("bad_status", f"Receiving visit {target.id} is not on site")
        op.target_visit = target
    elif data.type == OperationType.warehouse_load:
        if data.stock_lot_id is None:
            raise DomainError("lot_required", "Warehouse load needs a stock lot")
        lot = get(session, StockLot, data.stock_lot_id)
        if lot.quantity_kg < data.weight_kg:
            raise DomainError("insufficient_stock", f"Lot {lot.id} has {lot.quantity_kg} kg")
        op.stock_lot = lot
    elif data.type == OperationType.warehouse_unload and not data.cargo_owner:
        raise DomainError("owner_required", "Warehouse unload needs a cargo owner")

    session.flush()
    audit(session, "plan_operation", visit, _op_details(op), op=op)
    return op


def start_operation(session: Session, operation_id: int) -> Operation:
    op = get(session, Operation, operation_id)
    if op.status != OperationStatus.planned:
        raise DomainError("bad_status", f"Operation is {op.status.value}")
    if op.visit.status != VisitStatus.parked:
        raise DomainError("not_parked", "Vehicle must be parked before the operation starts")
    op.status = OperationStatus.in_progress
    op.visit.status = VisitStatus.in_operation
    audit(session, "start_operation", op.visit, _op_details(op))
    session.flush()
    return op


def complete_operation(session: Session, operation_id: int) -> Operation:
    op = get(session, Operation, operation_id)
    if op.status != OperationStatus.in_progress:
        raise DomainError("bad_status", f"Operation is {op.status.value}")

    if op.type == OperationType.warehouse_unload:
        lot = StockLot(
            owner=op.cargo_owner or "",
            description=op.visit.cargo_description or f"From {op.visit.vehicle.plate_number}",
            quantity_kg=op.weight_kg,
        )
        session.add(lot)
        op.stock_lot = lot
    elif op.type == OperationType.warehouse_load:
        assert op.stock_lot is not None
        if op.stock_lot.quantity_kg < op.weight_kg:
            raise DomainError("insufficient_stock", f"Lot {op.stock_lot.id} is short")
        op.stock_lot.quantity_kg -= op.weight_kg

    op.status = OperationStatus.completed
    op.completed_at = utcnow()
    tonnes = (op.weight_kg / 1000).quantize(Decimal("0.001"))
    _add_charge(session, op.visit, op.type.value, tonnes, f"{op.type.value}, op #{op.id}")

    if not any(o.status == OperationStatus.in_progress for o in op.visit.operations):
        op.visit.status = VisitStatus.parked
    audit(session, "complete_operation", op.visit, _op_details(op), op=op)
    session.flush()
    return op


def cancel_operation(session: Session, operation_id: int) -> Operation:
    op = get(session, Operation, operation_id)
    if op.status not in OPEN_OPERATION:
        raise DomainError("bad_status", f"Operation is {op.status.value}")
    was_running = op.status == OperationStatus.in_progress
    op.status = OperationStatus.cancelled
    if was_running and not any(
        o.status == OperationStatus.in_progress for o in op.visit.operations
    ):
        op.visit.status = VisitStatus.parked
    audit(session, "cancel_operation", op.visit, _op_details(op))
    session.flush()
    return op


def set_customs_cleared(session: Session, operation_id: int, cleared: bool = True) -> Operation:
    """Customs can be done before or after the physical operation."""
    op = get(session, Operation, operation_id)
    if op.status == OperationStatus.cancelled:
        raise DomainError("bad_status", "Operation is cancelled")
    op.customs_cleared = cleared
    audit(
        session, "customs" if cleared else "customs_revoked", op.visit, _op_details(op), op=op
    )
    session.flush()
    return op


# --- weighbridge -------------------------------------------------------------


def weigh(session: Session, visit_id: int, gross_kg: Decimal, tare_kg: Decimal) -> WeighTicket:
    visit = get(session, Visit, visit_id)
    if visit.status not in ON_SITE:
        raise DomainError("bad_status", f"Visit {visit.id} is not on site")
    if gross_kg <= 0 or tare_kg < 0 or tare_kg > gross_kg:
        raise DomainError("invalid_weight", "Need gross > 0 and 0 <= tare <= gross")
    ticket = WeighTicket(visit=visit, gross_kg=gross_kg, tare_kg=tare_kg)
    session.add(ticket)
    _add_charge(session, visit, WEIGHBRIDGE_TARIFF, Decimal(1), "Weighbridge")
    audit(session, "weigh", visit, f"{gross_kg - tare_kg} kg")
    session.flush()
    return ticket


# --- billing -----------------------------------------------------------------


def _add_charge(
    session: Session, visit: Visit, tariff_code: str, quantity: Decimal, description: str
) -> Charge | None:
    tariff = session.get(Tariff, tariff_code)
    if tariff is None:  # no tariff configured means the service is free
        return None
    charge = Charge(
        visit=visit,
        tariff_code=tariff.code,
        description=description,
        quantity=quantity,
        unit_price=tariff.price,
        amount=_money(tariff.price * quantity),
    )
    session.add(charge)
    session.flush()
    return charge


def pay_visit(session: Session, visit_id: int) -> Visit:
    """Mark all open charges as paid. Payment gateways are out of scope for v0.1."""
    visit = get(session, Visit, visit_id)
    now = utcnow()
    audit(session, "pay", visit, f"{visit.total_due}")
    for charge in visit.charges:
        if not charge.paid:
            charge.paid = True
            charge.paid_at = now
    if visit.status == VisitStatus.awaiting_payment:
        visit.status = VisitStatus.cleared
    session.flush()
    return visit


# --- queries -----------------------------------------------------------------


def list_visits(
    session: Session,
    *,
    on_site_only: bool = False,
    status: VisitStatus | None = None,
    plate: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[Visit]:
    """Newest first. `status` limits the results; `plate` matches part of the plate."""
    stmt = select(Visit).order_by(Visit.id.desc())
    if on_site_only:
        stmt = stmt.where(Visit.status != VisitStatus.exited)
    if status is not None:
        stmt = stmt.where(Visit.status == status)
    plate = (plate or "").strip().upper()
    if plate:
        # plates are stored upper-case; autoescape keeps % and _ literal
        stmt = stmt.join(Visit.vehicle).where(Vehicle.plate_number.contains(plate, autoescape=True))
    if limit is not None:
        # The history table renders these for each row. Fetch them per page, not per truck.
        stmt = stmt.limit(limit).options(selectinload(Visit.vehicle), selectinload(Visit.driver))
    if offset:
        stmt = stmt.offset(offset)
    return list(session.scalars(stmt))


CSV_COLUMNS = [
    "id",
    "plate",
    "country",
    "driver",
    "status",
    "slot",
    "arrived_at",
    "exited_at",
    "total charged",
    "total paid",
]


# Leading characters a spreadsheet would read as the start of a formula
# (OWASP "CSV injection"). Gate staff type values like driver names by
# hand, so exported cells starting with one of these get a leading single
# quote, which keeps the value literal when the file is opened.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    if value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def export_visits_csv(
    session: Session,
    *,
    arrived_from: datetime | None = None,
    arrived_to: datetime | None = None,
) -> str:
    """One CSV row per visit, for managers and accountants working in Excel.

    Filters are on `arrived_at`. SQLite stores datetimes as naive UTC, so
    aware inputs are converted to naive UTC before comparing. A date-only
    `arrived_to` (midnight) means the whole of that day, so it is treated
    as an exclusive bound at the next midnight. The text starts with a
    UTF-8 BOM so Excel reads Cyrillic names instead of mojibake.
    """
    stmt = select(Visit).order_by(Visit.id)
    if arrived_from is not None:
        stmt = stmt.where(Visit.arrived_at >= as_utc(arrived_from).replace(tzinfo=None))
    if arrived_to is not None:
        bound = as_utc(arrived_to).replace(tzinfo=None)
        if bound.time() == time.min:
            stmt = stmt.where(Visit.arrived_at < bound + timedelta(days=1))
        else:
            stmt = stmt.where(Visit.arrived_at <= bound)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for visit in session.scalars(stmt):
        charged = sum((c.amount for c in visit.charges), Decimal("0.00"))
        paid = sum((c.amount for c in visit.charges if c.paid), Decimal("0.00"))
        writer.writerow(
            [
                visit.id,
                _csv_safe(visit.vehicle.plate_number),
                _csv_safe(visit.vehicle.country or ""),
                _csv_safe(visit.driver.full_name),
                _csv_safe(visit.status.value),
                _csv_safe(visit.slot.label if visit.slot else ""),
                as_utc(visit.arrived_at).isoformat(),
                as_utc(visit.exited_at).isoformat() if visit.exited_at else "",
                f"{charged:.2f}",
                f"{paid:.2f}",
            ]
        )
    return "\ufeff" + out.getvalue()


STOCK_CSV_COLUMNS = [
    "id",
    "owner",
    "description",
    "quantity_kg",
    "received_at",
]


def stock_totals_by_owner(session: Session) -> tuple[list[tuple[str, Decimal]], Decimal]:
    """Return kilograms in stock per cargo owner and their grand total."""
    rows = session.execute(
        select(StockLot.owner, func.sum(StockLot.quantity_kg))
        .where(StockLot.quantity_kg > 0)
        .group_by(StockLot.owner)
        .order_by(StockLot.owner)
    ).all()
    totals = [(owner, quantity) for owner, quantity in rows]
    return totals, sum((quantity for _, quantity in totals), Decimal("0.00"))


def export_stock_csv(session: Session) -> str:
    """One CSV row per lot still in the warehouse, for stocktaking in Excel.

    The same lots as `GET /api/v1/stock`: anything with a positive quantity,
    oldest lot first. Text columns go through `_csv_safe()`, and the text
    starts with a UTF-8 BOM so Excel reads Cyrillic names instead of mojibake.
    """
    stmt = select(StockLot).where(StockLot.quantity_kg > 0).order_by(StockLot.id)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(STOCK_CSV_COLUMNS)
    for lot in session.scalars(stmt):
        writer.writerow(
            [
                lot.id,
                _csv_safe(lot.owner),
                _csv_safe(lot.description),
                f"{lot.quantity_kg:.2f}",
                as_utc(lot.created_at).isoformat(),
            ]
        )
    return "\ufeff" + out.getvalue()


def dashboard_counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(Visit.status, func.count()).group_by(Visit.status)).all()
    counts = {status.value: 0 for status in VisitStatus}
    counts.update({status.value: n for status, n in rows})
    counts["free_slots"] = len(free_slots(session))
    return counts
