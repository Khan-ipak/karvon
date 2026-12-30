"""Smoke tests for the HTML UI, in every bundled language."""

import json
from pathlib import Path

import pytest

from karvon.i18n import languages

PAGES = [
    "/", "/gate", "/yard", "/stock", "/reports", "/visits", "/visits/1", "/visits/2", "/visits/3",
]


@pytest.mark.parametrize("lang", sorted(languages()))
def test_pages_render(demo_client, lang):
    demo_client.cookies.set("lang", lang)
    for page in PAGES:
        r = demo_client.get(page)
        assert r.status_code == 200, (page, r.text[:500])
        assert "Karvon" in r.text


def test_translations_have_same_keys():
    d = Path(__file__).parents[1] / "karvon" / "i18n"
    en = set(json.loads((d / "en.json").read_text()))
    for path in d.glob("*.json"):
        assert set(json.loads(path.read_text())) == en, path.name


def test_gate_form_flow(client):
    r = client.post(
        "/gate",
        data={"plate_number": "01Z999ZZ", "driver_name": "Ali", "driver_passport": "AB1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    url = r.headers["location"]
    page = client.get(url)
    assert "01Z999ZZ" in page.text

    r = client.post(f"{url}/action/park", follow_redirects=False)
    assert r.headers["location"] == url
    assert "A-01" in client.get(url).text

    # errors come back as a message, not a 500
    r = client.post(f"{url}/action/weigh", data={"gross_kg": "abc", "tare_kg": "1"})
    assert r.status_code == 200 and "Not a number" in r.text


def test_language_from_query(demo_client):
    assert "Обзор терминала" in demo_client.get("/?lang=ru").text
    assert "Terminal overview" in demo_client.get("/?lang=xx").text


def test_charges_are_translated(demo_client):
    # demo visit 2 is unloading 18 t into the warehouse; completing it adds a charge
    demo_client.post("/api/v1/operations/1/complete")
    page = demo_client.get("/visits/2?lang=ru").text
    assert "Выгрузка на склад" in page
    assert "warehouse_unload, op #1" not in page


def test_custom_tariff_falls_back_to_description(demo_client):
    from decimal import Decimal

    from karvon.models import Charge, Tariff, TariffUnit

    with demo_client.app.state.sessionmaker() as s, s.begin():
        s.add(Tariff(code="reefer_power", name="Reefer power", unit=TariffUnit.day, price=1))
        s.add(
            Charge(
                visit_id=2,
                tariff_code="reefer_power",
                description="Reefer power supply",
                quantity=Decimal(1),
                unit_price=Decimal(1),
                amount=Decimal(1),
            )
        )
    page = demo_client.get("/visits/2?lang=ru").text
    assert "Reefer power supply" in page
    assert "tariff.reefer_power" not in page


def test_dashboard_search(demo_client):
    page = demo_client.get("/?q=kbl&lang=en").text
    assert "KBL-4521" in page and "LHR-8830" not in page
    page = demo_client.get("/?q=nothing&lang=en").text
    assert "No vehicles on site match" in page


def test_dashboard_status_filter(demo_client):
    page = demo_client.get("/?status=parked&lang=en").text
    assert "Filtered by" in page
    assert "Show all" in page
    assert 'href="/?status=parked"' in page
    assert 'name="status" value="parked"' in page
    assert "LHR-8830" in page and "30B456CD" in page
    assert "01A777AA" not in page and "KBL-4521" not in page


def test_dashboard_status_filter_with_search(demo_client):
    page = demo_client.get("/?status=parked&q=LHR&lang=en").text
    assert "Filtered by" in page
    assert "LHR-8830" in page
    assert "30B456CD" not in page
    assert 'name="status" value="parked"' in page


def test_dashboard_unknown_status_shows_all_on_site(demo_client):
    page = demo_client.get("/?status=not-a-status&lang=en").text
    assert "Filtered by" not in page
    for plate in ("01A777AA", "KBL-4521", "LHR-8830", "30B456CD"):
        assert plate in page


def test_stock_summary_by_owner(client):
    from decimal import Decimal

    from karvon.models import StockLot

    with client.app.state.sessionmaker() as s, s.begin():
        s.add_all(
            [
                StockLot(owner="Alpha Trans", description="a", quantity_kg=Decimal("120.50")),
                StockLot(owner="Beta Logistics", description="b", quantity_kg=Decimal("80.25")),
                StockLot(owner="Alpha Trans", description="c", quantity_kg=Decimal("19.75")),
                StockLot(owner="Empty Owner", description="d", quantity_kg=Decimal("0")),
            ]
        )

    page = client.get("/stock?lang=en").text
    assert "Stock by owner" in page
    assert "Alpha Trans" in page and "Beta Logistics" in page
    assert "Empty Owner" not in page
    assert "140.25" in page  # 120.50 + 19.75
    assert "220.50" in page  # grand total


def test_exit_pass(client):
    r = client.post(
        "/api/v1/visits",
        json={"plate_number": "QTA-7714", "driver_name": "Bilal", "driver_passport": "PK1"},
    )
    vid = r.json()["id"]

    # not cleared yet: back to the visit with a message
    r = client.get(f"/visits/{vid}/pass?lang=en", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/visits/{vid}?error=")
    assert "/pass" not in client.get(f"/visits/{vid}").text

    client.post(f"/api/v1/visits/{vid}/request-exit")
    client.post(f"/api/v1/visits/{vid}/pay")
    page = client.get(f"/visits/{vid}/pass?lang=ru").text
    assert "Пропуск на выезд" in page and "QTA-7714" in page
    assert "15.00 USD" in page  # one day of parking, paid
    assert f"/visits/{vid}/pass" in client.get(f"/visits/{vid}").text

    client.post(f"/api/v1/visits/{vid}/gate-out")
    assert client.get(f"/visits/{vid}/pass").status_code == 200


@pytest.mark.parametrize(
    ("lang", "message"),
    [
        ("en", "Plate number is required"),
        ("ru", "Укажите госномер автомобиля."),
        ("tr", "Plaka numarası zorunludur."),
        ("uz", "Transport vositasining davlat raqamini kiriting."),
    ],
)
def test_gate_domain_error_uses_selected_language(client, lang, message):
    client.cookies.set("lang", lang)
    response = client.post(
        "/gate",
        data={"plate_number": " ", "driver_name": "Test Driver", "driver_passport": "TEST1"},
    )

    assert response.status_code == 200
    assert message in response.text
    if lang != "en":
        assert "Plate number is required" not in response.text


def test_domain_error_without_translation_keeps_original_message(client):
    response = client.get("/reports?lang=ru&start=not-a-date")

    assert response.status_code == 200
    assert "Not a date:" in response.text
    assert "not-a-date" in response.text


def test_domain_error_translation_does_not_change_api(client):
    client.cookies.set("lang", "ru")
    response = client.post(
        "/api/v1/visits",
        json={"plate_number": " ", "driver_name": "Test Driver", "driver_passport": "TEST1"},
    )

    assert response.status_code == 409
    assert response.json() == {"code": "invalid_plate", "message": "Plate number is required"}


def test_top_bar_menu(demo_client, anon_client):
    """Phones get a "Menu" toggle for the links; the login page keeps its language links."""
    page = demo_client.get("/?lang=ru").text
    assert 'id="menu-toggle"' in page and "☰ Меню" in page
    nav = page.split("<nav", 1)[1].split("</nav>", 1)[0]
    assert 'href="/visits"' in nav and 'href="/lang/uz"' in nav

    login = anon_client.get("/login").text
    assert 'id="menu-toggle"' not in login
    assert 'href="/lang/ru"' in login
