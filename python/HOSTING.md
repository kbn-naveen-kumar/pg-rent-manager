# Hosting PG Rent Manager (data saved on the server)

Goal: a PG owner opens one link on any phone, logs in, and their rooms,
tenants, payments and Aadhaar/photo documents stay saved on the server -
not in one phone's browser like the public demo link.

## The one rule for data safety

The database file (`pg_rent_manager.db`) and the `uploads/` folder must
live on a **persistent disk/volume** on the host, and `backup.py` must run
daily. Without a persistent disk, a restart/redeploy can wipe the data.
Free hosting is fine to start and test with the first PG owner; it cannot
promise data is never lost. For real owners paying/depending on it, use a
small paid host with a persistent volume + daily backup, and download a
backup zip regularly as a second copy.

## Settings every host needs

Copy the names from `.env.example` into the host's environment settings:

- `SECRET_KEY` - a long random secret (never share it, never commit it)
- `COOKIE_SECURE=1` - on the HTTPS hosted site
- `DATABASE_PATH` - on the persistent disk, e.g. `/data/pg_rent_manager.db`
- `UPLOAD_FOLDER` - on the same disk, e.g. `/data/uploads`
- `BACKUP_FOLDER` - e.g. `/data/backups`

Start command (Railway/Render style, also in `Procfile`):

```bash
gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120
```

One worker only: the app uses SQLite, so a single process with threads is
the safe setup at this size. Health check path: `/healthz`.

## Option A - free first (PythonAnywhere)

1. Create a free PythonAnywhere account (in Naveen's name/email).
2. Upload this project zip and unzip it in the home folder.
3. Create a virtualenv and `pip install -r requirements.txt`.
4. Web tab: add a Flask web app pointing at this project's `app.py`
   (`from app import app as application` in the WSGI file).
5. Set the environment variables above in the WSGI file / web app config,
   with `DATABASE_PATH` and `UPLOAD_FOLDER` inside the project folder
   (PythonAnywhere free disk persists, but space is small - Aadhaar photos
   up to 20 MB each will fill it fast).
6. Tasks tab: schedule `python backup.py` daily (free accounts get a
   limited scheduled task).
7. Reload the web app and test: create account, add room/tenant, log out,
   log in from another phone/browser, confirm the data is still there.

Limits: small disk, one scheduled task, site can be slow, and the free
domain is `username.pythonanywhere.com`.

## Option B - proper paid (Railway, about $5/month - check current price)

1. Create a Railway account (in Naveen's name) and a new project.
2. Deploy this project (upload/zip or connect a repo - only when Naveen
   says to use GitHub again).
3. Add a **persistent volume** mounted at `/data`.
4. Set the environment variables above (`DATABASE_PATH=/data/...` etc.)
   and generate a public domain.
5. Schedule `python backup.py` daily (Railway cron) and download a
   backup zip weekly as an off-server copy.
6. Test the same way as above before giving the link to a PG owner.

## Before giving the link to a PG owner

- [ ] Create account -> add room -> add tenant with Aadhaar + photo
- [ ] Mark rent paid -> receipt text opens that tenant's WhatsApp
- [ ] Log out, log in on a different phone/browser -> data still there
- [ ] Restart/redeploy the host -> data still there (persistent disk proof)
- [ ] `backup.py` produced a dated zip; restore tested once
- [ ] Owner told: keep password safe; data is on the server, not the phone
