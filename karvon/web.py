"""Server-rendered web UI. Plain HTML forms, no frontend build step."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from karvon import auth, documents, reports, scale, services
from karvon.db import get_session
from karvon.i18n import languages, translator
from karvon.models import (
    Operation,
    OperationType,
    Role,
    StockLot,
    User,
    Visit,
    VisitStatus,
    YardSlot,
    as_utc,
    utcnow,
)

DB = Annotated[Session, Depends(get_session)]

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def web_user(request: Request, db: DB) -> User:
    user = auth.request_user(request, db)
    if user is None:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise auth.LoginRequired(target)
    return user


CurrentUser = Annotated[User, Depends(web_user)]

# `router` holds public pages (login, language); `pages` needs a logged-in user.
router = APIRouter(include_in_schema=False)
pages = APIRouter(include_in_schema=False, dependencies=[Depends(web_user)])


def _lang(request: Request) -> str:
    lang = (
        request.query_params.get("lang")
        or request.cookies.get("lang")
        or request.app.state.settings.default_language
    )
    return lang if lang in languages() else "en"


def _domain_message(request: Request, error: services.DomainError) -> str:
    """Translate a business error if it has a fixed message."""
    key = f"error.{error.code}"
    message = translator(_lang(request))(key)
    return error.message if message == key else message


def render(request: Request, name: str, **context) -> HTMLResponse:
    settings = request.app.state.settings
    user = getattr(request.state, "user", None)
    t = translator(_lang(request))
    return templates.TemplateResponse(
        request,
        name,
        {
            "user": user,
            "public_demo": settings.public_demo,
            "can": lambda permission: auth.can(user, permission),
            "t": t,
            "lang": _lang(request),
            "languages": languages(),
            "terminal_name": settings.terminal_name,
            "currency": settings.currency,
            "timezone": settings.timezone,
            "local": lambda value, fmt="%Y-%m-%d %H:%M": (
                as_utc(value).astimezone(settings.tz).strftime(fmt)
            ),
            "on_site": lambda visit: _on_site(visit, t),
            "error": request.query_params.get("error"),
            **context,
        },
    )


def _on_site(visit, t) -> tuple[str, bool]:
    """Time on site as a translated label, and whether it is a long stay."""
    delta = services.time_on_site(visit)
    label = services.format_duration(
        delta, t("duration.days"), t("duration.hours"), t("duration.minutes")
    )
    return label, delta >= services.LONG_STAY


def back_to(url: str, error: str | None = None) -> RedirectResponse:
    if error:
        url = f"{url}{'&' if '?' in url else '?'}error={quote(error)}"
    return RedirectResponse(url, status_code=303)


def _check(request: Request, user: User, permission: str) -> None:
    """Like auth.check, but with a message in the user's language."""
    if not auth.can(user, permission):
        raise services.DomainError("forbidden", translator(_lang(request))("auth.forbidden"))


def _not_in_demo(request: Request) -> None:
    """In the public demo everyone shares the demo logins, so nobody may change them."""
    if request.app.state.settings.public_demo:
        raise services.DomainError("demo", translator(_lang(request))("demo.users_locked"))


def _decimal(value: str) -> Decimal:
    try:
        return Decimal(value.replace(",", ".").strip())
    except InvalidOperation as exc:
        raise services.DomainError("invalid_number", f"Not a number: {value!r}") from exc


def _opt(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


# --- pages -------------------------------------------------------------------


@pages.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: DB, q: str = "", status: str = ""):
    try:
        visit_status = VisitStatus(status) if status else None
    except ValueError:
        visit_status = None
    return render(
        request,
        "dashboard.html",
        counts=services.dashboard_counts(db),
        visits=services.list_visits(db, on_site_only=True, status=visit_status, plate=q),
        q=q.strip(),
        status=visit_status.value if visit_status else "",
    )


VISITS_PER_PAGE = 50


