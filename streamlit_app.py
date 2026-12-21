import html
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4

os.environ.setdefault("KONVERTER_MAX_WORKERS", "4" if os.name == "nt" else "2")
os.environ.setdefault("KONVERTER_MAX_UPLOAD_MB", "50")

import streamlit
import streamlit.components.v1 as components

logger = logging.getLogger(__name__)

EXCEL_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSS_PATH = Path(__file__).parent / "flask_app" / "static" / "css" / "streamlit.css"
THEME_CSS_PATH = Path(__file__).parent / "flask_app" / "static" / "css" / "theme.css"
TAILWIND_CSS_PATH = Path(__file__).parent / "flask_app" / "static" / "css" / "tailwind-streamlit.css"
THEME_SCRIPT_PATH = Path(__file__).parent / "flask_app" / "static" / "js" / "theme.js"
PROGRESS_SCRIPT_PATH = Path(__file__).parent / "flask_app" / "static" / "js" / "progress_timer.js"
LOADING_SCRIPT_PATH = Path(__file__).parent / "flask_app" / "static" / "js" / "loading_indicator.js"

GUEST_MAX_MB = int(os.environ.get("KONVERTER_GUEST_MAX_UPLOAD_MB", "10") or "10")
USER_MAX_MB = int(os.environ.get("KONVERTER_USER_MAX_UPLOAD_MB", "50") or "50")

SESSION_COOKIE_NAME = "konverter_session"
SESSION_IDLE_SECONDS = max(
    30, int(os.environ.get("KONVERTER_SESSION_IDLE_SECONDS", str(4 * 60 * 60)) or 4 * 60 * 60)
)
PREVIEW_CACHE_KEY = "konverter_preview_cache"
PREVIEW_CACHE_LIMIT = 8

CONV_JOB_KEY = "konverter_job"
SESSION_COMPONENT_KEY = "konverter-session-bridge"
SESSION_COMPONENT_PATH = Path(__file__).parent / "flask_app" / "components" / "session_bridge"
JOB_COMPONENT_KEY = "konverter-job-bridge"
JOB_COMPONENT_PATH = Path(__file__).parent / "flask_app" / "components" / "job_bridge"
JOB_SWEEP_SECONDS = 900

from flask_app.services.job_registry import JOBS as _ACTIVE_JOBS, LOCK as _ACTIVE_JOBS_LOCK

try:
    _SESSION_COMPONENT = components.declare_component(
        "konverter_session_bridge",
        path=str(SESSION_COMPONENT_PATH),
    )
except Exception:
    logger.exception("Gagal mendaftarkan komponen sesi")
    _SESSION_COMPONENT = None

try:
    _JOB_COMPONENT = components.declare_component(
        "konverter_job_bridge",
        path=str(JOB_COMPONENT_PATH),
    )
except Exception:
    logger.exception("Gagal mendaftarkan komponen job")
    _JOB_COMPONENT = None


class _ConversionCancelled(Exception):
    """Dipakai untuk menghentikan konversi dengan rapi."""

