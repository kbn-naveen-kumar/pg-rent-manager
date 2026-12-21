"""Daily backup for hosted PG Rent Manager.

Copies the SQLite database (safe online backup) and tenant document
uploads into BACKUP_FOLDER (default: ./backups) as one dated zip.
Run daily from the host's scheduled tasks, e.g. PythonAnywhere:
    python3.10 /home/<user>/pg-rent-manager-python/backup.py
Keep the newest 14 backups; older ones are deleted.
"""
import os
import shutil
import sqlite3
import zipfile
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DATABASE_PATH") or os.path.join(BASE, "pg_rent_manager.db")
UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER") or os.path.join(
    os.path.dirname(os.path.abspath(DB_PATH)), "uploads")
BACKUP_FOLDER = os.environ.get("BACKUP_FOLDER") or os.path.join(BASE, "backups")
KEEP = 14


def main():
    os.makedirs(BACKUP_FOLDER, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    tmp_db = os.path.join(BACKUP_FOLDER, f".tmp-{stamp}.db")
    source = sqlite3.connect(DB_PATH)
    dest = sqlite3.connect(tmp_db)
    with dest:
        source.backup(dest)
    dest.close()
    source.close()

    zip_path = os.path.join(BACKUP_FOLDER, f"pg-rent-manager-backup-{stamp}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(tmp_db, "pg_rent_manager.db")
        if os.path.isdir(UPLOAD_FOLDER):
            for root, _dirs, files in os.walk(UPLOAD_FOLDER):
                for name in files:
                    full = os.path.join(root, name)
                    zf.write(full, os.path.relpath(
                        full, os.path.dirname(os.path.abspath(UPLOAD_FOLDER))))
    os.remove(tmp_db)

    backups = sorted(
        f for f in os.listdir(BACKUP_FOLDER)
        if f.startswith("pg-rent-manager-backup-") and f.endswith(".zip"))
    for old in backups[:-KEEP]:
        os.remove(os.path.join(BACKUP_FOLDER, old))
    print(f"Backup saved: {zip_path}")


if __name__ == "__main__":
    main()