@pages.get("/visits", response_class=HTMLResponse)
def visit_history(
    request: Request, db: DB, q: str = "", page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1
):
    # One extra row distinguishes a full final page from one with another page.
    visits = services.list_visits(
        db, plate=q, offset=(page - 1) * VISITS_PER_PAGE, limit=VISITS_PER_PAGE + 1
    )
    return render(
        request,
        "visits.html",
        visits=visits[:VISITS_PER_PAGE],
        page=page,
        has_next=len(visits) > VISITS_PER_PAGE,
        q=q.strip(),
    )


@pages.get("/gate", response_class=HTMLResponse)
def gate_form(request: Request):
    return render(request, "gate.html")


@pages.post("/gate")
def gate_submit(
    request: Request,
    user: CurrentUser,
    db: DB,
    plate_number: Annotated[str, Form()],
    driver_name: Annotated[str, Form()],
    driver_passport: Annotated[str, Form()],
    trailer_number: Annotated[str | None, Form()] = None,
    country: Annotated[str | None, Form()] = None,
    driver_phone: Annotated[str | None, Form()] = None,
    tir_carnet_number: Annotated[str | None, Form()] = None,
    cmr_number: Annotated[str | None, Form()] = None,
    cargo_description: Annotated[str | None, Form()] = None,
    sender: Annotated[str | None, Form()] = None,
    consignee: Annotated[str | None, Form()] = None,
    loading_place: Annotated[str | None, Form()] = None,
    delivery_place: Annotated[str | None, Form()] = None,
):
    data = services.GateInData(
        plate_number=plate_number,
        driver_name=driver_name,
        driver_passport=driver_passport,
        trailer_number=_opt(trailer_number),
        country=_opt(country),
        driver_phone=_opt(driver_phone),
        tir_carnet_number=_opt(tir_carnet_number),
        cmr_number=_opt(cmr_number),
        cargo_description=_opt(cargo_description),
        sender=_opt(sender),
        consignee=_opt(consignee),
        loading_place=_opt(loading_place),
        delivery_place=_opt(delivery_place),
    )
    try:
        _check(request, user, "gate")
        visit = services.gate_in(db, data)
    except services.DomainError as e:
        db.rollback()
        return back_to("/gate", _domain_message(request, e))
    return back_to(f"/visits/{visit.id}")


@pages.get("/visits/{visit_id}", response_class=HTMLResponse)
def visit_page(request: Request, visit_id: int, db: DB):
    visit = services.get(db, Visit, visit_id)
    others = [v for v in services.list_visits(db, on_site_only=True) if v.id != visit.id]
    return render(
        request,
        "visit.html",
        visit=visit,
        free_slots=services.free_slots(db),
        other_visits=[v for v in others if v.status != VisitStatus.awaiting_payment],
        lots=list(db.scalars(select(StockLot).where(StockLot.quantity_kg > 0))),
        operation_types=list(OperationType),
        parking_days=services.parking_days(visit),
        scale_enabled=bool(request.app.state.settings.scale_url),
        # Filled in by "Read from scale" (see read_scale below).
        weigh_values={k: request.query_params.get(k, "") for k in ("gross_kg", "tare_kg")},
    )


@pages.get("/visits/{visit_id}/pass", response_class=HTMLResponse)
def exit_pass(request: Request, visit_id: int, db: DB):
    """Printable slip the gate guard keeps when the truck leaves."""
    visit = services.get(db, Visit, visit_id)
    if visit.status not in (VisitStatus.cleared, VisitStatus.exited):
        t = translator(_lang(request))
        return back_to(f"/visits/{visit_id}", t("pass.not_cleared"))
    return render(
        request,
        "pass.html",
        visit=visit,
        total_paid=sum((c.amount for c in visit.charges if c.paid), Decimal("0.00")),
        issued_at=utcnow(),
    )


def pdf_response(content: bytes, filename: str) -> Response:
    """Shown in the browser's PDF viewer, saved under a meaningful name."""
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


