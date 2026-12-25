# PG Rent Manager (Python)

A web app for PG (paying guest) owners, built with **Python, Flask and SQLite**.

## The problem

A person running a PG has many rooms and many tenants. Every month he gets
confused: which room's person still did not pay rent? He has to go and ask
each person, "When will you pay?" If one room has 4 persons and 3 paid, the
owner must remember the 4th person and follow up after the due date.

## The solution

- On the **1st of every month**, every tenant gets a rent reminder.
- Rent is due **before the 6th** (owner can change the due day in Settings).
- When a tenant pays, the owner marks **Paid** in one tap. Paid tenants never
  get reminders again that month.
- If a tenant does not pay by the due date, only that person gets an
  **overdue reminder**.
- Every reminder (1st of month, day before due date, overdue) uses this
  exact message, with the PG name and exact month filled in:

  > This is from "<Name of the PG>". This is a reminder that your rent for
  > December 2026 is pending. Please pay as soon as possible. Thank you.

  Pending amount and due date are added after "Thank you."

## Features

- Create account with **owner name + PG name + email ID or phone number + password**
  (minimum 6 characters + 1 special character, stored hashed)
- Login with email/phone; session is remembered until Logout. Phone
  numbers are limited to **maximum 10 digits** while typing (create
  account, login, tenant phone/WhatsApp - a pasted +91 is removed, a live
  counter shows digits entered, and email IDs in the same field are never
  truncated). The server also requires exactly 10 digits starting 6-9
- **Explore demo** mode with sample Sunrise PG data (4 rooms, 12 tenants),
  fully separate from real accounts
- A created account starts **empty** - the owner adds rooms and tenants
- **Search Everything:** a global search bar in the top header (and a
  **Search Everything** page in the navigation) searches the signed-in
  PG only: tenant name / phone / WhatsApp / email, room number, staff
  name / role / phone, receipt number, payment amount / method /
  reference, vacate tenant / reason, and document type (Aadhaar Card /
  Passport Photo, including the common "adhar" spelling). Results are
  grouped under Tenants, Rooms, Staff, Payments & receipts, Vacate
  notices and Documents, update **live as the owner types**
  (`/search.json`, with the normal GET search page as fallback), and
  every result is a big tap target opening the relevant tenant, room,
  staff card, receipt, vacate notice or document. Matching is forgiving:
  partial phone numbers, `+91`, amounts with commas (`7,000`), and
  `001` / `receipt 1` / `#001` for a receipt all work. An empty state
  suggests what to try, and **recent searches** (per account, in the
  login session, with a Clear button) are shown as tappable chips.
  Search labels are translated in all 5 languages and every search
  query is account-scoped, so another PG's data never appears
- **Emerald Mint theme, evenly aligned layout:** deep emerald
  shades on white cards and soft mint backgrounds everywhere, with one
  spacing scale, one card padding/radius/shadow, **sliding Finance
  Overview cards** (swipe sideways on the phone; one white card shows
  fully and the next peeks in, with snap scrolling, instead of all
  cards together), an **Occupancy by Room** card with simple progress
  bars (filled/total beds, vacant count, percentage), a **small simple
  header** (compact language selector + Logout pill, small sliding
  navigation pills), and sliding Tenant/Beds/Staff/Dues tiles on phones, and a compact
  aligned dashboard (small month selector, headings, cards, tiles
  and Quick View on one tight grid with equal heights), plus a
  **global compact scale-down** so nothing looks big/clumsy:
  13-14px base font on phones, smaller headings, tighter
  card/button/input/tile/bed-card padding and heights and smaller
  icons everywhere (room-detail bed cards included), while main
  buttons/inputs keep a usable ~40px tap target, and a final
  **small friendly sections** pass makes Rooms, Tenants, Staff,
  Reminders, Reports (Payments) and Settings small and easy to
  scroll/understand: smaller cards/chips/buttons/search/header,
  short one-line notes instead of long explanation paragraphs,
  tenant/staff actions in a small two-column grid, compact room
  cards and report tables, compact Settings inputs, and short
  form fields side by side,
  balanced heading/amount sizes, equal-height buttons and form controls,
  a centred month switcher, and the language selector on its own row so
  it never overlaps or truncates; paid stays clear green and overdue/due stays clear red. Pure CSS in `static/style.css`, mobile layout
  at <=760px, reduced-motion support. The **login/welcome page is
  gently animated**: the deep-emerald background glow slowly zooms/pans,
  the **small compact clean card (320px)**
  fades and slides up with pill tabs and tight fields, the
  🏠💰🔔🛏️ icons pop in one by one, the title/tabs/
  form rise in staggered, switching Create account/Login slides the
  form in with the selected tab highlighted, and buttons lift on
  hover and press on tap. Motion uses transform/
  opacity only (smooth on phones, slower background on small screens)
  and fully stops for `prefers-reduced-motion` users.
