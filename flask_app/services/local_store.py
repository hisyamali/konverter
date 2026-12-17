"""Backend akun lokal berbasis SQLite untuk pengujian di mesin sendiri.

Modul ini mengikuti antarmuka yang sama dengan ``supabase_store`` dan
``appwrite_store`` (dipakai lewat ``store.py``), tetapi seluruh data tersimpan
di berkas lokal: tabel ``users``/``sessions``/``jobs`` di SQLite dan objek
storage di folder ``storage/local/objects``. Backend ini hanya dipilih secara
eksplisit (``[app] backend = "local"`` di ``secrets.toml`` atau env var
``KONVERTER_BACKEND=local``), tidak pernah dipilih oleh mode ``auto``,
sehingga deployment cloud tidak terpengaruh.

Keamanan: kata sandi disimpan sebagai hash PBKDF2-HMAC-SHA256 dengan salt
per pengguna; sesi memakai token acak yang disimpan di tabel ``sessions``.
Backend ini dibuat untuk pengujian lokal, bukan untuk produksi publik.
"""

import hashlib
import logging
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import streamlit
except ImportError:
    streamlit = None

SOURCE_BUCKET = "sources"
RESULT_BUCKET = "results"

_USER_KEY = "_local_user"
_SESSION_KEY = "_local_session"

logger = logging.getLogger(__name__)

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATABASE_PATH = _REPOSITORY_ROOT / "storage" / "local" / "konverter.db"
_PASSWORD_ITERATIONS = 200_000

# Cadangan memori bila berjalan di luar runtime Streamlit (skrip setup & tes).
_MEMORY_SESSION = {"user": None, "token": None}

_JOB_COLUMNS = (
    "id",
    "user_id",
    "conversion_type",
    "original_name",
    "source_path",
    "source_size_bytes",
    "result_name",
    "result_path",
    "output_size_bytes",
    "status",
    "error",
    "page_count",
    "row_count",
    "duration_ms",
    "created_at",
    "updated_at",
)