def pdf_name(visit: Visit, kind: str) -> str:
    plate = "".join(c for c in visit.vehicle.plate_number if c.isalnum() or c == "-")
    return f"{kind}-{visit.id}-{plate}.pdf"


@pages.get("/visits/{visit_id}/cmr.pdf")
def cmr_document(request: Request, visit_id: int, db: DB):
    visit = services.get(db, Visit, visit_id)
    return pdf_response(
        documents.cmr_pdf(visit, request.app.state.settings), pdf_name(visit, "cmr")
    )


@pages.get("/visits/{visit_id}/invoice.pdf")
def invoice_document(request: Request, visit_id: int, db: DB):
    visit = services.get(db, Visit, visit_id)
    t = translator(_lang(request))
    if not visit.charges:
        return back_to(f"/visits/{visit_id}", t("doc.no_charges"))
    return pdf_response(
        documents.invoice_pdf(visit, request.app.state.settings, t), pdf_name(visit, "invoice")
    )


@pages.get("/yard", response_class=HTMLResponse)
def yard_page(request: Request, db: DB, slot: int | None = None, q: str = ""):
    yard = services.yard_map(db)
    selected = db.get(YardSlot, slot) if slot else None
    if selected is not None and selected.visit is not None:
        selected = None  # only free slots can be picked
    movable = []
    if selected is not None:
        movable = yard["waiting"] + [
            v for v in services.list_visits(db, on_site_only=True) if v.status == VisitStatus.parked
        ]
    return render(
        request,
        "yard.html",
        **yard,
        days={
            v.id: services.parking_days(v)
            for z in yard["zones"]
            for s in z.slots
            if (v := s.visit) is not None
        },
        selected=selected,
        movable=movable,
        q=q.strip().upper(),
    )


@pages.post("/yard/park")
def yard_park(
    request: Request,
    user: CurrentUser,
    db: DB,
    visit_id: Annotated[int, Form()],
    slot_id: Annotated[int, Form()],
):
    try:
        _check(request, user, "park")
        services.park(db, visit_id, slot_id)
    except services.DomainError as e:
        db.rollback()
        return back_to(f"/yard?slot={slot_id}", _domain_message(request, e))
    return back_to("/yard")


@pages.get("/stock", response_class=HTMLResponse)
def stock_page(request: Request, db: DB):
    lots = list(db.scalars(select(StockLot).where(StockLot.quantity_kg > 0)))
    totals, total_kg = services.stock_totals_by_owner(db)
    return render(request, "stock.html", lots=lots, totals=totals, total_kg=total_kg)


@pages.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, user: CurrentUser, db: DB, start: str = "", end: str = ""):
    t = translator(_lang(request))
    tz = request.app.state.settings.tz
    if not auth.can(user, "reports"):
        return back_to("/", t("auth.forbidden"))
    error = None
    try:
        first, last = reports.period(_date(start), _date(end), reports.today(tz))
    except services.DomainError as e:
        error = _domain_message(request, e)
        first, last = reports.period(None, None, reports.today(tz))
    return render(
        request, "reports.html", report=reports.build(db, first, last, tz), error=error or None
    )