- **Dashboard with emoji-style icons:** a **Finance
  Overview** sliding section with **Total Collection** (green amount),
  **Amount Due** (red amount) and **This Month Total Saving**
  (simple white card, emerald amount) for the selected
  month. Saving = rent collection - staff salary **actually paid
  out** that month (advances already taken/given + remaining salary
  paid at settlement). Staff salary is calculated in saving only
  **after giving** it; unpaid salary still to pay is shown separately
  on the card and is not deducted before giving. Example: collection
  Rs 14,500 and salary Rs 15,000 with nothing given = saving
  Rs 14,500 (still to pay Rs 15,000); after a Rs 1,000 advance,
  saving is Rs 13,500; after paying the remaining Rs 14,000 and
  settling, saving is Rs -500, shown in red.
  **Count tiles** for
  Tenants 👥 / Beds 🛏️ / Staff 🧑‍🍳 / Dues 🧾 (the Staff tile shows
  staff count only, no salary amount; each tile links to
  its page), and a **Quick View** with paid tenants on one side and
  unpaid tenants on the other. Tap **Paid tenants** for the paid-only
  list or **Unpaid tenants** for the unpaid-only list for that month;
  every unpaid tenant has a **Remind To Pay** button that sends the
  WhatsApp reminder (SMS fallback). Below that, a **Beds available** summary card and
  **room-wise rent cards** - each
  room card lists its own tenants with **Paid / Still to pay** status
  and actions, so pending ("still pay") tenants are seen inside their
  room. There is no separate still-pay list and no separate room-wise
  section duplicating the cards
- **Click a room to see who is in it:** clicking a room number/name
  (e.g. 101) on the dashboard, Rooms page or Availability page opens
  that room's page - beds filled/vacant, rent per bed, still-to-pay
  total, and every tenant in the room with passport-photo thumbnail
  (if uploaded), phone/WhatsApp, rent, paid/pending/partial status,
  balance and joining date, plus Mark paid / Payment history /
  Edit tenant / Remove tenant actions. Vacant beds show as
  **Empty bed** slots with an **Add tenant to this room** button
  (the Add tenant form opens with that room preselected)
- **Beds / rooms availability:** Availability page (also in the top
  navigation) lists rooms with vacant beds - room, sharing, floor,
  vacant count and rent per bed - with green "N vacant" / red "FULL"
  badges on the dashboard, Rooms page and Availability page, and an
  **Available only / Show all rooms** filter. Availability is calculated
  live from active tenants, so adding, removing (vacating), moving or
  adding back a tenant updates vacant beds automatically. The demo PG
  has 2 vacant beds so the feature is visible immediately
- Rooms with bed capacity and **rent per person/bed**: choosing a
  room in Add/Edit tenant auto-fills **Monthly rent** with that room's
  rent per person (still editable), rent left blank saves the room
  rent, and **Record payment** amount auto-fills with the balance by
  room rent. Tenants also have deposit, **Joining date** and optional
  **Personal due day** side by side in equal aligned columns (no
  overlap; blank personal due day uses the PG due day for
  status/reminders), and
  contact options: phone number and a **"Same WhatsApp number as
  phone number"** tick box - ticked, the WhatsApp number field
  disappears and the phone number is used for WhatsApp; unticked, the
  field appears for a different WhatsApp number, or leave it blank if
  the tenant has no WhatsApp. Tenant **email is optional** and is used
  for email receipts/reminders when present
- Monthly dues, mark paid (amount typed by owner; no Full/Half buttons) (full or partial), and a
  per-tenant payment history popup (close with X, Close button, clicking
  outside, or Escape - works for new tenants with no payments too)
- **Mistake correction everywhere:** if the owner clicks/adds something
  wrong, every item has **Edit** beside **Remove** - Edit room / Remove
  room (blocked with a clear message while tenants live there), Edit
  tenant (name, room, rent, contact) / Remove tenant (bed freed, totals
  updated, payment history kept, tenant can be added back), and Remove
  payment (rent becomes pending again). Every Remove asks for
  confirmation naming the exact room/tenant/payment first, so a wrong
  click cannot delete anything. Settings also has Remove all my data,
  and the demo has Remove demo data and reset demo
