import os
import tempfile
import unittest
import uuid
from pathlib import Path

import psycopg2
import psycopg2.extensions
from psycopg2 import sql

from flask_app.services import local_store

_BASE_DATABASE_URL = os.environ.get(
    "KONVERTER_TEST_DATABASE_URL",
    "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
)


def _maintenance_connection():
    return psycopg2.connect(_BASE_DATABASE_URL, connect_timeout=5)


def _database_url_for(database_name: str) -> str:
    parameters = psycopg2.extensions.parse_dsn(_BASE_DATABASE_URL)
    parameters["dbname"] = database_name
    return psycopg2.extensions.make_dsn(**parameters)


class LocalDatabaseTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            connection = _maintenance_connection()
        except psycopg2.OperationalError as error:
            raise unittest.SkipTest(f"PostgreSQL lokal tidak tersedia: {error}")

        connection.close()

    def setUp(self):
        self._temp_directory = tempfile.TemporaryDirectory()
        self._database_name = "konverter_test_" + uuid.uuid4().hex[:10]

        connection = _maintenance_connection()
        connection.autocommit = True
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("CREATE DATABASE {}").format(
                        sql.Identifier(self._database_name)
                    )
                )
        finally:
            connection.close()

        os.environ["KONVERTER_LOCAL_DATABASE_URL"] = _database_url_for(
            self._database_name
        )
        os.environ["KONVERTER_LOCAL_OBJECTS_PATH"] = str(
            Path(self._temp_directory.name) / "objects"
        )
        local_store._SCHEMA_READY.clear()
        local_store.streamlit = None
        local_store._MEMORY_SESSION["user"] = None
        local_store._MEMORY_SESSION["token"] = None

    def tearDown(self):
        local_store._MEMORY_SESSION["user"] = None
        local_store._MEMORY_SESSION["token"] = None
        local_store._SCHEMA_READY.clear()
        os.environ.pop("KONVERTER_LOCAL_DATABASE_URL", None)
        os.environ.pop("KONVERTER_LOCAL_OBJECTS_PATH", None)
        self._temp_directory.cleanup()

        connection = _maintenance_connection()
        connection.autocommit = True
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(self._database_name)
                    )
                )
        finally:
            connection.close()

    def test_sign_up_sign_in_and_sign_out(self):
        signed_up = local_store.sign_up("Pengguna@Contoh.com", "password123")
        self.assertFalse(signed_up["needs_confirmation"])
        self.assertEqual(local_store.current_user()["email"], "pengguna@contoh.com")

        local_store.sign_out()
        self.assertIsNone(local_store.current_user())

        signed_in = local_store.sign_in("pengguna@contoh.com", "password123")
        self.assertEqual(signed_in["id"], signed_up["user"]["id"])
        self.assertEqual(local_store.current_user()["id"], signed_in["id"])

        exported = local_store.export_session()
        self.assertEqual(exported["backend"], "local")
        local_store._MEMORY_SESSION["user"] = None
        local_store._MEMORY_SESSION["token"] = None
        restored = local_store.restore_session(exported)
        self.assertEqual(restored["email"], "pengguna@contoh.com")

    def test_wrong_password_and_duplicate_email_are_rejected(self):
        local_store.sign_up("dwi@contoh.com", "password123")
        local_store.sign_out()

        with self.assertRaises(ValueError):
            local_store.sign_in("dwi@contoh.com", "password-salah")

        with self.assertRaises(ValueError):
            local_store.sign_up("dwi@contoh.com", "password123")

    def test_create_or_update_user_seeds_test_account(self):
        first = local_store.create_or_update_user("test@example.com", "password")
        second = local_store.create_or_update_user("test@example.com", "password-baru")
        self.assertEqual(first["id"], second["id"])

        with self.assertRaises(ValueError):
            local_store.sign_in("test@example.com", "password")

        signed_in = local_store.sign_in("test@example.com", "password-baru")
        self.assertEqual(signed_in["id"], first["id"])

    def test_job_lifecycle_and_object_storage(self):
        user = local_store.sign_up("riwayat@contoh.com", "password123")["user"]
        source_path = local_store.object_path(user["id"], "job-1", "data.csv")
        local_store.upload_file(local_store.SOURCE_BUCKET, source_path, b"a,b", "text/csv")
        self.assertEqual(
            local_store.download_bytes(local_store.SOURCE_BUCKET, source_path), b"a,b"
        )

        job_id = local_store.create_job(
            user["id"], "csv-to-excel", "data.csv", 3, source_path
        )
        self.assertIsNotNone(job_id)

        result_path = local_store.object_path(user["id"], job_id, "data.xlsx")
        local_store.upload_file(
            local_store.RESULT_BUCKET, result_path, b"xlsx", "application/octet-stream"
        )
        local_store.finish_job(
            job_id,
            "completed",
            result_name="data.xlsx",
            result_path=result_path,
            output_size_bytes=4,
            row_count=1,
        )

        jobs = local_store.list_jobs(user["id"])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["status"], "completed")
        self.assertEqual(jobs[0]["result_path"], result_path)
        self.assertEqual(jobs[0]["row_count"], 1)
        self.assertIsInstance(jobs[0]["created_at"], str)

        local_store.delete_job(user["id"], jobs[0])
        self.assertEqual(local_store.list_jobs(user["id"]), [])
        self.assertIsNone(local_store.download_bytes(local_store.SOURCE_BUCKET, source_path))
        self.assertIsNone(local_store.download_bytes(local_store.RESULT_BUCKET, result_path))

    def test_health_reports_database_ready(self):
        result = local_store.health()
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "local")
        self.assertIn("PostgreSQL", result["detail"])


if __name__ == "__main__":
    unittest.main()