def _date(value: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise services.DomainError("invalid_date", f"Not a date: {value!r}") from exc


@router.get("/lang/{code}")
def set_language(request: Request, code: str):
    target = request.headers.get("referer") or "/"
    response = RedirectResponse(target, status_code=303)
    if code in languages():
        response.set_cookie("lang", code, max_age=365 * 86400, samesite="lax")
    return response


# --- visit actions -----------------------------------------------------------

VISIT_ACTIONS = {
    "park": "park",
    "weigh": "weigh",
    "operation": "plan_operation",
    "request-exit": "gate",
    "pay": "pay",
    "gate-out": "gate",
    "documents": "gate",
}

OPERATION_ACTIONS = {
    "start": (services.start_operation, "run_operation"),
    "complete": (services.complete_operation, "run_operation"),
    "cancel": (services.cancel_operation, "cancel_operation"),
    "customs": (services.set_customs_cleared, "customs"),
}


@pages.post("/visits/{visit_id}/action/{action}")
def visit_action(
    request: Request,
    user: CurrentUser,
    visit_id: int,
    action: str,
    db: DB,
    slot_id: Annotated[str | None, Form()] = None,
    gross_kg: Annotated[str | None, Form()] = None,
    tare_kg: Annotated[str | None, Form()] = None,
    type: Annotated[str | None, Form()] = None,
    weight_kg: Annotated[str | None, Form()] = None,
    cargo_owner: Annotated[str | None, Form()] = None,
    target_visit_id: Annotated[str | None, Form()] = None,
    stock_lot_id: Annotated[str | None, Form()] = None,
    notes: Annotated[str | None, Form()] = None,
    cmr_number: Annotated[str | None, Form()] = None,
    tir_carnet_number: Annotated[str | None, Form()] = None,
    cargo_description: Annotated[str | None, Form()] = None,
    sender: Annotated[str | None, Form()] = None,
    consignee: Annotated[str | None, Form()] = None,
    loading_place: Annotated[str | None, Form()] = None,
    delivery_place: Annotated[str | None, Form()] = None,
):
    url = f"/visits/{visit_id}"
    permission = VISIT_ACTIONS.get(action)
    if permission is None:
        return back_to(url, f"Unknown action {action}")
    try:
        _check(request, user, permission)
        match action:
            case "park":
                services.park(db, visit_id, int(slot_id) if _opt(slot_id) else None)
            case "weigh":
                services.weigh(db, visit_id, _decimal(gross_kg or ""), _decimal(tare_kg or "0"))
            case "operation":
                services.plan_operation(
                    db,
                    visit_id,
                    services.OperationData(
                        type=OperationType(type),
                        weight_kg=_decimal(weight_kg or ""),
                        cargo_owner=_opt(cargo_owner),
                        notes=_opt(notes),
                        target_visit_id=int(target_visit_id) if _opt(target_visit_id) else None,
                        stock_lot_id=int(stock_lot_id) if _opt(stock_lot_id) else None,
                    ),
                )
            case "request-exit":
                services.request_exit(db, visit_id)
            case "pay":
                services.pay_visit(db, visit_id)
            case "gate-out":
                services.gate_out(db, visit_id)
            case "documents":
                services.update_documents(
                    db,
                    visit_id,
                    {
                        "cmr_number": cmr_number,
                        "tir_carnet_number": tir_carnet_number,
                        "cargo_description": cargo_description,
                        "sender": sender,
                        "consignee": consignee,
                        "loading_place": loading_place,
                        "delivery_place": delivery_place,
                    },
                )
    except (services.DomainError, ValueError) as e:
        db.rollback()
        message = _domain_message(request, e) if isinstance(e, services.DomainError) else str(e)
        return back_to(url, message)
    return back_to(url)


@pages.post("/visits/{visit_id}/scale/{field}")
def read_scale(
    request: Request,
    user: CurrentUser,
    visit_id: int,
    field: str,
    gross_kg: Annotated[str | None, Form()] = None,
    tare_kg: Annotated[str | None, Form()] = None,
):
    """Put the weight on the weighbridge into the gross or tare box of the weigh form.

    Works without JavaScript: the form comes back with the boxes filled in, and the
    operator still checks them and presses "Record weight".
    """
    url = f"/visits/{visit_id}"
    values = {"gross_kg": _opt(gross_kg) or "", "tare_kg": _opt(tare_kg) or ""}
    if field not in values:
        return back_to(url, f"Unknown field {field}")
    t = translator(_lang(request))
    try:
        _check(request, user, "weigh")
        reading = scale.read_configured(request.app.state.settings, field.removesuffix("_kg"))
    except services.DomainError as e:
        key = f"scale.{e.code.removeprefix('scale_')}"
        message = t(key)
        return back_to(
            f"{url}?{urlencode(values)}", message if message != key else _domain_message(request, e)
        )
    values[field] = str(reading.weight_kg)
    return RedirectResponse(f"{url}?{urlencode(values)}#weigh", status_code=303)


@pages.post("/operations/{operation_id}/action/{action}")
def operation_action(request: Request, user: CurrentUser, operation_id: int, action: str, db: DB):
    op = services.get(db, Operation, operation_id)
    url = f"/visits/{op.visit_id}"
    if action not in OPERATION_ACTIONS:
        return back_to(url, f"Unknown action {action}")
    handler, permission = OPERATION_ACTIONS[action]
    try:
        _check(request, user, permission)
        handler(db, operation_id)
    except services.DomainError as e:
        db.rollback()
        return back_to(url, _domain_message(request, e))
    return back_to(url)


# --- login -------------------------------------------------------------------


def _demo(request: Request, db: Session) -> bool:
    """Show the demo logins only while they really work."""
    if not request.app.state.settings.seed_demo:
        return False
    admin = db.scalar(select(User).where(User.username == "admin"))
    return admin is not None and auth.verify_password("admin", admin.password_hash)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, db: DB, next: str = "/"):
    return render(request, "login.html", next=auth.safe_next(next), demo=_demo(request, db))