- Month switcher (previous/next month dues are calculated automatically)
- Reminder centre: 1st-of-month, day-before-due and overdue messages,
  without a "How reminders work" explanation section.
  **WhatsApp is full manual:** tap **Send reminder on WhatsApp**, WhatsApp
  opens (`wa.me`, fully URL-encoded) with the message ready, and the owner
  presses **Send** in WhatsApp. Nothing is sent automatically on WhatsApp
  and no WhatsApp API/token/Facebook account is needed. If the tenant is
  not on WhatsApp, SMS / Call / Copy message are the fallback options.
  **Phone Remind All queue:** the big **Remind All (count)** button on the
  Dashboard and Reminder centre opens one unpaid tenant at a time, sorted
  by room then name, with **1 of N** progress, tenant name / room / amount
  pending / month, a personalised **Send reminder on WhatsApp** button,
  **Send by email** when the tenant has an email, and **Skip**,
  **Next tenant** and **Mark reminded / Done** buttons. Paid tenants are
  excluded. Progress is saved in the login session, so the owner can leave
  WhatsApp, come back, tap Next, and resume from the same tenant later;
  finishing shows reminded/skipped counts and a **Restart queue** option.
  **Email:** if the tenant has an email and SMTP is configured on the
  server (see below), reminder email is sent automatically when the owner
  uses the email/send-all action; otherwise **Send by email** opens the
  mail app (`mailto:`) and email is honestly **not sent** until the owner
  presses Send there. A status checklist shows sent / ready / missing
- **Record payment:** tap **Mark paid** for amount received, **Paid
  date** and **Payment method** side by side in two equal aligned
  columns (no overlap on phones), optional reference, then **Save
  payment**. No Full/Half amount buttons.
- **Receipt immediately after payment:** the receipt panel has only
  one send button, **Send receipt on WhatsApp** (plus **Done**).
  Tap opens that tenant's WhatsApp chat directly
  (`wa.me/<tenant number>`) with the receipt **text** ready; the
  owner presses **Send** in WhatsApp. The same one text button is
  in Payments & receipts and payment history. Receipt PDF download
  stays in Payments/Reports. No 5-minute wait.
  If tenant email exists and SMTP is configured, receipt email still
  auto-sends on Mark Paid and a short "Email sent" line shows.
  **Receipt numbers start from 001** and run sequentially per
  account/PG - 001, 002, 003, ... Each payment stores its receipt
  number, shown on the receipt page, inside the receipt message, and
  in payment history. The per-account counter
  (`accounts.next_receipt_number`) only moves forward, so a number is
  **never reused** after a payment is removed/undone (the next receipt
  simply takes the next number). Demo receipts are numbered
  chronologically from 001, and payments recorded before this feature
  are backfilled chronologically per account
- Reports / Payments & receipts: pick a month, then **Download all
  receipts** saves one ZIP directly to the phone/computer, named for
  example `December 2026 Receipts.zip`. Inside is a folder
  `December 2026 Receipts/` with every receipt of that month as its own
  PDF (`Receipt_001_-_Tenant_-_101.pdf`,
  `Receipt_002_-_Tenant_-_101.pdf`, ... - receipt number, tenant
  name and room, the same name used for the single download and the
  WhatsApp PDF share)
  plus `Payments summary.csv`. Every receipt clearly shows
  **Amount paid: Rs X** and **Balance pending: Rs Y** - on the receipt
  page, at the top of the receipt PDF, in the WhatsApp receipt message,
  and in the CSV (`Amount paid` / `Balance pending` columns with
  `Rs ...` values and a total amount paid row). Each receipt also has its own
  **Download receipt PDF** button, and **Export payments CSV**
  downloads that month's payments summary. PDFs/ZIP are generated with
  the Python standard library only (`zipfile` + a small built-in PDF
  writer in `utils.py`), and downloads are account-scoped and
  month-scoped, so another PG's receipts are never included.
  Pending list CSV download is also available
- Settings: owner name, PG name, rent due day, language, manual
  WhatsApp note, and **Email (SMTP): Configured / Not configured** status
