# Changelog

All notable changes to Karvon. Dates are UTC.

## [Unreleased]

### Added

- **Dashboard status filter** (#49). Each status counter links to the on-site list
  for that status, combining with plate search; an unknown status shows all on-site
  vehicles.

## [0.7.0] - 2026-12-30

### Added

- **Stock by owner** (#21, #59), by @FGCGDroid. The warehouse page sums the
  kilograms still in stock per cargo owner, with a grand total, above the lot table.
- **Telegram notifications.** With `KARVON_TELEGRAM_TOKEN` and
  `KARVON_TELEGRAM_CHATS` (`role:chat_id` pairs), Karvon tells customs, the yard,
  the warehouse, the accountant and the gate operator in their own chats when a
  truck needs them: arrival, operation planned, customs cleared, operation done,
  payment due, paid. Messages are sent after the action is saved, from a
  background thread, so Telegram being slow or down never affects the terminal.
  `python -m karvon.notify chats` lists chat ids, `python -m karvon.notify test`
  sends a test message (send `/start@your_bot` in a group first, so the bot sees it).
  In English, Russian, Uzbek or Turkish
  (`KARVON_TELEGRAM_LANGUAGE`); `KARVON_BASE_URL` adds a link to the visit.
  Tried end to end with a real bot and group (#58, #60).

### Upgrading

No database or API changes. Telegram is off until `KARVON_TELEGRAM_TOKEN` is set.

## [0.6.0] - 2026-12-29

### Added

- **Visit history** (#51, #55), by @GodBoii. A "Visit history" page lists every
  visit, newest first, 50 per page, with search by plate number. Before, a truck
  that had left could only be found by its visit number.
- **Warehouse stock as CSV** (#50, #53), by @mir-ashiq. `GET /api/v1/stock.csv`
  and a "Download CSV" link on the warehouse page export the current lots (id,
  owner, description, quantity in kg, date received) with the same
  formula-injection escaping as the visits export.
- **Error messages in the user's language** (#48, #54), by @GodBoii. Nine common
  business-rule errors in the web UI are translated into all four languages.
  The API still answers in English.

### Fixed

- The top bar fits on narrow screens. Links wrap on tablets and fold behind a
  **Menu** button on phones (no JavaScript). Before, pages scrolled sideways
  below about 900 px (#56).

### Upgrading

No database changes and no API changes; existing endpoints behave as before.

## [0.5.0] - 2026-11-30

### Added

- **Turkish interface** (#1, #45), by @vefadik93-stack.

### Changed

- The country code at the gate must be two Latin letters (#22, #46), by
  @vefadik93-stack. Lower case is accepted and blank is still allowed; anything
  else is refused with 409 `invalid_country`. Before, the first two characters of
  any text were kept.

### Upgrading

No database changes. API clients that send a malformed `country` (such as `U1`)
now get an error, and codes longer than two characters get 409 instead of 422.

## [0.4.0] - 2026-11-26

### Added

- **Weighbridge connection** (#11). Set `KARVON_SCALE_URL` (`tcp://host:port`,
  `serial:///dev/ttyUSB0?baud=9600` or `simulator`) and the weigh form gets
  "Read from scale" buttons that fill in a stable gross or tare weight. Parses common
  indicator formats (`ST,GS,...`, Mettler Toledo SICS, plain numbers);
  `KARVON_SCALE_PATTERN` for anything else. `GET /api/v1/scale`, and
  `python -m karvon.scale URL --raw` to check an indicator. Serial ports need the
  new `scale` extra (`pip install "karvon[scale]"`); the Docker image has it.
- The public demo and `docker compose` use the simulated scale.

## [0.3.0] - 2026-11-25

### Added

- **CMR consignment note and invoice as PDF** (#12). The CMR has the standard
  boxes 1–25 in English and Russian and is filled from the visit, including the
  gross weight from the weigh ticket; the invoice is in the user's language.
  Buttons on the visit page; `GET /api/v1/visits/{id}/cmr.pdf` and `/invoice.pdf`.
- Shipping details on visits: sender, consignee, places of loading and delivery.
  Enter them at the gate, on the visit page or with `PATCH /api/v1/visits/{id}/documents`.
- `KARVON_TERMINAL_ADDRESS`, printed on invoices.

### Upgrading

A migration adds four nullable columns to `visits`; it runs on startup.
New dependency: `fpdf2` (pure Python).

## [0.2.1] - 2026-11-24

### Added

- `KARVON_TIMEZONE`: the terminal's time zone. The UI shows local times and
  reports count days in it; the API and CSV stay in UTC.
- Public demo mode (`KARVON_PUBLIC_DEMO`) and a Render blueprint with a
  "Deploy to Render" button.
- Russian README.
- Dashboard column "On site": how long each truck has been at the terminal,
  highlighted after 48 hours (#19, based on work by @RiccardoBifulco).

### Fixed

- Plain `docker run` without PostgreSQL failed to write the SQLite file.
- Login cookie is marked `Secure` behind an HTTPS reverse proxy.

## [0.2.0] - 2026-11-23

### Added

- **Users, roles and an audit log** (#10). Every action needs a login; roles
  `operator`, `yard`, `customs`, `warehouse`, `accountant` and `admin` each do
  their own part of the process. Every visit shows who did what and when.
  The API accepts the session cookie or HTTP Basic auth. Admins manage users
  in the UI or with `python -m karvon.users`.
- **Reports**: arrivals and departures per day, time on site, completed
  operations in tonnes, charges by service (`/reports`, `GET /api/v1/reports`).
- **Yard map**: slots coloured by status with plate and days on site,
  occupancy per zone, click a free slot to park or move a truck.
- **CSV export** of visits with date filters (#8), by @AsuraGhost.
- Printable **exit pass** for cleared visits.
- **Search** on-site vehicles by plate number.
- Translated tariff names in visit charges.
- **Database migrations** with Alembic, applied on startup.
- Demo data: one user per role and trucks that already came and left.

### Changed

- Docker image and CI on Python 3.15; CI also tests 3.12 to 3.14.

### Upgrading from 0.1.0

Back up the database, then start 0.2.0: migrations run automatically and your
data is kept. **0.2.0 requires a login.** An existing database gets no demo
users, so create the first admin:

```bash
KARVON_ADMIN_PASSWORD='a long password' docker compose up    # or
python -m karvon.users create admin --role admin
```

Set `KARVON_SEED_DEMO=0` on a real terminal.

## [0.1.0] - 2026-11-20

First public release: gate in/out, yard, direct transfer and warehouse
operations, stock, customs flag, weighbridge, tariffs and billing, EN/RU/UZ UI,
REST API.

[Unreleased]: https://github.com/Khan-ipak/karvon/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/Khan-ipak/karvon/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Khan-ipak/karvon/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Khan-ipak/karvon/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Khan-ipak/karvon/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Khan-ipak/karvon/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Khan-ipak/karvon/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Khan-ipak/karvon/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Khan-ipak/karvon/releases/tag/v0.1.0