if __name__ == "__main__":
    from flask_app.services import store
    from flask_app.services.concurrency import QueueTimeout, conversion_slot
    from flask_app.services.converter import (
        convert_csv_to_excel,
        convert_pdf_to_excel,
        preview_csv_file,
        preview_pdf_file,
    )
    from flask_app.services.eta import ProgressReporter, format_interval

    streamlit.set_page_config(
        page_title="Konverter PDF/CSV ke Excel",
        layout="centered",
        initial_sidebar_state="collapsed",
    )

    if TAILWIND_CSS_PATH.exists():
        streamlit.markdown(
            f"<style>{TAILWIND_CSS_PATH.read_text(encoding='utf-8')}</style>",
            unsafe_allow_html=True,
        )

    if THEME_CSS_PATH.exists():
        streamlit.markdown(
            f"<style>{THEME_CSS_PATH.read_text(encoding='utf-8')}</style>",
            unsafe_allow_html=True,
        )

    if CSS_PATH.exists():
        streamlit.markdown(f"<style>{CSS_PATH.read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)

    if THEME_SCRIPT_PATH.exists():
        streamlit.iframe(
            f"<script>{THEME_SCRIPT_PATH.read_text(encoding='utf-8')}</script>",
            height=1,
            alt="konverter-theme",
        )

    if PROGRESS_SCRIPT_PATH.exists():
        streamlit.iframe(
            f"<script>{PROGRESS_SCRIPT_PATH.read_text(encoding='utf-8')}</script>",
            height=1,
            alt="konverter-progress-timer",
        )

    if LOADING_SCRIPT_PATH.exists():
        # Script lewat iframe (seperti theme.js): <script> di st.markdown
        # tidak dijalankan Streamlit, sehingga spinner tidak pernah muncul.
        streamlit.iframe(
            f"<script>{LOADING_SCRIPT_PATH.read_text(encoding='utf-8')}</script>",
            height=1,
            alt="konverter-loading-indicator",
        )


def _escape_html(value) -> str:
    if value is None:
        return ""
    return html.escape(str(value))


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def _fit_row(row, column_count: int):
    values = ["" if value is None else str(value) for value in (row or [])]
    return (values + [""] * column_count)[:column_count]


def _looks_like_header(row, data_rows) -> bool:
    filled = [value for value in row if value.strip()]
    if len(filled) < 2 or not data_rows:
        return False
    text_like = [value for value in filled if re.search(r"[A-Za-z\u00C0-\u00FF]", value)]
    same_as_data = any("|".join(data_row).lower() == "|".join(row).lower() for data_row in data_rows)
    return len(text_like) >= (len(filled) + 1) // 2 and not same_as_data


def _table_html(headers, rows) -> str:
    table_head_html = "".join(
        f"<th>{_escape_html(header) or f'Kolom {index + 1}'}</th>" for index, header in enumerate(headers)
    )
    table_body_html = "".join(
        "<tr>" + "".join(f"<td>{_escape_html(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        '<div class="max-h-[300px] w-full overflow-auto rounded-2xl border border-konverter-border bg-konverter-card">'
        '<table class="w-full border-collapse text-[0.82rem] '
        "[&_th]:whitespace-nowrap [&_th]:bg-konverter-th [&_th]:px-2.5 [&_th]:py-[9px] [&_th]:text-left "
        '[&_th]:font-extrabold [&_th]:text-konverter-heading [&_td]:whitespace-nowrap [&_td]:border-t '
        '[&_td]:border-konverter-border [&_td]:px-2.5 [&_td]:py-2 [&_td]:text-konverter-body">'
        f"<thead><tr>{table_head_html}</tr></thead><tbody>{table_body_html}</tbody></table></div>"
    )


def _copy_html(eyebrow: str, heading: str, description: str) -> str:
    return (
        "<div>"
        f'<p class="mb-[18px] w-fit rounded-full bg-konverter-blue-soft px-3.5 py-2 text-[0.78rem] '
        f'font-extrabold uppercase tracking-[0.08em] text-konverter-blue-ink">{eyebrow}</p>'
        f'<h1 class="m-0 max-w-[760px] p-0 text-[clamp(2.35rem,6vw,4.8rem)] font-bold leading-[0.96] '
        f'tracking-[-0.06em] text-konverter-ink">{heading}</h1>'
        f'<p class="mt-6 mb-0 max-w-[540px] text-[1.08rem] leading-[1.7] text-konverter-muted">{description}</p>'
        "</div>"
    )


def _hero_html(subtitle: str = "") -> str:
    description = subtitle or (
        "Unggah file, lihat pratinjau, lalu konversi dan download hasilnya sebagai file .xlsx."
    )
    return _copy_html(
        "Web &amp; Mobile Converter",
        "Ubah PDF atau CSV menjadi Excel dalam beberapa detik.",
        _escape_html(description),
    )


def _steps_html(active: int) -> str:
    labels = ["Pilih &amp; unggah", "Konversi", "Unduh"]
    items = []
    for index, label in enumerate(labels):
        is_active = index + 1 == active
        item_classes = (
            "bg-konverter-blue-soft text-konverter-blue-ink" if is_active else "bg-konverter-panel text-konverter-subtle"
        )
        badge_classes = "bg-konverter-blue text-white" if is_active else "bg-konverter-circle"
        items.append(
            f'<li class="flex items-center gap-2 rounded-2xl px-3 py-[10px] text-[0.82rem] '
            f'font-extrabold {item_classes}">'
            f'<span class="grid size-[22px] place-items-center rounded-full text-[0.78rem] {badge_classes}">'
            f"{index + 1}</span> {label}</li>"
        )
    joined = "".join(items)
    return f'<ol class="m-0 mb-1.5 grid list-none grid-cols-3 gap-2 p-0 max-[780px]:grid-cols-1" aria-label="Langkah">{joined}</ol>'


def _feature_html() -> str:
    article_classes = "rounded-3xl bg-konverter-navy p-[22px] text-white"
    return (
        '<section class="mt-5 grid grid-cols-3 gap-[18px] max-[780px]:grid-cols-1" aria-label="Fitur aplikasi">'
        f'<article class="{article_classes}"><span class="font-black text-konverter-skyline">01</span>'
        '<h2 class="mt-4 mb-2.5 text-[1.1rem] text-white">PDF ke Excel</h2>'
        '<p class="m-0 leading-[1.6] text-konverter-card-ink">Membaca tabel dari PDF dan menggabungkan hasilnya dalam satu sheet Excel.</p></article>'
        f'<article class="{article_classes}"><span class="font-black text-konverter-skyline">02</span>'
        '<h2 class="mt-4 mb-2.5 text-[1.1rem] text-white">CSV ke Excel</h2>'
        '<p class="m-0 leading-[1.6] text-konverter-card-ink">Mendeteksi pemisah koma atau titik koma secara otomatis.</p></article>'
        f'<article class="{article_classes}"><span class="font-black text-konverter-skyline">03</span>'
        '<h2 class="mt-4 mb-2.5 text-[1.1rem] text-white">Pratinjau Sebelum Konversi</h2>'
        '<p class="m-0 leading-[1.6] text-konverter-card-ink">Cek isi file (kolom, baris, jumlah halaman) sebelum proses konversi berjalan.</p></article>'
        "</section>"
    )


def _limit_banner_html(user, limit_mb: int) -> str:
    base_classes = (
        "my-1.5 rounded-2xl border px-4 py-3 text-[0.9rem] leading-[1.55] text-konverter-body"
    )
    if user:
        return (
            f'<div class="{base_classes} border-konverter-success-border bg-konverter-success-soft">'
            f'<strong>{_escape_html(user.get("email") or "Pengguna")}</strong> · '
            f"batas unggahan <strong>{limit_mb} MB</strong> · hasil otomatis tersimpan di riwayat."
            "</div>"
        )

    return (
        f'<div class="{base_classes} border-konverter-info-border bg-konverter-info-soft">'
        '<span class="rounded-full bg-konverter-navy px-2.5 py-[3px] text-[0.72rem] font-extrabold '
        'tracking-[0.03em] text-white">Mode tamu</span> '
        f"Batas unggahan <strong>{limit_mb} MB</strong> · file langsung dihapus setelah dikonversi. "
        f"Masuk untuk batas <strong>{USER_MAX_MB} MB</strong> dan riwayat konversi."
        "</div>"
    )


def _tool_card_html(icon: str, title: str, description: str) -> str:
    return (
        '<article class="konverter-tool-card rounded-[22px] p-5">'
        '<span class="inline-grid min-w-[52px] place-items-center rounded-xl bg-konverter-blue-soft '
        f'px-2.5 py-[7px] text-[0.76rem] font-black tracking-[0.04em] text-konverter-blue-ink">{icon}</span>'
        f'<h3 class="mt-3.5 mb-2 text-[1.05rem] text-konverter-ink">{title}</h3>'
        f'<p class="m-0 text-[0.9rem] leading-[1.6] text-konverter-muted">{description}</p>'
        "</article>"
    )


def _render_tool_cards() -> None:
    options = (
        (
            "konverter-tool-pdf",
            "konverter-pick-pdf",
            "PDF",
            "PDF ke Excel",
            "Gabungkan tabel dari seluruh halaman menjadi satu sheet Excel.",
            "pdf",
        ),
        (
            "konverter-tool-csv",
            "konverter-pick-csv",
            "CSV",
            "CSV ke Excel",
            "Deteksi pemisah otomatis, langsung jadi .xlsx yang rapi.",
            "csv",
        ),
    )
    columns = streamlit.columns(2)
    for column, (container_key, button_key, icon, title, description, page) in zip(columns, options):
        with column:
            with streamlit.container(key=container_key):
                streamlit.markdown(_tool_card_html(icon, title, description), unsafe_allow_html=True)
                if streamlit.button(title, key=button_key):
                    _navigate(page)


def _preview_html(kind: str, data: dict, filename: str, size_bytes: int) -> str:
    parts = [
        '<div class="mt-1.5 flex flex-wrap items-center gap-2">',
        f'<span class="rounded-full bg-konverter-navy px-3 py-1.5 text-[0.8rem] font-extrabold text-white '
        f'[overflow-wrap:anywhere]">{_escape_html(filename)}</span>',
    ]

    if kind == "csv-to-excel":
        rows = data["sample_rows"]
        parts.append(
            f'<span class="text-[0.84rem] font-bold text-konverter-muted">'
            f'{_format_bytes(size_bytes)} · {data["row_count"]} baris</span>'
        )
        parts.append("</div>")
        table = _table_html(data["headers"], rows)
        caption = f"Menampilkan {len(rows)} dari {data['row_count']} baris."
    else:
        raw_rows = data["sample_rows"]
        column_count = max(1, max((len(row) for row in raw_rows), default=0))
        normalized = [_fit_row(row, column_count) for row in raw_rows]
        first_row = normalized[0] if normalized else []
        has_header = _looks_like_header(first_row, normalized[1:])

        if has_header:
            headers = first_row
            rows = normalized[1:]
        else:
            headers = [f"Kolom {index + 1}" for index in range(column_count)]
            rows = normalized

        parts.append(
            f'<span class="text-[0.84rem] font-bold text-konverter-muted">'
            f'{_format_bytes(size_bytes)} · {data["page_count"]} halaman</span>'
        )
        parts.append("</div>")

        estimate = int(data.get("estimated_seconds") or 0)
        if estimate > 0:
            parts.append(
                f'<p class="mt-2.5 mb-0 text-[0.84rem] font-bold text-konverter-info-ink">'
                f"Perkiraan waktu konversi: ± {format_interval(estimate)}</p>"
            )

        table = _table_html(headers, rows)
        caption = (
            f"Menampilkan {len(raw_rows)} baris dari halaman pertama "
            f"(total {data['page_count']} halaman)."
        )

    parts.append(table)
    parts.append(f'<p class="m-0 text-[0.8rem] text-konverter-subtle">{_escape_html(caption)}</p>')
    return "".join(parts)


def _loading_html(title: str, text: str) -> str:
    return (
        '<div class="konverter-boot" role="status" aria-live="polite">'
        '<div class="konverter-boot-card">'
        '<span class="konverter-boot-spinner" aria-hidden="true"></span>'
        f'<p class="konverter-boot-title">{_escape_html(title)}</p>'
        f'<p class="konverter-boot-text">{_escape_html(text)}</p>'
        "</div></div>"
    )


def _set_loading(active: bool, detail: str | None = None) -> str:
    """Set loading state pada window aplikasi agar overlay spinner tampil.

    Script dikirim lewat iframe mini (bukan st.markdown, yang script-nya
    tidak dijalankan Streamlit). Window aplikasi adalah `window.parent`
    dari iframe tersebut. Mengembalikan token run.
    """
    token = uuid4().hex
    active_js = json.dumps(bool(active))
    detail_js = json.dumps(detail or "")
    hidden_js = json.dumps(not bool(detail))
    # Gabungkan dengan state JS yang ada (jangan menimpa startedAt/pollTimer
    # milik polling loading_indicator.js), lalu tampilkan/sembunyikan overlay.
    js = (
        "var s = window.parent.__konverterLoadingState || {};"
        f"s.active = {active_js};"
        f"s.token = {token!r};"
        f"s.detail = {detail_js};"
        "if (!s.startedAt) { s.startedAt = Date.now(); }"
        "window.parent.__konverterLoadingState = s;"
        "var d = window.parent.document;"
        "var el = d.getElementById('konverter-loading-overlay');"
        "if (el) {"
        "  var det = el.querySelector('.konverter-loading-detail');"
        f"  if (det) {{ det.textContent = {detail_js}; det.hidden = {hidden_js}; }}"
        "}"
        f"if ({active_js}) {{ d.documentElement.setAttribute('data-konverter-loading', 'true'); }}"
        "else { d.documentElement.removeAttribute('data-konverter-loading'); }"
    )
    streamlit.iframe(f"<script>{js}</script>", height=1, alt="konverter-loading-state")
    return token


def _boot_html() -> str:
    return _loading_html("Memulihkan sesi…", "Menyiapkan akun dan riwayat konversimu.")


def _session_idle_text() -> str:
    minutes = max(1, SESSION_IDLE_SECONDS // 60)

    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60} jam"

    return f"{minutes} menit"


def _session_component_value(payload=None, clear: bool = False):
    if _SESSION_COMPONENT is None:
        return None

    try:
        value = _SESSION_COMPONENT(
            payload=payload,
            clear=bool(clear),
            idle_seconds=SESSION_IDLE_SECONDS,
            key=SESSION_COMPONENT_KEY,
            default=None,
        )
    except Exception:
        logger.exception("Gagal menjalankan jembatan sesi")
        return None

    return value if isinstance(value, dict) else None


def _payload_last_active(payload) -> int:
    if not isinstance(payload, dict):
        return 0

    try:
        return int(float(payload.get("last_active") or 0))
    except (TypeError, ValueError):
        return 0


def _payload_refresh_token(payload) -> str:
    if not isinstance(payload, dict):
        return ""

    session = payload.get("session")

    if isinstance(session, dict):
        return str(session.get("refresh_token") or "")

    return ""


def _restore_cookie_session():
    session_state = streamlit.session_state

    try:
        raw_cookie = streamlit.context.cookies.get(SESSION_COOKIE_NAME)
    except Exception:
        raw_cookie = None

    if not raw_cookie:
        return None

    try:
        payload = json.loads(unquote(str(raw_cookie)))
        last_active = int(float(payload.get("last_active") or 0))
    except (TypeError, ValueError, json.JSONDecodeError):
        session_state["konverter_clear_cookie"] = True
        return None

    if not isinstance(payload, dict) or last_active <= 0:
        session_state["konverter_clear_cookie"] = True
        return None

    if time.time() - last_active > SESSION_IDLE_SECONDS:
        session_state["konverter_clear_cookie"] = True
        session_state["konverter_auth_notice"] = (
            f"Sesi berakhir karena tidak aktif selama {_session_idle_text()}. Silakan masuk lagi."
        )
        session_state["konverter_page"] = "auth"
        return None

    try:
        user = store.restore_session(payload)
    except Exception:
        logger.exception("Gagal memulihkan sesi login dari cookie")
        user = None

    if not user:
        session_state["konverter_clear_cookie"] = True
        return None

    session_state["session_last_active"] = last_active
    return user


def _boot_user():
    session_state = streamlit.session_state

    if session_state.get("konverter_booted"):
        return store.current_user()

    splash = streamlit.empty()
    splash.markdown(_boot_html(), unsafe_allow_html=True)
    started = time.perf_counter()

    try:
        user = store.current_user()

        if not user:
            user = _restore_cookie_session()
    except Exception:
        logger.exception("Gagal memulihkan sesi saat aplikasi dimuat")
        user = None

    remaining = 0.45 - (time.perf_counter() - started)
    if remaining > 0:
        time.sleep(remaining)

    session_state["konverter_booted"] = True

    if user:
        session_state.setdefault("session_last_active", time.time())

    splash.empty()
    return user


def _session_is_idle() -> bool:
    last_active = streamlit.session_state.get("session_last_active")

    if not last_active:
        return False

    try:
        return time.time() - float(last_active) > SESSION_IDLE_SECONDS
    except (TypeError, ValueError):
        return False


def _end_session(notice: str) -> None:
    try:
        store.sign_out()
    except Exception:
        logger.exception("Gagal mengakhiri sesi login")

    _discard_active_job()

    session_state = streamlit.session_state
    session_state["konverter_clear_cookie"] = True
    session_state["konverter_auth_notice"] = notice
    session_state["konverter_page"] = "auth"
    session_state["session_last_active"] = None
    streamlit.rerun()


def _current_session_payload():
    try:
        payload = store.export_session()
    except Exception:
        logger.exception("Gagal menyiapkan data sesi untuk cookie")
        return None

    if not payload:
        return None

    payload["v"] = max(int(payload.get("v") or 1), 1)
    payload["last_active"] = int(streamlit.session_state.get("session_last_active") or time.time())
    return payload


def _apply_session_bridge(user):
    session_state = streamlit.session_state
    clear = bool(session_state.get("konverter_clear_cookie"))

    if clear and _SESSION_COMPONENT is not None:
        session_state.pop("konverter_clear_cookie", None)
        session_state.pop("session_restore_attempted", None)

    payload = _current_session_payload() if user else None
    value = _session_component_value(payload=payload, clear=clear)

    if payload:
        session_state["session_pushed_token"] = _payload_refresh_token(payload)

    if clear:
        return user

    if not isinstance(value, dict):
        return user

    status = str(value.get("status") or "")
    stored = value.get("payload")

    if status == "expired":
        session_state["konverter_clear_cookie"] = True
        session_state["konverter_auth_notice"] = (
            f"Sesi berakhir karena tidak aktif selama {_session_idle_text()}. Silakan masuk lagi."
        )
        session_state["konverter_page"] = "auth"
        session_state["session_last_active"] = None
        return None

    if status != "ok" or user or not isinstance(stored, dict):
        return user

    last_active = _payload_last_active(stored)
    attempt = f"{_payload_refresh_token(stored)}|{last_active}"

    if session_state.get("session_restore_attempted") == attempt:
        return user

    if last_active <= 0 or time.time() - last_active > SESSION_IDLE_SECONDS:
        session_state["konverter_clear_cookie"] = True
        session_state["konverter_auth_notice"] = (
            f"Sesi berakhir karena tidak aktif selama {_session_idle_text()}. Silakan masuk lagi."
        )
        session_state["konverter_page"] = "auth"
        return None

    session_state["session_restore_attempted"] = attempt

    try:
        restored = store.restore_session(stored)
    except Exception:
        logger.exception("Gagal memulihkan sesi login dari jembatan sesi")
        restored = None

    if not restored:
        session_state["konverter_clear_cookie"] = True
        streamlit.rerun()

    session_state.pop("session_restore_attempted", None)
    session_state["session_last_active"] = last_active
    return restored


def _session_refresh_token(user) -> str:
    if not user:
        return ""

    try:
        payload = store.export_session()
    except Exception:
        return ""

    return _payload_refresh_token(payload)


def _job_component_value(payload=None, clear: bool = False):
    if _JOB_COMPONENT is None:
        return None

    try:
        value = _JOB_COMPONENT(
            job=payload,
            clear=bool(clear),
            key=JOB_COMPONENT_KEY,
            default=None,
        )
    except Exception:
        logger.exception("Gagal menjalankan jembatan job")
        return None

    return value if isinstance(value, dict) else None


def _job_bridge_payload(job) -> dict | None:
    if not isinstance(job, dict):
        return None

    job_id = str(job.get("id") or "")

    if not job_id:
        return None

    return {
        "id": job_id,
        "kind": str(job.get("kind") or ""),
        "name": str(job.get("upload_name") or job.get("output_name") or ""),
        "minimized": bool(job.get("minimized")),
    }


def _is_active_job(job) -> bool:
    return isinstance(job, dict) and not job.get("finalized")


def _clear_result_state() -> None:
    session_state = streamlit.session_state

    for key in ("output_bytes", "output_name", "output_kind", "output_job"):
        session_state.pop(key, None)


def _clear_conversion_form(job: dict) -> None:
    """Kosongkan isi form konversi (file, pratinjau, hasil) dari sesi."""
    session_state = streamlit.session_state
    _drop_temp_input()
    _clear_result_state()
    session_state.pop(CONV_JOB_KEY, None)
    session_state["konverter_bridge_clear"] = True
    session_state.pop("upload_sig", None)
    # Reset widget file uploader agar tidak menampilkan file lama.
    try:
        session_state["konverter-upload"] = None
    except Exception:
        pass
    session_state.pop(PREVIEW_CACHE_KEY, None)


def _load_result_into_session(job: dict) -> bool:
    session_state = streamlit.session_state
    output_path = job.get("output_path")

    if not output_path:
        return False

    try:
        result_bytes = Path(output_path).read_bytes()
    except OSError:
        return False

    session_state["output_bytes"] = result_bytes
    session_state["output_name"] = job.get("output_name") or "hasil.xlsx"
    session_state["output_kind"] = job.get("kind")
    session_state["output_job"] = job.get("job_id") or job.get("id")
    return True


def _cleanup_job_files(job: dict) -> None:
    for key in ("output_path", "worker_input_path"):
        path = job.get(key)

        if not path:
            continue

        try:
            os.unlink(path)
        except OSError:
            pass


def _cancel_active_job(job: dict) -> None:
    if not isinstance(job, dict):
        return

    try:
        job["cancel"].set()
    except Exception:
        return

    with job["lock"]:
        job["state"]["message"] = "Membatalkan..."
        job["state"]["percent"] = 0
        job["state"]["eta"] = None
        job["state"]["eta_at"] = None


def _discard_active_job() -> None:
    """Batalkan job yang berjalan dan bersihkan state saat logout."""
    session_state = streamlit.session_state
    job = session_state.get(CONV_JOB_KEY)

    if _is_active_job(job):
        _cancel_active_job(job)
        _finish_job_safe(job.get("job_id"), "failed", error="Dibatalkan karena keluar")
    elif isinstance(job, dict):
        _cleanup_job_files(job)

        with _ACTIVE_JOBS_LOCK:
            _ACTIVE_JOBS.pop(job.get("id"), None)

    session_state.pop(CONV_JOB_KEY, None)
    _clear_result_state()
    session_state["konverter_bridge_clear"] = True


def _restore_job_input_state(job: dict) -> None:
    session_state = streamlit.session_state
    upload_sig = job.get("upload_sig")

    if upload_sig:
        session_state["upload_sig"] = upload_sig


def _restore_active_job(stored, user):
    session_state = streamlit.session_state
    job_id = str((stored or {}).get("id") or "")

    if not job_id:
        return None

    with _ACTIVE_JOBS_LOCK:
        job = _ACTIVE_JOBS.get(job_id)

    if not isinstance(job, dict):
        session_state["konverter_job_notice"] = (
            "Konversi sebelumnya tidak dapat dilanjutkan karena server sudah dimulai ulang. "
            "Silakan unggah dan konversi ulang."
        )
        return None

    owner = job.get("owner_user_id")
    current = user["id"] if user else None

    if owner != current:
        return None

    job["minimized"] = bool(stored.get("minimized"))
    session_state[CONV_JOB_KEY] = job
    _restore_job_input_state(job)
    session_state["konverter_page"] = "pdf" if job.get("kind") == "pdf-to-excel" else "csv"

    if job.get("finalized") and not session_state.get("output_bytes"):
        _load_result_into_session(job)

    return job


def _run_job_bridge(user) -> None:
    """Satu-satunya tempat komponen jembatan job dirender per run."""
    session_state = streamlit.session_state
    job = session_state.get(CONV_JOB_KEY)
    clear_pending = bool(session_state.pop("konverter_bridge_clear", False))

    if isinstance(job, dict):
        if job.get("finalized"):
            has_result = bool(session_state.get("output_bytes"))

            if not has_result and job.get("output_path"):
                has_result = _load_result_into_session(job)

            if has_result:
                _job_component_value(payload=_job_bridge_payload(job))
            else:
                # Job yang dibatalkan/gagal tidak boleh menyisakan id basi.
                session_state.pop(CONV_JOB_KEY, None)
                session_state["converting"] = False
                session_state["convert_pending"] = False
                _job_component_value(clear=True)

            return

        _job_component_value(payload=_job_bridge_payload(job))
        return

    if clear_pending:
        _job_component_value(clear=True)
        return

    value = _job_component_value()
    stored = value.get("job") if isinstance(value, dict) else None

    if not (isinstance(stored, dict) and stored.get("id")):
        return

    if _restore_active_job(stored, user) is None:
        session_state["konverter_bridge_clear"] = True
        streamlit.rerun()


def _finalize_pending_job() -> None:
    job = streamlit.session_state.get(CONV_JOB_KEY)

    if _is_active_job(job) and _job_done(job):
        _finalize_conversion(job)


def _status_label(status: str) -> str:
    return {
        "completed": "Selesai",
        "processing": "Diproses",
        "failed": "Gagal",
    }.get(status, status or "-")


def _signature(uploaded) -> str:
    return f"{uploaded.name}:{uploaded.size}:{uploaded.type}"


def _save_upload(uploaded) -> str:
    session_state = streamlit.session_state
    signature = _signature(uploaded)

    if session_state.get("upload_sig") == signature and session_state.get("input_path"):
        return session_state["input_path"]

    old_path = session_state.get("input_path")
    if old_path:
        try:
            os.unlink(old_path)
        except OSError:
            pass

    suffix = Path(uploaded.name).suffix.lower() or ".bin"
    file_descriptor, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(file_descriptor, "wb") as handle:
        handle.write(uploaded.getvalue())

    session_state["input_path"] = path
    session_state["upload_sig"] = signature
    session_state.pop(PREVIEW_CACHE_KEY, None)
    session_state.pop("convert_error", None)
    _clear_result_state()

    job = session_state.get(CONV_JOB_KEY)

    if isinstance(job, dict) and job.get("finalized"):
        session_state.pop(CONV_JOB_KEY, None)
        session_state["konverter_bridge_clear"] = True

    return path


def _drop_temp_input() -> None:
    session_state = streamlit.session_state
    path = session_state.pop("input_path", None)
    session_state.pop("upload_sig", None)

    if path:
        session_state.pop(PREVIEW_CACHE_KEY, None)

        try:
            os.unlink(path)
        except OSError:
            pass


def _cached_preview(kind: str, path: str, size: int, modification_time_nanoseconds: int):
    session_state = streamlit.session_state
    cache = session_state.get(PREVIEW_CACHE_KEY)

    if not isinstance(cache, dict):
        cache = {}
        session_state[PREVIEW_CACHE_KEY] = cache

    cache_key = (kind, path, size, modification_time_nanoseconds)

    if cache_key in cache:
        return cache[cache_key]

    with streamlit.spinner("Memeriksa file..."):
        if kind == "csv-to-excel":
            data = preview_csv_file(path)
        else:
            data = preview_pdf_file(path)

    cache[cache_key] = data

    while len(cache) > PREVIEW_CACHE_LIMIT:
        cache.pop(next(iter(cache)))

    return data


def _navigate(page: str) -> None:
    # Set loading state before navigation to prevent duplicate toggles
    # during column reconciliation (theme toggle fix).
    _set_loading(active=True, detail=f"Memuat {page}...")
    streamlit.session_state["konverter_page"] = page
    streamlit.rerun()


def _brand_html() -> str:
    return (
        '<div class="konverter-brand">'
        '<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" '
        'stroke-width="1.5" stroke="currentColor" class="konverter-brand-icon">'
        '<path stroke-linecap="round" stroke-linejoin="round" '
        'd="M19.5 14.25v-2.625a3.375 3.375 0 0 0-3.375-3.375h-1.5A1.125 1.125 0 0 1 13.5 7.125v-1.5a3.375 3.375 0 0 0-3.375-3.375H8.25m.75 12 3 3m0 0 3-3m-3 3v-6m-1.5-9H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 0 0-9-9Z"/>'
        '</svg>'
        '<span class="konverter-brand-text">'
        '<span class="konverter-brand-name">Konverter</span>'
        '<span class="konverter-brand-sub">PDF &amp; CSV → Excel</span>'
        '</span></div>'
    )


def _theme_toggle_html() -> str:
    return (
        '<button type="button" data-konverter-theme-toggle class="konverter-theme-toggle" '
        'aria-label="Aktifkan tema gelap" aria-pressed="false" title="Ganti tema terang atau gelap">'
        '<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" '
        'stroke="currentColor" class="konverter-theme-icon konverter-theme-icon-moon" aria-hidden="true">'
        '<path stroke-linecap="round" stroke-linejoin="round" '
        'd="M21.752 15.002A9.72 9.72 0 0 1 18 15.75c-5.385 0-9.75-4.365-9.75-9.75 0-1.33.266-2.597.748-3.752A9.753 9.753 0 0 0 3 11.25C3 16.635 7.365 21 12.75 21a9.753 9.753 0 0 0 9.002-5.998Z"/>'
        "</svg>"
        '<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" '
        'stroke="currentColor" class="konverter-theme-icon konverter-theme-icon-sun" aria-hidden="true">'
        '<path stroke-linecap="round" stroke-linejoin="round" '
        'd="M12 3v2.25m6.364.386-1.591 1.591M21 12h-2.25m-.386 6.364-1.591-1.591M12 18.75V21m-4.773-4.227-1.591 1.591M5.25 12H3m4.227-4.773L5.636 5.636M15.75 12a3.75 3.75 0 1 1-7.5 0 3.75 3.75 0 0 1 7.5 0Z"/>'
        "</svg>"
        "</button>"
    )


_NAVBAR_EMPTY_HTML = '<span class="konverter-navbar-empty" aria-hidden="true"></span>'


def _brand_row(user, back_label=None, show_login=True, show_history=True) -> None:
    configured = store.is_configured()
    show_back = bool(back_label)
    show_riwayat = bool(user and show_history)

    if configured and user:
        account_slot = "keluar"
    elif configured and not user and show_login:
        account_slot = "masuk"
    elif not configured:
        account_slot = "note"
    else:
        account_slot = None

    # Jumlah kolom navbar dijaga tetap agar Streamlit tidak menghapus kolom
    # terakhir secara tertunda saat berpindah halaman (toggle tema bisa dobel).
    slots = ("back", "history", "account", "theme")

    with streamlit.container(key="konverter-navbar"):
        brand_col, *action_cols = streamlit.columns(
            [4, 1, 1, 1, 1], vertical_alignment="center", gap="small"
        )

        with brand_col:
            streamlit.markdown(_brand_html(), unsafe_allow_html=True)

        for slot, col in zip(slots, action_cols):
            with col:
                if slot == "back":
                    if show_back:
                        if streamlit.button(back_label, key="konverter-navbar-back", width="stretch"):
                            _navigate("home")
                    else:
                        streamlit.markdown(_NAVBAR_EMPTY_HTML, unsafe_allow_html=True)
                elif slot == "history":
                    if show_riwayat:
                        if streamlit.button("Riwayat", key="konverter-navbar-history", width="stretch"):
                            _navigate("history")
                    else:
                        streamlit.markdown(_NAVBAR_EMPTY_HTML, unsafe_allow_html=True)
                elif slot == "account":
                    if account_slot == "masuk":
                        if streamlit.button("Masuk", key="konverter-navbar-sign-in", type="primary",
                                     width="stretch"):
                            _navigate("auth")
                    elif account_slot == "keluar":
                        if streamlit.button("Keluar", key="konverter-navbar-sign-out", width="stretch"):
                            store.sign_out()
                            _discard_active_job()
                            streamlit.session_state["konverter_clear_cookie"] = True
                            streamlit.session_state["session_last_active"] = None
                            _navigate("home")
                    elif account_slot == "note":
                        streamlit.markdown(
                            '<span class="konverter-navbar-badge">Login belum aktif</span>',
                            unsafe_allow_html=True,
                        )
                    else:
                        streamlit.markdown(_NAVBAR_EMPTY_HTML, unsafe_allow_html=True)
                elif slot == "theme":
                    streamlit.markdown(_theme_toggle_html(), unsafe_allow_html=True)


def _set_convert_error(kind: str, message: str, level: str = "error") -> None:
    streamlit.session_state["convert_error"] = {
        "kind": kind,
        "message": str(message),
        "level": level,
        "sig": streamlit.session_state.get("upload_sig"),
    }


def _clear_stale_convert_error() -> None:
    session_state = streamlit.session_state
    error = session_state.get("convert_error")

    if not isinstance(error, dict):
        return

    signature = error.get("sig")

    if not signature:
        return

    uploaded = session_state.get("konverter-upload")

    if uploaded is None or _signature(uploaded) != signature:
        session_state.pop("convert_error", None)


def _render_convert_error(kind: str) -> None:
    error = streamlit.session_state.get("convert_error")

    if not isinstance(error, dict) or error.get("kind") != kind:
        return

    with streamlit.container(key="konverter-convert-error"):
        if error.get("level") == "warning":
            streamlit.warning(error.get("message") or "Konversi belum selesai.")
        else:
            streamlit.error(error.get("message") or "Konversi gagal.")

        if streamlit.button("Tutup pesan", key="konverter-convert-error-dismiss"):
            streamlit.session_state.pop("convert_error", None)
            streamlit.rerun()


def _finish_job_safe(job_id, status: str, **fields) -> None:
    if not job_id:
        return

    try:
        store.finish_job(job_id, status, **fields)
    except Exception:
        logger.exception("Gagal memperbarui status job %s menjadi %s", job_id, status)


def _page_home(user, limit_mb: int) -> None:
    _brand_row(user)

    with streamlit.container(key="konverter-hero"):
        streamlit.markdown(_hero_html(), unsafe_allow_html=True)
        streamlit.markdown(_limit_banner_html(user, limit_mb), unsafe_allow_html=True)
        _render_tool_cards()

    streamlit.markdown(_feature_html(), unsafe_allow_html=True)


def _page_tool(kind: str, user, limit_mb: int) -> None:
    title = "PDF ke Excel" if kind == "pdf-to-excel" else "CSV ke Excel"
    subtitle = (
        "Unggah PDF, cek pratinjau tabelnya, lalu unduh hasil Excel."
        if kind == "pdf-to-excel"
        else "Unggah CSV, cek pratinjau barisnya, lalu unduh hasil Excel."
    )

    job = streamlit.session_state.get(CONV_JOB_KEY)

    if _is_active_job(job) and _job_done(job):
        _finalize_conversion(job)
        job = streamlit.session_state.get(CONV_JOB_KEY)

    active_job = job if _is_active_job(job) else None
    output_ready = bool(
        streamlit.session_state.get("output_bytes")
        and streamlit.session_state.get("output_kind") == kind
    )
    active_step = 3 if output_ready else (2 if job is not None else 1)

    _brand_row(user, back_label="← Kembali")

    _clear_stale_convert_error()

    if streamlit.session_state.pop("convert_pending", False) and job is None:
        streamlit.warning("Konversi sebelumnya terputus sebelum selesai. Silakan coba lagi.")

    _render_convert_error(kind)

    with streamlit.container(key="konverter-hero"):
        streamlit.markdown(_hero_html(subtitle), unsafe_allow_html=True)
        streamlit.markdown(_limit_banner_html(user, limit_mb), unsafe_allow_html=True)

        with streamlit.container(key="konverter-panel"):
            streamlit.markdown(f'<p class="mb-3 mt-0 p-0 text-[1.15rem] font-black text-konverter-ink">{_escape_html(title)}</p>', unsafe_allow_html=True)
            streamlit.markdown(_steps_html(active_step), unsafe_allow_html=True)

            uploader_container = "konverter-upload-locked" if active_job is not None else "konverter-upload-active"

            with streamlit.container(key=uploader_container):
                uploaded = streamlit.file_uploader("File sumber", type=["pdf", "csv"], key="konverter-upload")

            preview_data = None
            input_path = None
            preview_ready = False

            if active_job is not None:
                job_preview = active_job.get("preview")

                if (
                    isinstance(job_preview, dict)
                    and job_preview
                    and active_job.get("kind") == kind
                ):
                    streamlit.markdown(
                        _preview_html(
                            kind,
                            job_preview,
                            active_job.get("upload_name") or "file sumber",
                            int(active_job.get("upload_size") or 0),
                        ),
                        unsafe_allow_html=True,
                    )
            elif uploaded is not None:
                expected = "pdf" if kind == "pdf-to-excel" else "csv"
                extension = Path(uploaded.name).suffix.lower().lstrip(".")
                size_mb = uploaded.size / (1024 * 1024)

                if extension != expected:
                    streamlit.warning(f"Untuk {title}, unggah file .{expected} (file saat ini .{extension}).")
                elif size_mb > limit_mb:
                    streamlit.warning(
                        f"Ukuran file {_format_bytes(uploaded.size)} melebihi batas {limit_mb} MB. "
                        + (
                            "Coba file yang lebih kecil."
                            if user
                            else f"Masuk untuk batas {USER_MAX_MB} MB."
                        )
                    )
                else:
                    had_finalized = isinstance(job, dict) and bool(job.get("finalized"))
                    input_path = _save_upload(uploaded)

                    if had_finalized and streamlit.session_state.get(CONV_JOB_KEY) is None:
                        streamlit.rerun()

                    file_stat = Path(input_path).stat()

                    try:
                        preview_data = _cached_preview(kind, input_path, file_stat.st_size, file_stat.st_mtime_ns)
                    except ValueError as error:
                        logger.warning("Pratinjau ditolak untuk %s: %s", input_path, error)
                        streamlit.warning(str(error))
                    except Exception as error:
                        logger.exception("Gagal membaca pratinjau file %s", input_path)
                        streamlit.error(f"Tidak dapat membaca file: {error}")
                    else:
                        preview_ready = True
                        streamlit.markdown(
                            _preview_html(kind, preview_data, uploaded.name, file_stat.st_size),
                            unsafe_allow_html=True,
                        )
            elif job is None:
                _drop_temp_input()
            elif (
                isinstance(job.get("preview"), dict)
                and job.get("preview")
                and job.get("kind") == kind
            ):
                streamlit.markdown(
                    _preview_html(
                        kind,
                        job.get("preview"),
                        job.get("upload_name") or "file sumber",
                        int(job.get("upload_size") or 0),
                    ),
                    unsafe_allow_html=True,
                )

            output_ready = bool(
                streamlit.session_state.get("output_bytes")
                and streamlit.session_state.get("output_kind") == kind
            )

            with streamlit.container(
                key="konverter-actions",
                horizontal=True,
                horizontal_alignment="right",
                vertical_alignment="center",
            ):
                if active_job is not None:
                    streamlit.button(
                        "Konversi berjalan...",
                        type="primary",
                        key="konverter-convert",
                        disabled=True,
                    )
                elif streamlit.button(
                    "Konversi Sekarang",
                    type="primary",
                    key="konverter-convert",
                    disabled=not preview_ready,
                ):
                    _start_conversion(kind, user, uploaded, input_path, preview_data)
                    return

                if output_ready:
                    streamlit.download_button(
                        "Unduh Excel",
                        data=streamlit.session_state["output_bytes"],
                        file_name=streamlit.session_state.get("output_name", "hasil.xlsx"),
                        mime=EXCEL_MIME,
                        type="primary",
                        key="konverter-download",
                    )

            if user and output_ready and streamlit.session_state.get("output_job"):
                streamlit.caption("Hasil ini tersimpan di riwayat konversi akunmu.")


def _job_done(job: dict) -> bool:
    with job["lock"]:
        return bool(job["state"].get("done"))


def _job_snapshot(job: dict) -> dict:
    with job["lock"]:
        state = job["state"]
        return {
            "percent": state.get("percent", 0),
            "message": state.get("message", ""),
            "eta": state.get("eta"),
            "eta_at": state.get("eta_at"),
            "done": bool(state.get("done")),
            "error": state.get("error"),
        }


def _rerun_progress_card() -> None:
    """Render ulang hanya fragment kartu progres, bukan seluruh halaman."""

    try:
        streamlit.rerun(scope="fragment")
    except streamlit.errors.StreamlitAPIException:
        # Fragment sedang berjalan sebagai bagian dari rerun penuh:
        # scoping fragment tidak diizinkan, lanjutkan dengan rerun penuh.
        streamlit.rerun()


@streamlit.fragment(run_every=1.0)
def _render_conversion_progress() -> None:
    job = streamlit.session_state.get(CONV_JOB_KEY)

    if not _is_active_job(job):
        return

    snapshot = _job_snapshot(job)

    if snapshot["done"]:
        streamlit.rerun(scope="app")
        return

    now = time.perf_counter()
    elapsed = now - job.get("started", now)
    cancelled = job["cancel"].is_set()
    message = snapshot["message"] or "Memproses file"

    if cancelled:
        message = "Membatalkan..."
        # Saat dibatalkan, reset tampilan waktu & persentase ke 0 lalu
        # tampilkan progress bar pembatalan.
        _render_mini_cancel_progress(job, message)
        return

    percent = snapshot["percent"]
    percent_display = max(0, min(100, int(round(percent))))

    # ETA seperti sebelum kartu mini: sisa waktu dihitung ulang tiap snapshot
    # sehingga bisa naik/turun mengikuti laporan progres konversi.
    eta = snapshot.get("eta")
    eta_at = snapshot.get("eta_at")
    display_eta = eta
    if eta is not None and eta_at is not None:
        display_eta = max(0, eta - (now - eta_at))

    eta_line = ""
    if display_eta is not None and display_eta >= 0:
        eta_line = f"± {format_interval(display_eta)} tersisa"

    # Selama konversi berjalan selalu tampilkan kartu mini: tombol Batalkan
    # + keterangan "± N menit N detik tersisa".
    _render_mini_progress_processing(job, message, percent_display, elapsed, cancelled, eta_line)

def _elapsed_html(job, elapsed) -> str:
    job_key = str(job.get("id") or job.get("job_id") or "")
    elapsed_ms = max(0, int(elapsed * 1000))
    return (
        '<p class="konverter-progress-elapsed" data-konverter-elapsed '
        f'data-konverter-job="{_escape_html(job_key)}" '
        f'data-konverter-elapsed-ms="{elapsed_ms}">berjalan {format_interval(elapsed)}</p>'
    )


def _render_full_progress(job, message, eta_line, percent, percent_display, elapsed, cancelled) -> None:
    file_label = job.get("upload_name") or job.get("output_name") or "file"

    with streamlit.container(key="konverter-progress"):
        with streamlit.container(key="konverter-progress-card"):
            streamlit.markdown(
                "<h2>Memproses file</h2>"
                f'<p class="konverter-progress-file">{_escape_html(file_label)}</p>'
                f'<p class="konverter-progress-message">{_escape_html(message)}</p>'
                f'<p class="konverter-progress-meta">{_escape_html(eta_line)}</p>'
                f'{_elapsed_html(job, elapsed)}',
                unsafe_allow_html=True,
            )
            streamlit.progress(min(1.0, max(0.0, float(percent) / 100)))
            streamlit.markdown(
                f'<p class="konverter-progress-percent">{percent_display}%</p>',
                unsafe_allow_html=True,
            )

            if cancelled:
                streamlit.caption("Membatalkan konversi...")
            else:
                with streamlit.container(
                    key="konverter-progress-actions",
                    horizontal=True,
                    horizontal_alignment="center",
                    vertical_alignment="center",
                ):
                    if streamlit.button(
                        "Jalankan di latar belakang",
                        key="konverter-progress-minimize",
                        width="stretch",
                    ):
                        job["minimized"] = True
                        _rerun_progress_card()

                    if streamlit.button(
                        "Batalkan konversi",
                        key="konverter-cancel",
                        width="stretch",
                    ):
                        _cancel_active_job(job)
                        streamlit.rerun()


def _render_mini_cancel_progress(job, message="Membatalkan...") -> None:
    """Kartu pembatalan: waktu & persentase 0, plus progress bar pembatalan."""
    file_label = job.get("upload_name") or job.get("output_name") or "file"

    with streamlit.container(key="konverter-progress-mini"):
        with streamlit.container(key="konverter-progress-mini-card"):
            streamlit.markdown(
                '<p class="konverter-progress-mini-title">Membatalkan konversi</p>'
                f'<p class="konverter-progress-mini-file">{_escape_html(file_label)}</p>'
                f'<p class="konverter-progress-mini-meta">{_escape_html(message)} · 0%</p>'
                '<p class="konverter-progress-elapsed">berjalan 0 detik</p>'
                '<div class="konverter-cancel-progress" role="progressbar" '
                'aria-label="Membatalkan konversi" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">'
                '<span class="konverter-cancel-progress-bar"></span>'
                '</div>',
                unsafe_allow_html=True,
            )


def _render_mini_progress(job, message, eta_line, percent, percent_display, elapsed, cancelled) -> None:
    file_label = job.get("upload_name") or job.get("output_name") or "file"

    with streamlit.container(key="konverter-progress-mini"):
        with streamlit.container(key="konverter-progress-mini-card"):
            parts = [
                '<p class="konverter-progress-mini-title">Konversi berjalan</p>',
                f'<p class="konverter-progress-mini-file">{_escape_html(file_label)}</p>',
                f'<p class="konverter-progress-mini-meta">{_escape_html(message)} · {percent_display}%</p>',
                f'{_elapsed_html(job, elapsed)}',
            ]
            if eta_line:
                parts.append(f'<p class="konverter-progress-mini-eta">{_escape_html(eta_line)}</p>')
            streamlit.markdown("".join(parts), unsafe_allow_html=True)
            streamlit.progress(min(1.0, max(0.0, float(percent) / 100)))

            if cancelled:
                streamlit.caption("Membatalkan...")
            else:
                if streamlit.button("Buka", key="konverter-progress-open", width="stretch"):
                    job["minimized"] = False
                    _rerun_progress_card()

                if streamlit.button("Batalkan", key="konverter-progress-cancel-mini", width="stretch"):
                    _cancel_active_job(job)
                    streamlit.rerun()


def _render_mini_progress_processing(job, message, percent_display, elapsed, cancelled, eta_line="") -> None:
    """Render mini progress card hanya dengan tombol batalkan saat konversi berlangsung."""
    file_label = job.get("upload_name") or job.get("output_name") or "file"

    with streamlit.container(key="konverter-progress-mini"):
        with streamlit.container(key="konverter-progress-mini-card"):
            parts = [
                '<p class="konverter-progress-mini-title">Konversi berjalan</p>',
                f'<p class="konverter-progress-mini-file">{_escape_html(file_label)}</p>',
                f'<p class="konverter-progress-mini-meta">{_escape_html(message)} · {percent_display}%</p>',
                f'{_elapsed_html(job, elapsed)}',
            ]
            if eta_line:
                parts.append(f'<p class="konverter-progress-mini-eta">{_escape_html(eta_line)}</p>')
            streamlit.markdown("".join(parts), unsafe_allow_html=True)
            # Nama parameternya percent_display; variabel `percent` tidak ada di fungsi ini.
            streamlit.progress(min(1.0, max(0.0, float(percent_display) / 100)))

            if cancelled:
                streamlit.caption("Membatalkan...")
            else:
                if streamlit.button("Batalkan", key="konverter-progress-cancel-mini", width="stretch"):
                    _cancel_active_job(job)
                    streamlit.rerun()


def _start_conversion(kind: str, user, uploaded, input_path, preview_data) -> None:
    session_state = streamlit.session_state
    existing = session_state.get(CONV_JOB_KEY)

    if _is_active_job(existing):
        return

    if isinstance(existing, dict):
        _cleanup_job_files(existing)

        with _ACTIVE_JOBS_LOCK:
            _ACTIVE_JOBS.pop(existing.get("id"), None)

        session_state.pop(CONV_JOB_KEY, None)
        session_state["konverter_bridge_clear"] = True

    if uploaded is None or not input_path or not preview_data:
        return

    session_state.pop("convert_error", None)
    session_state["convert_pending"] = True
    session_state["converting"] = True
    _clear_result_state()

    output_name = f"{Path(uploaded.name).stem}.xlsx"
    file_descriptor, output_path = tempfile.mkstemp(suffix=".xlsx")
    os.close(file_descriptor)

    upload_sig = _signature(uploaded)
    worker_suffix = Path(uploaded.name).suffix.lower() or ".bin"
    worker_fd, worker_input_path = tempfile.mkstemp(suffix=worker_suffix)
    os.close(worker_fd)

    try:
        shutil.copyfile(input_path, worker_input_path)
    except OSError as error:
        logger.exception("Gagal menyalin file sumber untuk konversi")

        for path in (output_path, worker_input_path):
            try:
                os.unlink(path)
            except OSError:
                pass

        session_state["converting"] = False
        session_state["convert_pending"] = False
        streamlit.error(f"Tidak dapat menyiapkan file konversi: {error}")
        return

    object_id = uuid4().hex
    job_id = None

    if user:
        try:
            source_path = store.object_path(user["id"], object_id, uploaded.name)
            store.upload_file(
                store.SOURCE_BUCKET,
                source_path,
                uploaded.getvalue(),
                uploaded.type or "application/octet-stream",
            )
            job_id = store.create_job(user["id"], kind, uploaded.name, uploaded.size, source_path)
        except Exception as error:
            logger.exception("Gagal menyimpan sumber ke riwayat (job=%s)", job_id)
            streamlit.warning(f"Gagal menyimpan sumber ke riwayat: {error}")

    job = {
        "id": object_id,
        "kind": kind,
        "user": user,
        "job_id": job_id,
        "input_path": input_path,
        "worker_input_path": worker_input_path,
        "output_path": output_path,
        "output_name": output_name,
        "upload_name": uploaded.name,
        "upload_size": uploaded.size,
        "upload_type": uploaded.type,
        "upload_sig": upload_sig,
        "owner_user_id": user["id"] if user else None,
        "minimized": False,
        "finalized": False,
        "preview": dict(preview_data),
        "object_id": object_id,
        "started": time.perf_counter(),
        "started_wall": time.time(),
        "lock": threading.Lock(),
        "cancel": threading.Event(),
        "state": {
            "percent": 0,
            "message": "Menyiapkan file",
            "eta": None,
            "eta_at": None,
            "done": False,
            "error": None,
            "finished_at": None,
        },
        "thread": None,
        "done_at": None,
    }

    def on_update(percent, message, eta, _elapsed):
        if job["cancel"].is_set():
            raise _ConversionCancelled()

        with job["lock"]:
            now = time.perf_counter()

            if eta is not None:
                job["state"]["eta"] = eta
                job["state"]["eta_at"] = now
            elif job["state"]["eta"] is not None and job["state"]["eta_at"] is not None:
                job["state"]["eta"] = max(job["state"]["eta"] - (now - job["state"]["eta_at"]), 0)
                job["state"]["eta_at"] = now

            job["state"]["percent"] = percent
            job["state"]["message"] = message

    def on_wait(_waited, position):
        if job["cancel"].is_set():
            raise _ConversionCancelled()

        with job["lock"]:
            job["state"]["message"] = f"Menunggu antrean (posisi {position})"

    reporter = ProgressReporter(on_update)
    page_count = preview_data.get("page_count") if kind == "pdf-to-excel" else None

    def conversion_worker():
        worker_error = None

        try:
            with conversion_slot(on_wait=on_wait):
                if job["cancel"].is_set():
                    raise _ConversionCancelled()

                if kind == "csv-to-excel":
                    convert_csv_to_excel(worker_input_path, output_path, reporter)
                else:
                    convert_pdf_to_excel(
                        worker_input_path,
                        output_path,
                        reporter,
                        total_pages=page_count,
                        strategy=preview_data.get("strategy"),
                    )
        except BaseException as error:
            worker_error = error
        finally:
            finished_at = time.time()

            with job["lock"]:
                job["state"]["error"] = worker_error
                job["state"]["done"] = True
                job["state"]["finished_at"] = finished_at
                job["done_at"] = finished_at

    worker = threading.Thread(target=conversion_worker, name="konverter-conversion", daemon=True)
    job["thread"] = worker

    with _ACTIVE_JOBS_LOCK:
        _ACTIVE_JOBS[job["id"]] = job

    session_state[CONV_JOB_KEY] = job
    worker.start()
    streamlit.rerun()


def _finalize_conversion(job: dict) -> None:
    session_state = streamlit.session_state

    with job["lock"]:
        if job.get("finalized"):
            return

        job["finalized"] = True

    snapshot = _job_snapshot(job)
    error = snapshot.get("error")
    cancelled = job["cancel"].is_set() or isinstance(error, _ConversionCancelled)
    kind = job.get("kind") or "pdf-to-excel"
    user = job.get("user")
    job_id = job.get("job_id")
    output_name = job.get("output_name") or "hasil.xlsx"
    preview_data = job.get("preview") or {}
    message = None
    level = "error"
    keep_result = False

    try:
        if cancelled:
            message = "Konversi dibatalkan."
            level = "warning"
            _finish_job_safe(job_id, "failed", error="Dibatalkan oleh pengguna")
        elif error is not None:
            if isinstance(error, QueueTimeout):
                level = "warning"
                message = str(error)
            elif isinstance(error, ValueError):
                level = "warning"
                message = f"Konversi gagal: {error}"
            else:
                logger.error("Konversi gagal (kind=%s, job=%s): %s", kind, job_id, error)
                message = f"Konversi gagal: {error}"

            _finish_job_safe(job_id, "failed", error=str(error))
        elif _load_result_into_session(job):
            keep_result = True
            result_bytes = session_state["output_bytes"]

            if user and job_id:
                object_id = job.get("object_id") or job["id"]
                result_name = f"{Path(output_name).stem}-{object_id[:8]}.xlsx"

                try:
                    result_path = store.object_path(user["id"], object_id, result_name)
                    store.upload_file(store.RESULT_BUCKET, result_path, result_bytes, EXCEL_MIME)
                    _finish_job_safe(
                        job_id,
                        "completed",
                        result_name=result_name,
                        result_path=result_path,
                        output_size_bytes=len(result_bytes),
                        page_count=preview_data.get("page_count") if kind == "pdf-to-excel" else None,
                        row_count=preview_data.get("row_count") if kind == "csv-to-excel" else None,
                        duration_ms=int((time.time() - job.get("started_wall", time.time())) * 1000),
                    )
                except Exception as error:
                    logger.exception("Gagal menyimpan hasil ke riwayat (job=%s)", job_id)
                    streamlit.warning(f"Hasil tidak tersimpan ke riwayat: {error}")
        else:
            message = "Konversi gagal: hasil tidak dapat dibaca."
            _finish_job_safe(job_id, "failed", error=message)
    except Exception as error:
        logger.exception("Gagal menyelesaikan konversi (job=%s)", job_id)
        message = f"Konversi gagal: {error}"
        _finish_job_safe(job_id, "failed", error=str(error))
    finally:
        thread = job.get("thread")

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

        job_page = "pdf" if kind == "pdf-to-excel" else "csv"
        finished_off_form = bool(
            keep_result and user and streamlit.session_state.get("konverter_page") != job_page
        )

        if finished_off_form:
            # Pengguna terdaftar sedang tidak di halaman form: hasil sudah
            # tersimpan di riwayat, jadi isi form dikosongkan.
            _cleanup_job_files(job)

            with _ACTIVE_JOBS_LOCK:
                _ACTIVE_JOBS.pop(job.get("id"), None)

            _clear_conversion_form(job)
            streamlit.session_state["konverter_job_notice"] = (
                "Konversi selesai dan tersimpan di riwayat. Form konversi telah dikosongkan."
            )
        elif not keep_result:
            _cleanup_job_files(job)

            with _ACTIVE_JOBS_LOCK:
                _ACTIVE_JOBS.pop(job.get("id"), None)

            if streamlit.session_state.get(CONV_JOB_KEY) is job:
                streamlit.session_state.pop(CONV_JOB_KEY, None)
                streamlit.session_state["konverter_bridge_clear"] = True

        streamlit.session_state["converting"] = False
        streamlit.session_state["convert_pending"] = False

    if message:
        _set_convert_error(kind, message, level)

    if not keep_result:
        # Rerun agar jembatan job (localStorage) dibersihkan pada run berikutnya
        # tanpa memanggil komponen dua kali dalam satu run. Pesan error tetap
        # tampil sebagai peringatan inline lewat _render_convert_error.
        streamlit.rerun()


def _sweep_stale_jobs() -> None:
    now = time.time()

    with _ACTIVE_JOBS_LOCK:
        stale = [
            job
            for job in _ACTIVE_JOBS.values()
            if job.get("done_at") and now - job["done_at"] > JOB_SWEEP_SECONDS
        ]

        for job in stale:
            _ACTIVE_JOBS.pop(job.get("id"), None)

    if not stale:
        return

    stale_ids = {job.get("id") for job in stale}

    for job in stale:
        _cleanup_job_files(job)

    session_state = streamlit.session_state
    current = session_state.get(CONV_JOB_KEY)

    if isinstance(current, dict) and current.get("id") in stale_ids:
        session_state.pop(CONV_JOB_KEY, None)
        _clear_result_state()
        session_state["konverter_bridge_clear"] = True


def _page_auth() -> None:
    _brand_row(None, back_label="← Kembali", show_login=False)

    with streamlit.container(key="konverter-hero"):
        streamlit.markdown(
            _copy_html(
                "Akun",
                "Masuk untuk menyimpan riwayat.",
                f"Login membuka batas unggahan {USER_MAX_MB} MB dan menyimpan hasil konversi di riwayat akunmu.",
            ),
            unsafe_allow_html=True,
        )

        with streamlit.container(key="konverter-panel"):
            notice = streamlit.session_state.pop("konverter_auth_notice", None)

            if notice:
                streamlit.warning(notice)

            tab_in, tab_up = streamlit.tabs(["Masuk", "Daftar"])

            with tab_in:
                email = streamlit.text_input("Email", key="konverter-sign-in-email")
                password = streamlit.text_input("Kata sandi", type="password", key="konverter-sign-in-password")

                with streamlit.container(horizontal_alignment="right"):
                    submitted = streamlit.button(
                        "Masuk", type="primary", key="konverter-sign-in-submit", width="content"
                    )

                if submitted:
                    if not email or not password:
                        streamlit.warning("Isi email dan kata sandi.")
                    else:
                        token = _set_loading(active=True, detail="Memeriksa akun...")
                        try:
                            store.sign_in(email.strip(), password)
                        except Exception as error:
                            logger.exception("Login gagal")
                            streamlit.error(_auth_error(error))
                        else:
                            streamlit.session_state["session_last_active"] = time.time()
                            streamlit.session_state.pop("konverter_auth_notice", None)
                            _navigate("home")
                        finally:
                            _set_loading(active=False)

            with tab_up:
                email = streamlit.text_input("Email baru", key="konverter-sign-up-email")
                password = streamlit.text_input("Kata sandi baru (min. 8 karakter)", type="password", key="konverter-sign-up-password")

                with streamlit.container(horizontal_alignment="right"):
                    submitted = streamlit.button(
                        "Daftar", type="primary", key="konverter-sign-up-submit", width="content"
                    )

                if submitted:
                    if not email or len(password) < 8:
                        streamlit.warning("Isi email dan kata sandi minimal 8 karakter.")
                    else:
                        token = _set_loading(active=True, detail="Membuat akun...")
                        try:
                            result = store.sign_up(email.strip(), password)
                        except Exception as error:
                            logger.exception("Pendaftaran akun gagal")
                            streamlit.error(_auth_error(error))
                        else:
                            loading.empty()

                            if result.get("needs_confirmation"):
                                streamlit.success(
                                    "Akun dibuat. Cek email untuk konfirmasi, lalu masuk di tab Masuk."
                                )
                            else:
                                streamlit.session_state["session_last_active"] = time.time()
                                streamlit.session_state.pop("konverter_auth_notice", None)
                                _navigate("home")
                        finally:
                            _set_loading(active=False)


def _auth_error(error: Exception) -> str:
    message = getattr(error, "message", None) or str(error)
    error_type = str(getattr(error, "type", "") or "")
    lower_text = message.lower()

    if (
        "name or service not known" in lower_text
        or "getaddrinfo" in lower_text
        or "errno -2" in lower_text
        or "name resolution" in lower_text
        or "nodename nor servname" in lower_text
        or "temporary failure in name resolution" in lower_text
    ):
        return (
            "Server akun tidak dapat dihubungi (DNS gagal). Periksa koneksi atau konfigurasi "
            "backend di Secrets, lalu coba lagi. Kamu tetap bisa konversi sebagai tamu."
        )
    if (
        "invalid login credentials" in lower_text
        or "user_invalid_credentials" in error_type
        or "kata sandi salah" in lower_text
    ):
        return "Email atau kata sandi salah."
    if (
        "already registered" in lower_text
        or "already exists" in lower_text
        or "sudah terdaftar" in lower_text
        or "user_already_exists" in error_type
    ):
        return "Email ini sudah terdaftar. Coba masuk."
    if "email not confirmed" in lower_text or "user_email_not_verified" in error_type:
        return "Email belum dikonfirmasi. Cek kotak masuk untuk tautan verifikasi."
    if "user_session_limit" in error_type or "session limit" in lower_text or "maximum number of sessions" in lower_text:
        return "Terlalu banyak sesi aktif. Keluar dari perangkat lain lalu coba lagi."
    if "password" in lower_text and ("short" in lower_text or "weak" in lower_text or "must be" in lower_text or "length" in lower_text):
        return "Kata sandi terlalu lemah. Gunakan minimal 8 karakter."
    return f"Gagal: {message}"


def _page_history(user) -> None:
    _brand_row(user, back_label="← Kembali ke alat", show_history=False)

    with streamlit.container(key="konverter-hero"):
        streamlit.markdown(
            _copy_html(
                "Riwayat",
                "Konversi yang kamu simpan.",
                "Hasil dapat diunduh ulang kapan saja selama masih tersimpan.",
            ),
            unsafe_allow_html=True,
        )

        with streamlit.container(key="konverter-panel"):
            feedback = streamlit.session_state.pop("konverter_history_feedback", None)
            if isinstance(feedback, dict):
                level = feedback.get("level")
                message = feedback.get("message") or ""
                if level == "error":
                    streamlit.error(message)
                elif level == "warning":
                    streamlit.warning(message)
                else:
                    streamlit.success(message)

            jobs = store.list_jobs(user["id"])

            if not jobs:
                streamlit.info("Belum ada riwayat konversi. Mulai dari halaman Alat.")
            else:
                # Tampilan tiap file tetap seperti semula; tombol aksinya
                # masing-masing berada di Collapse milik file tersebut.
                for job in jobs:
                    _render_job(job, user)


def _render_job_actions(job: dict, user) -> None:
    status = job.get("status") or "completed"
    pending_key = f"konverter-delete-pending-{job['id']}"

    # Konfirmasi hapus ditampilkan inline di dalam Collapse (lebih andal
    # daripada dialog saat dirender di dalam expander).
    if streamlit.session_state.get(pending_key):
        streamlit.markdown("Hapus konversi ini beserta filenya?")
        confirm_col, cancel_col = streamlit.columns(2)
        with confirm_col:
            if streamlit.button(
                "Ya, hapus",
                key=f"konverter-delete-confirm-{job['id']}",
                width="stretch",
                type="primary",
            ):
                try:
                    store.delete_job(user["id"], job)
                except Exception as error:
                    logger.exception("Gagal menghapus riwayat %s", job.get("id"))
                    streamlit.session_state["konverter_history_feedback"] = {
                        "level": "error",
                        "message": f"Gagal menghapus riwayat: {error}",
                    }
                else:
                    streamlit.session_state.pop(f"konverter-download-data-{job['id']}", None)
                    streamlit.session_state["konverter_history_feedback"] = {
                        "level": "success",
                        "message": "Riwayat konversi dihapus.",
                    }
                streamlit.session_state.pop(pending_key, None)
                streamlit.rerun()
        with cancel_col:
            if streamlit.button("Batal", key=f"konverter-delete-cancel-{job['id']}", width="stretch"):
                streamlit.session_state.pop(pending_key, None)
                streamlit.rerun()
    else:
        if streamlit.button("Hapus", key=f"konverter-delete-{job['id']}", width="stretch"):
            streamlit.session_state[pending_key] = True
            streamlit.rerun()

    # Jika status processing, tampilkan tombol "Konversi Ulang"
    if status == "processing":
        if streamlit.button("Konversi Ulang", key=f"konverter-retry-{job['id']}", width="stretch"):
            _retry_history_job(job, user)

    # Jika ada result_path, tampilkan tombol unduh
    if job.get("result_path"):
        download_url = store.signed_url(store.RESULT_BUCKET, job["result_path"])
        if download_url:
            streamlit.link_button("Unduh", download_url, width="stretch")
        else:
            if streamlit.button("Siapkan unduhan", key=f"konverter-download-prepare-{job['id']}", width="stretch"):
                with streamlit.spinner("Menyiapkan file..."):
                    data = store.download_bytes(store.RESULT_BUCKET, job["result_path"])
                if data:
                    streamlit.session_state[f"konverter-download-data-{job['id']}"] = data
                    streamlit.rerun()


class _RetryUpload:
    """Objek mirip file hasil unggahan untuk konversi ulang dari riwayat."""

    def __init__(self, name: str, data: bytes):
        self.name = name
        self.size = len(data)
        self.type = "application/pdf" if name.lower().endswith(".pdf") else "text/csv"
        self._data = data

    def getvalue(self) -> bytes:
        return self._data


def _retry_history_job(job: dict, user) -> None:
    """Konversi ulang dari file sumber yang tersimpan di riwayat."""
    kind = job.get("kind") or job.get("conversion_type") or "pdf-to-excel"
    if kind not in ("pdf-to-excel", "csv-to-excel"):
        kind = "pdf-to-excel" if str(kind).startswith("pdf") else "csv-to-excel"

    if _is_active_job(streamlit.session_state.get(CONV_JOB_KEY)):
        streamlit.session_state["konverter_history_feedback"] = {
            "level": "warning",
            "message": "Masih ada konversi berjalan. Selesaikan atau batalkan dulu sebelum konversi ulang.",
        }
        streamlit.rerun()
        return

    source_path = job.get("source_path")
    if not source_path:
        streamlit.session_state["konverter_history_feedback"] = {
            "level": "error",
            "message": "File sumber tidak tersedia untuk konversi ulang. Silakan unggah ulang di halaman alat.",
        }
        streamlit.rerun()
        return

    input_path = None
    try:
        with streamlit.spinner("Menyiapkan konversi ulang..."):
            data = store.download_bytes(store.SOURCE_BUCKET, source_path)
            if not data:
                raise RuntimeError(
                    "File sumber tidak dapat diambil. Silakan unggah ulang di halaman alat."
                )

            name = job.get("original_name") or ("file.pdf" if kind == "pdf-to-excel" else "file.csv")
            suffix = Path(name).suffix.lower() or (".pdf" if kind == "pdf-to-excel" else ".csv")
            fd, input_path = tempfile.mkstemp(suffix=suffix)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
            except Exception:
                try:
                    os.unlink(input_path)
                except OSError:
                    pass
                input_path = None
                raise

            stat = Path(input_path).stat()
            preview_data = _cached_preview(kind, input_path, stat.st_size, stat.st_mtime_ns)
            if not preview_data:
                raise RuntimeError("Pratinjau file sumber gagal dibaca.")
    except Exception as error:
        logger.exception("Gagal menyiapkan konversi ulang dari riwayat %s", job.get("id"))
        if input_path:
            try:
                os.unlink(input_path)
            except OSError:
                pass
        streamlit.session_state["konverter_history_feedback"] = {
            "level": "error",
            "message": f"Gagal konversi ulang: {error}",
        }
        streamlit.rerun()
        return

    streamlit.session_state["konverter_page"] = "pdf" if kind == "pdf-to-excel" else "csv"
    _start_conversion(kind, user, _RetryUpload(name, data), input_path, preview_data)


def _render_job(job: dict, user) -> None:
    status = job.get("status") or "completed"
    created = (job.get("created_at") or "")[:19].replace("T", " ")
    facts = [created, _format_bytes(job.get("source_size_bytes") or 0)]
    if job.get("page_count"):
        facts.append(f"{job['page_count']} halaman")
    if job.get("row_count"):
        facts.append(f"{job['row_count']} baris")

    status_classes = {
        "completed": "bg-konverter-success-soft text-konverter-success",
        "processing": "bg-konverter-warn-soft text-konverter-warn",
        "failed": "bg-konverter-danger-soft text-konverter-danger",
    }.get(status, "bg-konverter-th text-konverter-muted")

    streamlit.markdown(
        '<div class="flex flex-wrap items-center gap-2.5 py-3">'
        f'<span class="rounded-full px-2.5 py-[5px] text-[0.72rem] font-black tracking-[0.03em] '
        f'{status_classes}">{_escape_html(_status_label(status))}</span>'
        f'<span class="font-extrabold text-konverter-ink [overflow-wrap:anywhere]">'
        f'{_escape_html(job.get("original_name") or "-")}</span>'
        f'<span class="text-[0.84rem] font-bold text-konverter-muted">'
        f'{" · ".join(_escape_html(item) for item in facts)}</span>'
        "</div>",
        unsafe_allow_html=True,
    )

    if status != "completed" and job.get("error"):
        streamlit.caption(f"Alasan: {job['error']}")

    # Tombol per file di Collapse sendiri; tampilan di atas tidak berubah.
    with streamlit.expander("Aksi", expanded=False):
        _render_job_actions(job, user)


def _render_download(job: dict) -> None:
    if not job.get("result_path"):
        streamlit.caption("Hasil tidak tersedia")
        return

    download_url = store.signed_url(store.RESULT_BUCKET, job["result_path"])

    if download_url:
        streamlit.link_button("Unduh", download_url, width="stretch")
        return

    cache_key = f"konverter-download-data-{job['id']}"
    data = streamlit.session_state.get(cache_key)

    if not data:
        if streamlit.button("Siapkan unduhan", key=f"konverter-download-prepare-{job['id']}", width="stretch"):
            with streamlit.spinner("Menyiapkan file..."):
                data = store.download_bytes(store.RESULT_BUCKET, job["result_path"])

            if data:
                streamlit.session_state[cache_key] = data
                streamlit.rerun()
            else:
                streamlit.caption("Hasil tidak dapat diambil")
        return

    streamlit.download_button(
        "Unduh",
        data=data,
        file_name=job.get("result_name") or "hasil.xlsx",
        mime=EXCEL_MIME,
        key=f"konverter-download-button-{job['id']}",
        width="stretch",
    )


if __name__ == "__main__":
    _sweep_stale_jobs()
    user = _apply_session_bridge(_boot_user())

    if user:
        if _session_is_idle():
            _end_session(
                f"Sesi berakhir karena tidak aktif selama {_session_idle_text()}. Silakan masuk lagi."
            )

        try:
            user = store.ensure_session()
        except Exception:
            logger.exception("Gagal memperbarui sesi login")
            user = store.current_user()

        if user is None:
            _end_session("Sesi login sudah berakhir. Silakan masuk lagi.")

        streamlit.session_state["session_last_active"] = time.time()
        session_token = _session_refresh_token(user)

        if session_token and session_token != streamlit.session_state.get("session_pushed_token"):
            streamlit.session_state["session_pushed_token"] = session_token
            streamlit.rerun()

    if user is None and streamlit.session_state.get("konverter_page") == "history":
        streamlit.session_state["konverter_page"] = "auth"

    _run_job_bridge(user)
    _finalize_pending_job()

    notice = streamlit.session_state.pop("konverter_job_notice", None)

    if notice:
        streamlit.warning(notice)

    page = streamlit.session_state.setdefault("konverter_page", "home")
    limit_mb = USER_MAX_MB if user else GUEST_MAX_MB

    if page in ("pdf", "csv"):
        _page_tool("pdf-to-excel" if page == "pdf" else "csv-to-excel", user, limit_mb)
    elif page == "history":
        _page_history(user)
    elif page == "auth":
        if not store.is_configured():
            streamlit.info(
                "Login belum dikonfigurasi. Isi blok `[supabase]` atau `[appwrite]` di "
                "`.streamlit/secrets.toml` untuk mengaktifkannya."
            )
        else:
            _page_auth()
    else:
        _page_home(user, limit_mb)

    _render_conversion_progress()

    # Penanda akhir run: spinner overlay baru dilepas setelah halaman selesai
    # diproses penuh, bukan berdasarkan timer tetap.
    run_token = uuid4().hex
    streamlit.iframe(
        f"<script>window.parent.__konverterRunToken = '{run_token}';</script>",
        height=1,
        alt="konverter-run-token",
    )

    # Token run di atas dipakai loading_indicator.js untuk melepas overlay.