- **5 languages:** English, Hindi (हिन्दी), Kannada (ಕನ್ನಡ), Telugu
  (తెలుగు) and Tamil (தமிழ்). The language switcher is on the welcome
  page, in the top bar and in Settings; the choice is remembered in the
  session and saved on the account, so it survives logout/login. Main UI
  labels, navigation, dashboard, rooms, tenants, reminders and settings
  are translated, and the WhatsApp reminder/receipt message (including
  the month name) follows the selected language. Tenant names, room
  names and phone numbers are never translated
- **Aadhaar Card + Passport Photo inside Add/Edit tenant:** there is
  no separate Documents button or page and no generic document upload.
  **Both files are mandatory: without an Aadhaar Card and a Passport
  Photo, the tenant is not added.** While adding a tenant, the owner
  must attach an **Aadhaar Card** (JPG/PNG/WebP image or PDF) and a
  **Passport Photo** (image only), each in its own required upload
  field (maximum 20 MB each; choosing a file immediately shows a tick
  and the file name and counts as ready — there is no extra Add click
  before saving the tenant; file content is checked so a renamed file is
  rejected; an invalid or missing file blocks the submit with an error
  naming what is missing, so no half-created tenant is saved). In
  **Edit tenant**, existing files are listed under the **Aadhaar Card**
  and **Passport Photo** headings and can be viewed, downloaded or
  deleted (delete asks for confirmation); if either file is missing,
  it must be uploaded before the edit can save, and if both are
  already stored no re-upload is needed. Required labels and hints
  are translated in all 5 languages. Files are stored under
  `uploads/<account_id>/<tenant_id>/` and are only served after an
  account-ownership check, so one owner can never see another owner's
  documents. The demo includes one clearly labelled sample Aadhaar
  document. **Privacy:** ID documents are sensitive - only the owner
  can see documents in their account; keep them safe, delete them when
  no longer needed, and store tenant documents only with their
  permission. The owner is responsible for the documents they store.
  **Request documents on WhatsApp:** Add/Edit tenant also has a
  **Request documents on WhatsApp** button. It uses the WhatsApp/phone
  number entered in the form (the separate WhatsApp number when the
  same-number tick is off), stays disabled until a valid 10-digit
  mobile number is entered, then opens WhatsApp (`wa.me`) with a ready
  message in the selected language asking the tenant to send the
  Aadhaar card copy and passport photo for PG records (PG name
  included). The owner presses Send in WhatsApp, and uploads both
  files in the form after the tenant sends them - the compulsory
  Aadhaar + Passport Photo rule is unchanged. Entering an Aadhaar
  number alone cannot fetch a card copy; only the holder can download
  it with OTP via UIDAI/DigiLocker
