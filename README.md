# PG Rent Manager

**Live website:** https://tinyurl.com/pg-rent-manager-app

A simple, phone-first website for PG (paying guest) owners to track rooms, beds, tenants and monthly rent — who has paid, who is still pending — with WhatsApp rent reminders and receipts, staff salary advances, and vacate notices.

## The problem

A person running a PG has many rooms and many tenants. Every month he gets confused: which room's person still did not pay rent? He has to go and ask each person, "When will you pay?" If one room has 4 persons and 3 paid, the owner must remember the 4th person and follow up after the due date. Rent, deposits, staff salary and vacating dates are usually tracked in a notebook or in the owner's head, so payments get missed and follow-ups get forgotten.

## The solution

PG Rent Manager keeps everything in one place on the owner's phone:

- On the **1st of every month**, every tenant is due a rent reminder.
- Rent is due **before the 6th** by default (the owner can change the due day in Settings, and each tenant can have a personal due day).
- When a tenant pays, the owner marks **Paid** in one tap. Paid tenants never get reminders again that month.
- If a tenant does not pay by the due date, only that person gets an **overdue reminder**.
- Every reminder uses a clear message with the PG name and exact month filled in:

  > This is from "<Name of the PG>". This is a reminder that your rent for December 2026 is pending. Please pay as soon as possible. Thank you.

## How I built it

I started from the real problem above and built the website step by step, testing every flow the way a PG owner would tap it on a phone:

1. **Rooms, beds and tenants first** — add rooms with sharing type and rent per person, add tenants to a bed, and see paid/pending room-wise on the dashboard.
2. **Monthly rent cycle** — dues are created automatically every month, with full/partial payments, payment history, undo, and receipts numbered from **001**.
3. **Reminders** — a reminder centre plus a phone **Remind All** queue that takes the owner through unpaid tenants one by one.
4. **Staff and vacate notice** — staff salary with advances taken during the month, and vacate notices with deposit refund calculation (deposit − pending rent − maintenance charge). A bed becomes available only from the day after the vacating date.
5. **Phone-first design** — small, simple, evenly aligned sections in an Emerald Mint theme, easy to scroll and understand, with a simple login page first.
6. **Two versions** — a static demo website (the live link above, data stays in the visitor's browser) and a full Python version in the `python/` folder with real accounts and a database, ready to host.

## Features

- **Account:** create account with owner name + PG name + email ID or 10-digit phone number + password (minimum 6 characters + 1 special character, stored hashed). A created account starts empty; sample data appears only in **Explore demo**.
- **Dashboard:** this month's collection, total due, this month's total saving (collection minus staff salary actually given), tenant/beds/staff/dues tiles, Quick View Paid/Unpaid lists (tap Unpaid to see exactly who has not paid), beds available, upcoming vacates, and still-to-pay shown room-wise.
- **Rooms and beds:** capacity checks, rent per person, click a room number to see who all are staying there, vacant-bed badges and availability filter.
- **Tenants:** rent auto-fills from the room's rent per person, deposit, phone/WhatsApp number (with "same WhatsApp number as phone" tick), joining date, and compulsory **Aadhaar Card + Passport Photo** upload (up to 20 MB each) inside the add-tenant form, with a "Request documents on WhatsApp" button.
- **Payments and receipts:** mark paid full or partial (amount auto-fills from room rent), undo/remove payment, payment history, receipt numbers from 001, amount paid and balance pending shown clearly, single receipt PDF download, and one-click download of all receipts for a month as a ZIP.
- **Reminders:** 1st-of-month, day-before-due and overdue reminders; paid tenants are always excluded. **Remind All** queue for unpaid tenants one by one with Next/Skip/Pause/Resume.
- **Staff:** roles (Cook, Helper, Cleaner and more), monthly salary, money taken in advance during the month, remaining salary, and settle remaining salary.
- **Vacate notice:** notice and vacating dates, short-notice warning, deposit refund with maintenance charge, refund pending/paid tracking, and bed available from the day after vacating.
- **Search Everything:** search tenant name/phone, room number, staff, receipt number, payment amount and more, with grouped results.
- **Languages:** English, Hindi, Kannada, Telugu and Tamil, including reminder and receipt messages.
- **Reports:** pending list and payments export as CSV, collection summary.

## WhatsApp messaging (honest note)

WhatsApp sending is **manual and free**: tapping a reminder or receipt button opens that tenant's WhatsApp chat with the message ready, and the owner presses Send. The website does not send WhatsApp messages automatically — automatic sending needs the paid WhatsApp Business API, which is not connected. Receipts are sent as text in the tenant's chat; PDF receipts can be downloaded for records. Tenant email is optional, with a ready-to-send mail button (automatic email only where server email is connected in the Python version).

## Tech stack

- **Python** with **Flask** (web framework)
- **SQLite** database
- **HTML, CSS and JavaScript** (phone-first, Emerald Mint theme)
- **pytest** test suite for the Python version
- Static demo website hosted on **GitHub Pages**

## Screenshots

| Dashboard | Rooms | Tenants |
| --- | --- | --- |
| <img src="screenshots/dashboard.png" alt="Dashboard" width="260"> | <img src="screenshots/rooms.png" alt="Rooms" width="260"> | <img src="screenshots/tenants.png" alt="Tenants" width="260"> |

| Reminders | Staff |
| --- | --- |
| <img src="screenshots/reminders.png" alt="Reminder centre" width="260"> | <img src="screenshots/staff.png" alt="Staff" width="260"> |

## How to run the Python version

```bash
cd python
pip install -r requirements.txt
python app.py
```

Then open http://127.0.0.1:5000 in your browser. Create an account, or use **Explore demo** to see sample data.

Run the tests with:

```bash
cd python
pytest
```

## Project structure

```
pg-rent-manager/
├── index.html          # Static demo website (GitHub Pages live link)
├── screenshots/        # Sample screenshots shown above
├── README.md           # This file
└── python/             # Full Python version with accounts + database
    ├── app.py          # Flask application and routes
    ├── database.py     # SQLite database layer
    ├── translations.py # English, Hindi, Kannada, Telugu, Tamil text
    ├── utils.py        # Shared helpers
    ├── backup.py       # Daily backup of database and uploads
    ├── requirements.txt
    ├── Procfile        # Hosting start command
    ├── HOSTING.md      # Hosting notes
    ├── static/         # CSS and JavaScript
    ├── templates/      # HTML pages
    └── tests/          # pytest test suite
```

## Data storage

- **Live demo link:** rooms, tenants, payments and documents stay in that visitor's own browser only. It is for trying the website.
- **Python version:** data is stored in the SQLite database and uploads folder on the computer/server where it runs, with daily backup support, so each PG owner's account data stays separate and safe on the server.

**Report:**[PG Rent Manager Report](PG_Rent_Manager_Report.pdf)