@router.post("/login")
def login_submit(
    request: Request,
    db: DB,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
):
    user = auth.authenticate(db, username, password)
    if user is None:
        t = translator(_lang(request))
        return render(
            request,
            "login.html",
            next=auth.safe_next(next),
            username=username,
            demo=_demo(request, db),
            error=t("auth.bad_login"),
        )
    token = auth.start_session(db, user)
    response = RedirectResponse(auth.safe_next(next), status_code=303)
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=int(auth.SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/logout")
def logout(request: Request, db: DB):
    if token := request.cookies.get(auth.SESSION_COOKIE):
        auth.end_session(db, token)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


# --- users (admin) -----------------------------------------------------------


@pages.get("/users", response_class=HTMLResponse)
def users_page(request: Request, user: CurrentUser, db: DB):
    if not auth.can(user, "manage_users"):
        return back_to("/", translator(_lang(request))("auth.forbidden"))
    users = list(db.scalars(select(User).order_by(User.username)))
    return render(request, "users.html", users=users, roles=list(Role))


@pages.post("/users")
def users_create(
    request: Request,
    user: CurrentUser,
    db: DB,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    role: Annotated[str, Form()],
    full_name: Annotated[str | None, Form()] = None,
):
    try:
        _check(request, user, "manage_users")
        _not_in_demo(request)
        auth.create_user(db, username, password, Role(role), _opt(full_name))
    except (services.DomainError, ValueError) as e:
        db.rollback()
        message = _domain_message(request, e) if isinstance(e, services.DomainError) else str(e)
        return back_to("/users", message)
    return back_to("/users")


@pages.post("/users/{user_id}/{action}")
def users_action(
    request: Request,
    user: CurrentUser,
    user_id: int,
    action: str,
    db: DB,
    password: Annotated[str | None, Form()] = None,
):
    try:
        _check(request, user, "manage_users")
        _not_in_demo(request)
        target = services.get(db, User, user_id)
        match action:
            case "deactivate":
                if target.id == user.id:
                    raise services.DomainError("self", "You cannot deactivate yourself")
                auth.set_active(db, target, False)
            case "activate":
                auth.set_active(db, target, True)
            case "password":
                auth.set_password(db, target, password or "")
            case _:
                return back_to("/users", f"Unknown action {action}")
    except services.DomainError as e:
        db.rollback()
        return back_to("/users", _domain_message(request, e))
    return back_to("/users")


router.include_router(pages)