_FINISH_JOB_FIELDS = (
    "result_name",
    "result_path",
    "output_size_bytes",
    "page_count",
    "row_count",
    "duration_ms",
    "error",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _secrets_section() -> dict:
    if streamlit is None:
        return {}

    try:
        section = streamlit.secrets.get("local")
    except Exception:
        return {}

    return dict(section) if section else {}


def _database_path() -> Path:
    env_value = (os.environ.get("KONVERTER_LOCAL_DB_PATH") or "").strip()

    if env_value:
        return Path(env_value)

    secret_value = _secrets_section().get("db_path")

    if isinstance(secret_value, str) and secret_value.strip() and "<" not in secret_value:
        return Path(secret_value.strip())

    return _DEFAULT_DATABASE_PATH


def _objects_root() -> Path:
    env_value = (os.environ.get("KONVERTER_LOCAL_OBJECTS_PATH") or "").strip()

    if env_value:
        return Path(env_value)

    return _database_path().parent / "objects"


def _config() -> dict:
    return {"url": str(_database_path()), "anon_key": ""}


def is_configured() -> bool:
    # Hanya dipilih lewat preferensi eksplisit "local"; mode auto tidak
    # pernah memilih backend ini (lihat store.provider).
    return True


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            conversion_type TEXT NOT NULL,
            original_name TEXT NOT NULL,
            source_path TEXT,
            source_size_bytes INTEGER,
            result_name TEXT,
            result_path TEXT,
            output_size_bytes INTEGER,
            status TEXT NOT NULL DEFAULT 'processing',
            error TEXT,
            page_count INTEGER,
            row_count INTEGER,
            duration_ms INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS jobs_user_created_idx
            ON jobs (user_id, created_at DESC);
        """
    )


def _connect() -> sqlite3.Connection:
    database_path = _database_path()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(database_path), timeout=30)
    connection.row_factory = sqlite3.Row

    try:
        connection.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        pass

    _ensure_schema(connection)
    return connection


# ---------------------------------------------------------------------------
# Sesi (Streamlit session_state, dengan cadangan memori untuk skrip/tes)
# ---------------------------------------------------------------------------


def _read_session_state() -> tuple:
    if streamlit is not None:
        try:
            user = streamlit.session_state.get(_USER_KEY)
            session = streamlit.session_state.get(_SESSION_KEY) or {}
            return user, session.get("token") if isinstance(session, dict) else None
        except Exception:
            pass

    return _MEMORY_SESSION["user"], _MEMORY_SESSION["token"]


def _write_session_state(user, token) -> None:
    if streamlit is not None:
        try:
            if user:
                streamlit.session_state[_USER_KEY] = user
            else:
                streamlit.session_state.pop(_USER_KEY, None)

            if token:
                streamlit.session_state[_SESSION_KEY] = {"token": token}
            else:
                streamlit.session_state.pop(_SESSION_KEY, None)

            return
        except Exception:
            pass

    _MEMORY_SESSION["user"] = user
    _MEMORY_SESSION["token"] = token


def _session_user_id(token: Optional[str]) -> Optional[str]:
    if not token:
        return None

    connection = _connect()
    try:
        row = connection.execute(
            "SELECT user_id FROM sessions WHERE token = ?", (token,)
        ).fetchone()
    finally:
        connection.close()

    return row["user_id"] if row else None


def _create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    connection = _connect()
    try:
        connection.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, _now_iso()),
        )
        connection.commit()
    finally:
        connection.close()

    return token


def _delete_session(token: Optional[str]) -> None:
    if not token:
        return

    connection = _connect()
    try:
        connection.execute("DELETE FROM sessions WHERE token = ?", (token,))
        connection.commit()
    finally:
        connection.close()


def _remember_user(user_record: dict) -> dict:
    user_info = {"id": user_record["id"], "email": user_record.get("email", "") or ""}
    token = _create_session(user_info["id"])
    _write_session_state(user_info, token)
    return user_info


def _clear_session() -> None:
    _, token = _read_session_state()
    _delete_session(token)
    _write_session_state(None, None)


# ---------------------------------------------------------------------------
# Kata sandi
# ---------------------------------------------------------------------------


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PASSWORD_ITERATIONS
    )
    return f"{salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, expected_hex = stored_hash.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except (ValueError, AttributeError):
        return False

    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PASSWORD_ITERATIONS
    )
    return secrets.compare_digest(digest.hex(), expected_hex)


def create_or_update_user(email: str, password: str) -> dict:
    """Buat pengguna, atau perbarui kata sandinya bila sudah ada (seed uji lokal)."""

    normalized_email = (email or "").strip().lower()
    password_hash = _hash_password(password)
    connection = _connect()
    try:
        existing = connection.execute(
            "SELECT id FROM users WHERE email = ?", (normalized_email,)
        ).fetchone()

        if existing:
            connection.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (password_hash, existing["id"]),
            )
            connection.commit()
            return {"id": existing["id"], "email": normalized_email}

        user_id = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (user_id, normalized_email, password_hash, _now_iso()),
        )
        connection.commit()
        return {"id": user_id, "email": normalized_email}
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Auth (antarmuka sama dengan supabase_store/appwrite_store)
# ---------------------------------------------------------------------------


def current_user() -> Optional[dict]:
    user, token = _read_session_state()

    if not user or not token:
        return None

    if _session_user_id(token) != user.get("id"):
        return None

    return user


def export_session() -> Optional[dict]:
    user = current_user()
    _, token = _read_session_state()

    if not user or not token:
        return None

    return {
        "backend": "local",
        "v": 1,
        "user": user,
        "session": {"token": token},
    }


def restore_session(payload: dict) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None

    if str(payload.get("backend") or "").lower() != "local":
        return None

    user = payload.get("user")
    session = payload.get("session")

    if not isinstance(user, dict) or not user.get("id"):
        return None

    if not isinstance(session, dict) or not session.get("token"):
        return None

    if _session_user_id(session["token"]) != user.get("id"):
        return None

    _write_session_state(
        {"id": user.get("id"), "email": user.get("email", "") or ""},
        session["token"],
    )
    return current_user()


def ensure_session() -> Optional[dict]:
    return current_user()


def sign_up(email: str, password: str) -> dict:
    normalized_email = (email or "").strip().lower()
    connection = _connect()
    try:
        existing = connection.execute(
            "SELECT id FROM users WHERE email = ?", (normalized_email,)
        ).fetchone()
    finally:
        connection.close()

    if existing:
        raise ValueError("Email ini sudah terdaftar. Silakan masuk.")

    user_id = uuid.uuid4().hex
    connection = _connect()
    try:
        connection.execute(
            "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (user_id, normalized_email, _hash_password(password), _now_iso()),
        )
        connection.commit()
    finally:
        connection.close()

    return {
        "needs_confirmation": False,
        "user": _remember_user({"id": user_id, "email": normalized_email}),
    }


def sign_in(email: str, password: str) -> dict:
    normalized_email = (email or "").strip().lower()
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT id, email, password_hash FROM users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
    finally:
        connection.close()

    if row is None or not _verify_password(password, row["password_hash"]):
        raise ValueError("Email atau kata sandi salah.")

    return _remember_user({"id": row["id"], "email": row["email"]})


def sign_out() -> None:
    _clear_session()


# ---------------------------------------------------------------------------
# Penyimpanan objek (folder lokal)
# ---------------------------------------------------------------------------


def _safe_name(name: str) -> str:
    base_name = os.path.basename(name or "file")
    cleaned_name = re.sub(r"[^A-Za-z0-9._-]+", "_", base_name).strip("._") or "file"
    return cleaned_name[:120]


def object_path(user_id: str, job_id: str, filename: str) -> str:
    return f"{user_id}/{job_id}/{_safe_name(filename)}"


def _object_file(bucket: str, path: str) -> Path:
    root = (_objects_root() / bucket).resolve()
    target = (root / path).resolve()

    if root not in target.parents and target != root:
        raise ValueError("Path objek tidak valid.")

    return target


def upload_file(bucket: str, path: str, data: bytes, content_type: str) -> None:
    target = _object_file(bucket, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data or b"")


def signed_url(bucket: str, path: str, expires: int = 3600) -> Optional[str]:
    # Sama seperti Appwrite: unduhan diambil sebagai byte lewat server.
    return None


def download_bytes(bucket: str, path: str) -> Optional[bytes]:
    try:
        target = _object_file(bucket, path)
    except ValueError:
        return None

    if not target.is_file():
        return None

    return target.read_bytes()


def remove_objects(bucket: str, paths) -> None:
    for path in paths or []:
        if not path:
            continue

        try:
            target = _object_file(bucket, path)
        except ValueError:
            continue

        try:
            target.unlink(missing_ok=True)
        except OSError:
            logger.warning("Gagal menghapus objek lokal %s", path)


# ---------------------------------------------------------------------------
# Tabel jobs (riwayat)
# ---------------------------------------------------------------------------


def create_job(user_id: str, conversion_type: str, original_name: str, source_size: int,
               source_path: Optional[str]) -> Optional[str]:
    job_id = uuid.uuid4().hex
    now = _now_iso()
    connection = _connect()
    try:
        connection.execute(
            """
            INSERT INTO jobs (
                id, user_id, conversion_type, original_name, source_path,
                source_size_bytes, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?)
            """,
            (
                job_id,
                user_id,
                conversion_type,
                original_name,
                source_path,
                int(source_size or 0),
                now,
                now,
            ),
        )
        connection.commit()
    except Exception:
        logger.exception("Gagal membuat job lokal")
        return None
    finally:
        connection.close()

    return job_id


def finish_job(job_id: Optional[str], status: str, **fields) -> None:
    if not job_id:
        return

    assignments = ["status = ?", "updated_at = ?"]
    values = [status, _now_iso()]

    for field_name, field_value in fields.items():
        if field_name in _FINISH_JOB_FIELDS:
            assignments.append(f"{field_name} = ?")
            values.append(field_value)

    values.append(job_id)
    connection = _connect()
    try:
        connection.execute(
            f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ?", values
        )
        connection.commit()
    except Exception:
        logger.exception("Gagal memperbarui job lokal %s", job_id)
    finally:
        connection.close()


def list_jobs(user_id: str, limit: int = 50) -> list:
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, int(limit)),
        ).fetchall()
    finally:
        connection.close()

    return [{column: row[column] for column in _JOB_COLUMNS} for row in rows]


def delete_job(user_id: str, job: dict) -> None:
    if job.get("source_path"):
        remove_objects(SOURCE_BUCKET, [job["source_path"]])

    if job.get("result_path"):
        remove_objects(RESULT_BUCKET, [job["result_path"]])

    connection = _connect()
    try:
        connection.execute(
            "DELETE FROM jobs WHERE id = ? AND user_id = ?",
            (job.get("id"), user_id),
        )
        connection.commit()
    finally:
        connection.close()


def health() -> dict:
    """Kesehatan database lokal untuk diagnostik halaman auth."""
    try:
        connection = _connect()
        try:
            count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            connection.close()

        return {
            "provider": "local",
            "ok": True,
            "host": str(_database_path()),
            "detail": f"Database lokal SQLite siap ({count} pengguna).",
        }
    except Exception as error:
        return {
            "provider": "local",
            "ok": False,
            "host": str(_database_path()),
            "detail": f"{type(error).__name__}: {error}",
        }
