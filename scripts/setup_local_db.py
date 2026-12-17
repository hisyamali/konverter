"""Siapkan database akun lokal (SQLite) untuk pengujian di mesin sendiri.

Membuat berkas database (default ``storage/local/konverter.db``), tabel
``users``/``sessions``/``jobs``, folder objek storage, dan akun uji.
Skrip ini idempotent: menjalankan ulang memperbarui kata sandi akun uji.

Contoh:
    python scripts/setup_local_db.py
    python scripts/setup_local_db.py --email test@example.com --password password
"""

import argparse
import os
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Siapkan database lokal Konverter (SQLite).")
    parser.add_argument("--email", default="test@example.com", help="Email akun uji (default: test@example.com)")
    parser.add_argument("--password", default="password", help="Kata sandi akun uji (default: password)")
    parser.add_argument("--db-path", default="", help="Path berkas SQLite (default: storage/local/konverter.db)")
    arguments = parser.parse_args()

    if arguments.db_path:
        os.environ["KONVERTER_LOCAL_DB_PATH"] = arguments.db_path

    from flask_app.services import local_store

    database_path = local_store._database_path()
    objects_root = local_store._objects_root()
    objects_root.mkdir(parents=True, exist_ok=True)

    connection = local_store._connect()
    connection.close()

    user = local_store.create_or_update_user(arguments.email, arguments.password)

    print(f"Database lokal : {database_path}")
    print(f"Folder objek   : {objects_root}")
    print(f"Akun uji       : {user['email']} (id: {user['id']})")
    print("Kata sandi akun uji sudah diperbarui sesuai --password.")
    print()
    print("Aktifkan backend lokal di .streamlit/secrets.toml:")
    print()
    print('[app]')
    print('backend = "local"')
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
