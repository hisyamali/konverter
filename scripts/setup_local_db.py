"""Siapkan database akun lokal (PostgreSQL) untuk pengujian di mesin sendiri.

Membuat database bila belum ada (default ``konverter_local`` di PostgreSQL
Laragon), tabel ``users``/``sessions``/``jobs``, folder objek storage, dan akun
uji. Skrip ini idempotent: menjalankan ulang memperbarui kata sandi akun uji.

Contoh:
    python scripts/setup_local_db.py
    python scripts/setup_local_db.py --email test@example.com --password password
    python scripts/setup_local_db.py --database-url postgresql://postgres:postgres@127.0.0.1:5432/konverter_local
"""

import argparse
import os
import sys
from pathlib import Path

import psycopg2
import psycopg2.extensions
from psycopg2 import sql

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))


def _database_name(database_url: str) -> str:
    parameters = psycopg2.extensions.parse_dsn(database_url)
    return parameters.get("dbname") or "konverter_local"


def _maintenance_url(database_url: str) -> str:
    parameters = psycopg2.extensions.parse_dsn(database_url)
    parameters["dbname"] = "postgres"
    return psycopg2.extensions.make_dsn(**parameters)


def _create_database_if_missing(database_url: str) -> bool:
    database_name = _database_name(database_url)

    if database_name == "postgres":
        return False

    connection = psycopg2.connect(_maintenance_url(database_url), connect_timeout=10)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (database_name,)
            )

            if cursor.fetchone():
                return False

            cursor.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
            )
    finally:
        connection.close()

    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Siapkan database lokal Konverter (PostgreSQL).")
    parser.add_argument("--email", default="test@example.com", help="Email akun uji (default: test@example.com)")
    parser.add_argument("--password", default="password", help="Kata sandi akun uji (default: password)")
    parser.add_argument(
        "--database-url",
        default="",
        help="URL PostgreSQL (default: env KONVERTER_LOCAL_DATABASE_URL, secrets [local] database_url, "
             "atau postgresql://postgres:postgres@127.0.0.1:5432/konverter_local)",
    )
    parser.add_argument(
        "--objects-path",
        default="",
        help="Folder objek sumber/hasil (default: storage/local/objects)",
    )
    arguments = parser.parse_args()

    if arguments.database_url:
        os.environ["KONVERTER_LOCAL_DATABASE_URL"] = arguments.database_url

    if arguments.objects_path:
        os.environ["KONVERTER_LOCAL_OBJECTS_PATH"] = arguments.objects_path

    from flask_app.services import local_store

    database_url = local_store._database_url()
    objects_root = local_store._objects_root()

    created = _create_database_if_missing(database_url)

    objects_root.mkdir(parents=True, exist_ok=True)

    connection = local_store._connect()
    connection.close()

    user = local_store.create_or_update_user(arguments.email, arguments.password)

    print(f"Database PostgreSQL : {local_store._display_host()} ({'dibuat' if created else 'sudah ada'})")
    print(f"Folder objek        : {objects_root}")
    print(f"Akun uji            : {user['email']} (id: {user['id']})")
    print("Kata sandi akun uji sudah diperbarui sesuai --password.")
    print()
    print("Aktifkan backend lokal di .streamlit/secrets.toml:")
    print()
    print('[app]')
    print('backend = "local"')
    print()
    print('[local]')
    print(f'database_url = "{database_url}"')
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