- **Staff section:** a **Staff** button in the top navigation (and the
  dashboard Staff tile) opens staff management - add staff with name,
  role dropdown (**Cook / Helper / Cleaner / Warden / Security /
  Other**), phone number (exactly 10 digits, with the same "Same WhatsApp number as phone
  number" tick as tenants), monthly salary and joining date. The
  staff page shows the staff count and total monthly salary, with
  **Edit staff** and **Remove staff** (confirmation naming the staff
  member) for every person. Staff are scoped per account like
  everything else: a created account starts with **0 staff**, and the
  demo PG includes 4 sample staff (cook, helper, cleaner, security)
  so the feature is visible immediately. Labels are translated in all
  5 languages
- **Staff advance money:** staff sometimes take money from the owner
  anytime, so every staff card has **Staff took money / Add advance**
  (amount, date taken - today by default, optional note) and an
  **advance history** for the selected month. The card shows monthly
  salary, **total taken this month** and **remaining salary to pay =
  salary - advances** (example: salary Rs 15,000, staff took Rs 1,000
  today, remaining salary to pay is **Rs 14,000**). Multiple advances
  add up; an advance can be edited or removed (confirmation naming
  the staff member, amount and date). If advances exceed the salary,
  the page warns and shows the extra taken beyond salary with
  remaining Rs 0. The Staff page is month-wise (previous/next month)
  and a new month starts fresh with no advances. **Mark remaining
  salary paid** settles that month (salary, advances and remaining
  paid are snapshotted, remaining becomes Rs 0, and advances for that
  month lock until **Undo salary settlement**). The top summary shows
  total salary, total taken this month and **total remaining staff
  salary to pay**. Dashboard saving deducts each advance when it is
  given and deducts the remaining salary only when it is paid and
  settled; before that, the remaining salary is not deducted.
  Demo sample: Prakash Singh (salary Rs 15,000) has
  a Rs 1,000 demo advance, so Rs 14,000 remains. Advances and
  settlements are account-scoped like everything else
- **Vacate notice + deposit refund:** on the Tenants page, **Add
  vacate notice** per tenant (notice given date defaults to today,
  vacating date, optional reason). The notice period in days is
  calculated automatically, the tenant shows a **Vacating on <date>**
  badge on the dashboard, Tenants page and room page, and the
  dashboard **Upcoming vacates** card + **Upcoming vacates** page list
  who is leaving and when the bed frees up. **Bed date rule:** a
  tenant vacating on **20 December still occupies the bed through
  20 December**; the bed is empty only **from 21 December**.
  Availability counts it occupied (not vacant) through the vacating
  date and shows **Bed available from <next day>** on the dashboard,
  Availability page, Rooms page, room page and Upcoming vacates.
  Adding a replacement tenant to that bed is blocked through the
  vacating date and allowed from the next day. From the next day
  the tenant is **auto-vacated** (moved to removed/vacated history,
  bed counts vacant immediately, deposit refund stays pending until
  marked paid) — no manual complete step is needed. If the notice
  period is
  shorter than the PG setting (Settings → **Vacate notice period
  (days)**, default 30), a warning is shown but the notice still
  saves. Notices can be edited or cancelled. Manual **Complete
  vacate** is blocked on/before the vacating date for the same
  reason. Payment history is kept, and the deposit refund is
  calculated as **deposit − pending rent (joining month to vacating
  month) − maintenance charge (with note)**. If the result is
  negative, the tenant still owes the owner. **Mark refund paid**
  records refund date + method (UPI/Cash/Bank transfer/Other), and
  **Send vacate confirmation on WhatsApp** sends the tenant the
  vacating date and refund amount with the calculation (WhatsApp
  only, SMS/call/copy fallback). Demo sample: Priya Nair has given
  notice and vacates after 30 days. Notices are account-scoped
- All data is scoped per account in SQLite

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3, Flask |
| Database | SQLite |
| Frontend | HTML (Jinja templates), CSS, JavaScript |
| Tests | pytest |

## Project structure

```
pg-rent-manager-python/
|-- app.py            # Flask routes: auth, dashboard, Search Everything,
|                     # rooms, tenants, payments, reminders, reports, settings
|-- database.py       # SQLite schema + connection helpers
|-- utils.py          # validation, months, reminder/receipt messages,
|                     # beds availability
|-- translations.py   # English/Hindi/Kannada/Telugu/Tamil UI text
|-- uploads/          # tenant documents (created at runtime, git-ignored)
|-- templates/        # Jinja HTML pages
|-- static/           # style.css, app.js
|-- tests/test_app.py # pytest tests for core logic
|-- requirements.txt
`-- README.md
```

## How to run locally

```bash
cd pg-rent-manager-python
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # macOS / Linux
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000 in your browser.

- Click **Explore demo PG** to see sample data immediately, or
- **Create account** with your owner name, PG name, email/phone and a password like
  `Pass@123`, then add your first room and tenants.

Run the tests:

```bash
python -m pytest -q
```

## Screenshots

_Add screenshots here after running locally: welcome page, dashboard,
reminder centre. (Placeholder - add PNG files in a `screenshots/` folder and
link them here before sharing on GitHub.)_

## WhatsApp: full manual button (free)

WhatsApp sending is **manual only**. For a receipt, tap the one
**Send receipt on WhatsApp** button: that tenant's WhatsApp chat
opens directly (`wa.me/<tenant number>`) with the receipt text
ready; press **Send** in WhatsApp. For reminders, tap
**Send reminder on WhatsApp**: WhatsApp
opens with the message ready and the owner presses **Send**.
Nothing is sent automatically on WhatsApp. No WhatsApp Business
API, Meta/Facebook account, token or per-message charge is needed.

For reminding everyone from a phone, tap **Remind All (count)** on the
Dashboard or Reminder centre. The queue shows unpaid tenants one by one
(room/name order) with progress, personalised WhatsApp/email buttons, and
Skip / Next tenant / Mark reminded / Done. Send in WhatsApp, come back,
tap Next, and continue; progress resumes if you leave and return.

## Email: free automatic with SMTP (optional)

Tenant email is optional. If SMTP is configured on the server/computer
running this app, receipt email is sent automatically when rent is
marked paid, and reminder email is sent automatically when the owner
uses the email/send-all reminder action. This can be free, for example
with a Gmail App Password. Settings shows **Email (SMTP): Configured /
Not configured** (secret values are never shown).

Set these **environment variables** (never put the password in code,
GitHub, or the Settings page):

```bash
# macOS / Linux - Gmail example
export SMTP_HOST="smtp.gmail.com"
export SMTP_PORT="587"
export SMTP_USER="your-email@gmail.com"
export SMTP_PASSWORD="your-gmail-app-password"
export SMTP_FROM="your-email@gmail.com"
python app.py
```

```powershell
# Windows PowerShell - Gmail example
$env:SMTP_HOST="smtp.gmail.com"
$env:SMTP_PORT="587"
$env:SMTP_USER="your-email@gmail.com"
$env:SMTP_PASSWORD="your-gmail-app-password"
$env:SMTP_FROM="your-email@gmail.com"
python app.py
```

For Gmail, turn on 2-Step Verification and create an **App Password**;
do not use your normal Gmail password. Port `465` uses SSL; port `587`
uses STARTTLS. Optional: `SMTP_USE_SSL=true` / `SMTP_USE_TLS=false` for
other providers.

If SMTP variables are missing, email is **not sent automatically**.
The app shows a **Send by email** button (`mailto:` with subject/body
ready) and clearly says email is not sent until the owner presses Send
in their mail app. If SMTP sending fails, the failure is shown and the
email is never marked sent.

## Honest limitation

WhatsApp and SMS buttons open the owner's WhatsApp/SMS app; the owner
must press Send there. On a laptop with no SMS/mail app configured,
nothing may open - use **Copy message** and paste it anywhere. Email
auto-send needs the server running with SMTP configured and a tenant
email address; otherwise it is manual `mailto:` only.

## Future scope

- Multiple PGs per owner, staff login
- Food menu and complaints
- Deploy on Render/Railway with PostgreSQL

## Résumé bullets

- Built **PG Rent Manager**, a Python/Flask + SQLite web app for PG owners to
  track rooms, tenants and monthly rent collection with paid/pending/overdue
  status per person.
- Implemented account signup/login (email or phone, hashed passwords,
  persistent sessions), bed-capacity checks, partial payments, monthly dues
  and a reminder centre generating WhatsApp rent reminders.
- Wrote pytest tests covering password/identifier validation, account data
  isolation, capacity rules, partial-payment balance and reminder logic.

## Automatic SMS (SMSGate free main option)

Manual WhatsApp stays the free default. Reminders has one
**Send automatic message** button; Settings has only an
**Automatic message** ON/OFF toggle. No provider fields or
explanations are shown in the website. SMSGate is the hidden default.

- **SMSGate (main free option):** install the SMS Gateway app on an
  **Android phone** with a SIM, keep the phone **ON + internet**.
  No fixed SMS limit from SMSGate; SMS uses the owner's SIM plan
  (many plans include daily SMS). **iPhone cannot send** - Apple does
  not allow apps to send SMS, so iPhone owners need a spare Android
  phone. Cloud mode works from anywhere; Local mode needs the website
  server on the same Wi-Fi/network as the phone.
- **textbee:** also your Android phone + SIM, free 300 SMS/month,
  50/day.
- **Fast2SMS Quick (paid second option, no Android needed):** Rs 50
  free signup credit (about 200 SMS), no DLT, random sender, then
  about Rs 0.25 per SMS. Quick API unlock needs Rs 100 total recharge.
- **Fast2SMS DLT / MSG91 / Generic HTTPS:** paid per SMS, own sender
  ID + approved templates (DLT/MSG91).

Setup: SMSGate username/password (shown in the Android app) go in
server environment variables `SMSGATE_USERNAME` / `SMSGATE_PASSWORD`;
textbee/Fast2SMS/MSG91 keys go in `TEXTBEE_API_KEY` /
`FAST2SMS_API_KEY` / `MSG91_AUTH_KEY` (or `SMS_API_KEY`). Credentials
are never entered or shown in the website.

Reminder SMS goes only to tenants with pending rent (paid tenants are
excluded), one tap on **Send automatic message** for all pending. Receipt
SMS sends automatically after Mark Paid when turned on. For daily
reminders, the host cron can POST `/cron/sms-reminders` once a day
with header `X-Cron-Secret` matching `CRON_SECRET`; duplicate sends
the same day are blocked by `sms_log`.
