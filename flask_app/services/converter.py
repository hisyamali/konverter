import csv
import math
import os
import re
import time
import weakref
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, TimeoutError, as_completed
from concurrent.futures.process import BrokenProcessPool
from decimal import Decimal, InvalidOperation

import pandas
import pdfplumber
from flask import current_app, has_app_context

from flask_app.services import concurrency, xlsx_writer
from pdf_worker import (
    FAST_WORDS_AVAILABLE,
    PDF_TABLE_SETTINGS,
    TEXT_HEADER,
    _extract_chunk_task,
    _extract_text_chunk_task,
    _extract_text_page,
    _init_pdf_worker,
    _init_text_worker,
    _iter_pages,
    _open_text_document,
    _page_tables,
    _page_words,
)

try:
    import psutil
except ImportError:
    psutil = None


def _get_memory_usage_mb():
    if psutil is None:
        return None
    try:
        process = psutil.Process(os.getpid())
        memory_info = process.memory_info()
        return round(memory_info.rss / 1024 / 1024, 1)
    except Exception:
        return None


def _get_system_memory_percent():
    if psutil is None:
        return None
    try:
        return psutil.virtual_memory().percent
    except Exception:
        return None


def _log_milestone(milestone, **context):
    if has_app_context():
        current_app.logger.info(f"Conversion {milestone}", extra={"context": context})


def _log_warning(message, **context):
    if has_app_context():
        current_app.logger.warning(message, extra={"context": context})


def _log_error(error, **context):
    if has_app_context():
        current_app.logger.error(
            "Conversion error",
            extra={"context": {"error": str(error), "error_type": type(error).__name__, **context}},
            exc_info=True,
        )


def _physical_core_count():
    try:
        if os.name != "nt":
            return None

        import ctypes

        class SystemLogicalProcessorInformation(ctypes.Structure):
            _fields_ = [
                ("ProcessorMask", ctypes.c_size_t),
                ("Relationship", ctypes.c_int),
                ("Reserved", ctypes.c_ubyte * 16),
            ]

        get_info = ctypes.windll.kernel32.GetLogicalProcessorInformation
        line_length = ctypes.c_ulong(0)
        get_info(None, ctypes.byref(line_length))

        if line_length.value <= 0:
            return None

        count = line_length.value // ctypes.sizeof(SystemLogicalProcessorInformation)
        buffer = (SystemLogicalProcessorInformation * count)()

        if not get_info(buffer, ctypes.byref(line_length)):
            return None

        cores = sum(1 for item in buffer if item.Relationship == 0)
        return cores or None
    except Exception:
        return None


def _physical_cores():
    detected_core_count = _physical_core_count()

    if detected_core_count:
        return detected_core_count

    logical_cpu_count = os.cpu_count() or 1
    return max(1, logical_cpu_count // 2)


PARALLEL_MIN_PAGES = int(os.environ.get("KONVERTER_MIN_PARALLEL_PAGES", "60"))
PARALLEL_MAX_WORKERS_CAP = int(os.environ.get("KONVERTER_MAX_WORKERS_CAP", "8"))
PARALLEL_CHUNK_PAGES = int(os.environ.get("KONVERTER_CHUNK_PAGES", "10"))
PARALLEL_MAX_TASKS_PER_CHILD = int(os.environ.get("KONVERTER_TASKS_PER_CHILD", "32"))
TEXT_PARALLEL_MIN_PAGES = int(
    os.environ.get("KONVERTER_TEXT_MIN_PARALLEL_PAGES", "1000" if FAST_WORDS_AVAILABLE else str(PARALLEL_MIN_PAGES))
)
PARALLEL_STALL_REPORT_SECONDS = 45
PARALLEL_DEGRADE_SECONDS = 90
PARALLEL_MEMORY_GB_PER_WORKER = float(os.environ.get("KONVERTER_MEM_GB_PER_WORKER", "0.15"))
PARALLEL_MEMORY_RESERVE_GB = float(os.environ.get("KONVERTER_MEM_RESERVE_GB", "0.4"))
PARALLEL_MEMORY_FLOOR_GB = float(os.environ.get("KONVERTER_MEM_FLOOR_GB", "0.35"))

PROGRESS_PAGE_STEP = int(os.environ.get("KONVERTER_PROGRESS_PAGE_STEP", "5"))
WRITE_PROGRESS_ROW_STEP = int(os.environ.get("KONVERTER_WRITE_PROGRESS_ROWS", "0") or "0")

_workers_override = int(os.environ.get("KONVERTER_MAX_WORKERS", "0") or "0")
PARALLEL_MAX_WORKERS = (
    _workers_override
    if _workers_override > 0
    else min(_physical_cores(), PARALLEL_MAX_WORKERS_CAP)
)


def convert_csv_to_excel(input_path, output_path, progress=None):
    memory_start_mb = _get_memory_usage_mb()
    _log_milestone("reading", input_path=input_path, memory_mb=memory_start_mb)
    _report_progress(progress, 12, "Membaca file CSV")
    dataframe = _read_csv(input_path)

    if dataframe.empty:
        raise ValueError("File CSV tidak memiliki data.")

    _log_milestone("normalize", rows=len(dataframe), columns=list(dataframe.columns))
    _report_progress(progress, 70, "Menyusun kolom data")

    _normalize_nominal_values(dataframe, progress, (70, 84))

    _log_milestone("write", rows=len(dataframe))
    _report_progress(progress, 86, "Menulis file Excel")
    _write_excel(dataframe, output_path, progress=progress, percent_range=(86, 99))

    memory_end_mb = _get_memory_usage_mb()
    _log_milestone("done", output_path=output_path, memory_mb=memory_end_mb, memory_delta_mb=round(memory_end_mb - memory_start_mb, 1) if memory_start_mb and memory_end_mb else None)
    _report_progress(progress, 100, "Selesai")


def _write_excel(dataframe, output_path, sheet_name="Sheet1", include_header=True, progress=None, percent_range=None):
    total_rows = len(dataframe)
    reporting = progress is not None and percent_range is not None and total_rows > 0
    start_percent = end_percent = 0
    step = 0

    if reporting:
        start_percent, end_percent = percent_range
        step = WRITE_PROGRESS_ROW_STEP or max(1, total_rows // 200)

    def on_row(index):
        percent = start_percent + int(round((end_percent - start_percent) * index / total_rows))
        _report_progress(progress, percent, "Menulis file Excel")

    xlsx_writer.write_xlsx(
        dataframe.itertuples(index=False, name=None),
        output_path,
        columns=list(dataframe.columns) if include_header else None,
        sheet_name=sheet_name,
        on_row=on_row if reporting else None,
        progress_step=step,
    )

    if reporting:
        _report_progress(progress, end_percent, "Menulis file Excel")


def convert_pdf_to_excel(input_path, output_path, progress=None, total_pages=None, strategy=None):
    memory_start_mb = _get_memory_usage_mb()
    system_memory_start_percent = _get_system_memory_percent()

    if strategy is None:
        strategy = _detect_pdf_strategy(input_path)

    _log_milestone("reading", input_path=input_path, total_pages=total_pages, memory_mb=memory_start_mb, system_memory_percent=system_memory_start_percent, strategy=strategy)

    if total_pages is None:
        _report_progress(progress, 6, "Membuka file PDF")

    if strategy == "lines":
        builder = _RowBuilder()
        _collect_pdf_tables(input_path, progress, total_pages, builder.add_tables)
        rows = builder.rows
    else:
        rows = []
        _collect_text_rows(input_path, progress, total_pages, rows.extend)
        if rows:
            rows = [list(TEXT_HEADER)] + rows

    if not rows:
        raise ValueError("Tidak ada tabel yang bisa dibaca dari PDF.")

    memory_after_read_mb = _get_memory_usage_mb()
    _log_milestone("normalize", rows=len(rows), columns=None, memory_mb=memory_after_read_mb, memory_delta_mb=round(memory_after_read_mb - memory_start_mb, 1) if memory_start_mb and memory_after_read_mb else None, strategy=strategy)
    _report_progress(progress, 86, "Menyusun kolom data")

    _normalize_table(rows)
    dataframe = pandas.DataFrame(rows)
    _normalize_nominal_values(dataframe, progress, (86, 92))

    _log_milestone("write", rows=len(dataframe), columns=list(dataframe.columns))
    _report_progress(progress, 93, "Menulis file Excel")
    _write_excel(dataframe, output_path, sheet_name="Data", include_header=False, progress=progress, percent_range=(93, 99))

    memory_end_mb = _get_memory_usage_mb()
    system_memory_end_percent = _get_system_memory_percent()
    _log_milestone("done", output_path=output_path, rows=len(dataframe), memory_mb=memory_end_mb, memory_delta_mb=round(memory_end_mb - memory_start_mb, 1) if memory_start_mb and memory_end_mb else None, system_memory_percent=system_memory_end_percent, strategy=strategy)
    _report_progress(progress, 100, "Selesai")


def _collect_pdf_tables(input_path, progress, total_pages, on_tables):
    if total_pages is None:
        total_pages = _count_pages(input_path)

    worker_count, use_pool = _plan_read(total_pages)

    _report_progress(progress, 8, f"Halaman 0 dari halaman {total_pages}")

    if not use_pool:
        _read_pages_sequential(input_path, total_pages, progress, on_tables)
        return

    _read_chunks_parallel(input_path, _build_chunks(total_pages), worker_count, total_pages, progress, on_tables)


def _count_pages(input_path):
    document = _open_text_document(input_path)

    try:
        return _document_page_count(document)
    finally:
        document.close()


def _document_page_count(document):
    page_count = getattr(document, "page_count", None)

    if isinstance(page_count, int):
        return page_count

    page_list = getattr(document, "pages", None)

    if isinstance(page_list, list):
        return len(page_list)

    return len(document)


def _worker_count(total_pages, minimum=PARALLEL_MIN_PAGES):
    if total_pages <= minimum:
        return 0

    logical_cpu_count = os.cpu_count() or 1
    worker_count = min(logical_cpu_count, PARALLEL_MAX_WORKERS)
    available_memory_gb = _available_memory_gb()

    if available_memory_gb is not None:
        workers_by_memory = int((available_memory_gb - PARALLEL_MEMORY_RESERVE_GB) / PARALLEL_MEMORY_GB_PER_WORKER)
        worker_count = min(worker_count, max(workers_by_memory, 1))

    return max(1, worker_count)


def _spawn_allowed():
    available_memory_gb = _available_memory_gb()

    if available_memory_gb is None:
        return True

    return available_memory_gb >= PARALLEL_MEMORY_RESERVE_GB + PARALLEL_MEMORY_GB_PER_WORKER


def _plan_read(total_pages, minimum=PARALLEL_MIN_PAGES):
    if not _spawn_allowed():
        return 1, False

    base_worker_count = _worker_count(total_pages, minimum)
    other_conversions_running = concurrency.active_conversions() > 1

    if base_worker_count <= 1:
        return (1, True) if other_conversions_running else (1, False)

    return max(1, concurrency.worker_budget(base_worker_count)), True


def _memory_pressure():
    available_memory_gb = _available_memory_gb()
    return available_memory_gb is not None and available_memory_gb < PARALLEL_MEMORY_FLOOR_GB


def _available_memory_gb():
    try:
        if os.name == "nt":
            import ctypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("length", ctypes.c_ulong),
                    ("memory_load", ctypes.c_ulong),
                    ("total_phys", ctypes.c_ulonglong),
                    ("avail_phys", ctypes.c_ulonglong),
                    ("total_page_file", ctypes.c_ulonglong),
                    ("avail_page_file", ctypes.c_ulonglong),
                    ("total_virtual", ctypes.c_ulonglong),
                    ("avail_virtual", ctypes.c_ulonglong),
                    ("avail_ext_virtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.length = ctypes.sizeof(MemoryStatusEx)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return status.avail_phys / (1024 ** 3)

        if os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo", "r", encoding="utf-8") as memory_info_file:
                for line in memory_info_file:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) / (1024 ** 2)

        return None
    except Exception:
        return None


def _build_chunks(total_pages):
    return [
        (start, min(start + PARALLEL_CHUNK_PAGES, total_pages))
        for start in range(0, total_pages, PARALLEL_CHUNK_PAGES)
    ]


def _read_pages_sequential(input_path, total_pages, progress, on_tables, start=0):
    pages_read_count = start

    with pdfplumber.open(input_path) as pdf:
        for page in pdf.pages[start:]:
            on_tables(_page_tables(page))
            pages_read_count += 1
            _report_progress(progress, _percent_from_pages(pages_read_count, total_pages), _status_message(pages_read_count, total_pages))


def _read_chunks_parallel(input_path, chunks, worker_count, total_pages, progress, on_tables):
    chunk_end = dict(chunks)
    buffered_chunks = {}
    next_expected_page = 0
    pages_read_count = 0
    last_success_time = time.monotonic()
    is_degraded = False
    degrade_reason = None

    process_executor = ProcessPoolExecutor(
        max_workers=worker_count,
        initializer=_init_pdf_worker,
        initargs=(str(input_path),),
        max_tasks_per_child=PARALLEL_MAX_TASKS_PER_CHILD,
    )
    submitted_futures = {process_executor.submit(_extract_chunk_task, chunk): chunk for chunk in chunks}
    pending_futures = set(submitted_futures)

    try:
        while pending_futures and not is_degraded:
            try:
                for future in as_completed(pending_futures, timeout=PARALLEL_STALL_REPORT_SECONDS):
                    chunk_start, chunk_tables = future.result()
                    buffered_chunks[chunk_start] = chunk_tables
                    chunk_start, chunk_stop = submitted_futures[future]
                    pages_read_count += chunk_stop - chunk_start
                    pending_futures.remove(future)
                    last_success_time = time.monotonic()

                    while next_expected_page in buffered_chunks:
                        on_tables(buffered_chunks.pop(next_expected_page))
                        next_expected_page = chunk_end[next_expected_page]

                    _report_progress(progress, _percent_from_pages(pages_read_count, total_pages), _status_message(pages_read_count, total_pages))

                    if _memory_pressure():
                        is_degraded = True
                        degrade_reason = "memori menipis"
                        break
            except TimeoutError:
                stalled_seconds = int(time.monotonic() - last_success_time)
                _report_progress(
                    progress,
                    _percent_from_pages(pages_read_count, total_pages),
                    f"{_status_message(pages_read_count, total_pages)} — pembacaan melambat (±{stalled_seconds} detik), tetap berjalan",
                )

                if stalled_seconds >= PARALLEL_DEGRADE_SECONDS:
                    is_degraded = True
                    degrade_reason = "pembacaan melambat"
    except BrokenProcessPool as error:
        _abort_executor(process_executor, pending_futures)
        _log_error(error, stage="parallel_read", total_pages=total_pages, pages_read=pages_read_count)
        raise RuntimeError("Proses pembacaan PDF terhenti. Silakan coba lagi.")
    except Exception as error:
        _abort_executor(process_executor, pending_futures)
        _log_error(error, stage="parallel_read", total_pages=total_pages, pages_read=pages_read_count)
        raise
    else:
        if is_degraded:
            _abort_executor(process_executor, pending_futures)
        else:
            process_executor.shutdown(wait=True)

    if is_degraded:
        if degrade_reason == "memori menipis":
            message = f"{_status_message(next_expected_page, total_pages)} — memori menipis, beralih ke mode hemat (satu-per-satu)"
        else:
            message = f"{_status_message(next_expected_page, total_pages)} — beralih ke mode satu-per-satu agar pasti selesai"

        _log_warning("Conversion degraded", reason=degrade_reason, next_expected=next_expected_page, total_pages=total_pages)
        _report_progress(progress, _percent_from_pages(next_expected_page, total_pages), message)
        _read_pages_sequential(input_path, total_pages, progress, on_tables, start=next_expected_page)


def _abort_executor(process_executor, pending_futures):
    for future in pending_futures:
        future.cancel()

    try:
        process_executor.shutdown(wait=False, cancel_futures=True)
    except ValueError:
        pass


def _detect_pdf_strategy(input_path):
    try:
        with pdfplumber.open(input_path) as pdf:
            return _strategy_from_document(pdf)
    except Exception:
        return "lines"


def _strategy_from_document(pdf):
    if not pdf.pages:
        return "lines"

    preview_tables = pdf.pages[0].extract_tables(PDF_TABLE_SETTINGS)
    data_rows = 0

    if preview_tables:
        for table in preview_tables:
            if table:
                data_rows += max(len(table) - 1, 0)

    return "lines" if data_rows >= 1 else "text"


def _read_text_pages_sequential(input_path, total_pages, progress, on_rows, start=0):
    pages_read_count = start
    document = _open_text_document(input_path)

    try:
        for page in _iter_pages(document, start):
            on_rows(_extract_text_page(page))
            pages_read_count += 1
            _report_progress(progress, _percent_from_pages(pages_read_count, total_pages), _status_message(pages_read_count, total_pages))
    finally:
        document.close()


def _read_text_chunks_parallel(input_path, chunks, worker_count, total_pages, progress, on_rows):
    chunk_end = dict(chunks)
    buffered_chunks = {}
    next_expected_page = 0
    pages_read_count = 0
    last_success_time = time.monotonic()
    is_degraded = False
    degrade_reason = None

    process_executor = ProcessPoolExecutor(
        max_workers=worker_count,
        initializer=_init_text_worker,
        initargs=(str(input_path),),
        max_tasks_per_child=PARALLEL_MAX_TASKS_PER_CHILD,
    )
    submitted_futures = {process_executor.submit(_extract_text_chunk_task, chunk): chunk for chunk in chunks}
    pending_futures = set(submitted_futures)

    try:
        while pending_futures and not is_degraded:
            try:
                for future in as_completed(pending_futures, timeout=PARALLEL_STALL_REPORT_SECONDS):
                    chunk_start, chunk_rows = future.result()
                    buffered_chunks[chunk_start] = chunk_rows
                    chunk_start_key, chunk_stop = submitted_futures[future]
                    pages_read_count += chunk_stop - chunk_start_key
                    pending_futures.remove(future)
                    last_success_time = time.monotonic()

                    while next_expected_page in buffered_chunks:
                        on_rows(buffered_chunks.pop(next_expected_page))
                        next_expected_page = chunk_end[next_expected_page]

                    _report_progress(progress, _percent_from_pages(pages_read_count, total_pages), _status_message(pages_read_count, total_pages))

                    if _memory_pressure():
                        is_degraded = True
                        degrade_reason = "memori menipis"
                        break
            except TimeoutError:
                stalled_seconds = int(time.monotonic() - last_success_time)
                _report_progress(
                    progress,
                    _percent_from_pages(pages_read_count, total_pages),
                    f"{_status_message(pages_read_count, total_pages)} — pembacaan melambat (±{stalled_seconds} detik), tetap berjalan",
                )

                if stalled_seconds >= PARALLEL_DEGRADE_SECONDS:
                    is_degraded = True
                    degrade_reason = "pembacaan melambat"
    except BrokenProcessPool:
        _abort_executor(process_executor, pending_futures)
        raise RuntimeError("Proses pembacaan PDF terhenti. Silakan coba lagi.")
    except Exception as error:
        _abort_executor(process_executor, pending_futures)
        _log_error(error, stage="parallel_text_read", total_pages=total_pages, pages_read=pages_read_count)
        raise
    else:
        if is_degraded:
            _abort_executor(process_executor, pending_futures)
        else:
            process_executor.shutdown(wait=True)

    if is_degraded:
        if degrade_reason == "memori menipis":
            message = f"{_status_message(next_expected_page, total_pages)} — memori menipis, beralih ke mode hemat (satu-per-satu)"
        else:
            message = f"{_status_message(next_expected_page, total_pages)} — beralih ke mode satu-per-satu agar pasti selesai"

        _log_warning("Conversion degraded", reason=degrade_reason, next_expected=next_expected_page, total_pages=total_pages)
        _report_progress(progress, _percent_from_pages(next_expected_page, total_pages), message)
        _read_text_pages_sequential(input_path, total_pages, progress, on_rows, start=next_expected_page)


def _collect_text_rows(input_path, progress, total_pages, on_rows):
    if total_pages is None:
        total_pages = _count_pages(input_path)

    worker_count, use_pool = _plan_read(total_pages, TEXT_PARALLEL_MIN_PAGES)

    _report_progress(progress, 8, f"Halaman 0 dari halaman {total_pages}")

    if not use_pool:
        _read_text_pages_sequential(input_path, total_pages, progress, on_rows)
        return

    _read_text_chunks_parallel(input_path, _build_chunks(total_pages), worker_count, total_pages, progress, on_rows)


def _percent_from_pages(pages_read_count, total_pages):
    return 8 + int(76 * pages_read_count / max(total_pages, 1))


def _status_message(pages_read_count, total_pages):
    return f"Halaman {pages_read_count} dari halaman {total_pages}"


_PAGE_STATUS_PATTERN = re.compile(r"^Halaman (\d+) dari halaman (\d+)$")
_progress_state = weakref.WeakKeyDictionary()


def _should_report_pages(progress, page_list):
    try:
        last_reported_pages = _progress_state.get(progress)
    except TypeError:
        return True

    if last_reported_pages is not None and page_list - last_reported_pages < PROGRESS_PAGE_STEP:
        return False

    try:
        _progress_state[progress] = page_list
    except TypeError:
        pass

    return True


def _report_progress(progress, percent, message):
    if progress is None:
        return

    matched_pattern = _PAGE_STATUS_PATTERN.match(message) if message else None

    if matched_pattern and not _should_report_pages(progress, int(matched_pattern.group(1))):
        return

    progress(percent, message)


PREVIEW_SAMPLE_ROWS = 10
PREVIEW_PDF_TABLE_ROWS = 5


def preview_csv_file(path):
    dataframe = _read_csv(path)

    if dataframe.empty:
        raise ValueError("File CSV tidak memiliki data.")

    headers = [str(column) for column in dataframe.columns]
    sample = dataframe.head(PREVIEW_SAMPLE_ROWS)

    return {
        "row_count": len(dataframe),
        "column_count": len(headers),
        "headers": headers,
        "sample_rows": [_json_rows(row) for row in sample.itertuples(index=False, name=None)],
    }


PREVIEW_TIMED_PAGES = 5


def preview_pdf_file(path):
    detection_document = pdfplumber.open(path)
    document = detection_document

    try:
        try:
            strategy = _strategy_from_document(detection_document)
        except Exception:
            strategy = "lines"

        lines_mode = strategy == "lines"

        if not lines_mode:
            document = _open_text_document(path)

        page_count = _document_page_count(document)

        if page_count == 0:
            raise ValueError("Tidak ada halaman yang bisa dibaca dari PDF.")

        first_page = document.pages[0] if lines_mode else document[0]

        sample_rows = []
        if lines_mode:
            preview_tables = first_page.extract_tables(PDF_TABLE_SETTINGS)
            if preview_tables:
                for row in preview_tables[0][:PREVIEW_PDF_TABLE_ROWS]:
                    sample_rows.append(
                        [(cell or "").strip() if cell else "" for cell in row]
                    )
        else:
            for row in _extract_text_page(first_page)[:PREVIEW_PDF_TABLE_ROWS]:
                sample_rows.append([str(cell) for cell in row])

        if page_count > 1:
            page_count_timed = min(PREVIEW_TIMED_PAGES, page_count)
            start = min(page_count // 2, page_count - page_count_timed)
            timed_start = time.perf_counter()
            timed_pages = 0

            for index in range(start, start + page_count_timed):
                try:
                    if lines_mode:
                        document.pages[index].extract_tables(PDF_TABLE_SETTINGS)
                    else:
                        _page_words(document[index])
                except Exception:
                    continue

                timed_pages += 1

            elapsed_sample = time.perf_counter() - timed_start
            per_page_seconds = elapsed_sample / max(timed_pages, 1)
        else:
            timed_pages = 0
            per_page_seconds = 0.0
    finally:
        if document is not detection_document:
            document.close()
        detection_document.close()

    return {
        "page_count": page_count,
        "sample_rows": sample_rows,
        "estimated_seconds": int(round(per_page_seconds * page_count)) if timed_pages else 0,
        "strategy": strategy,
    }


def _json_rows(row):
    return [_json_value(value) for value in row]


def _json_value(value):
    if value is None:
        return None

    if hasattr(value, "item"):
        value = value.item()

    if isinstance(value, bool):
        return value

    if isinstance(value, int):
        return value

    if isinstance(value, float):
        return value if math.isfinite(value) else None

    return str(value)


def _read_csv(input_path):
    lines = _read_text_lines(input_path)
    header_index, delimiter, columns, expected = _find_table_header(lines)

    if header_index is not None and not (
        header_index == 0 and _is_uniform_table(lines, delimiter, expected)
    ):
        return _build_aligned_table(lines, header_index, delimiter, columns)

    try:
        return _read_generic_csv(input_path, delimiter)
    except Exception:
        if header_index is None:
            raise

        return _build_aligned_table(lines, header_index, delimiter, columns)


def _build_aligned_table(lines, header_index, delimiter, columns):
    rows = []
    column_count = len(columns)

    for line in lines[header_index + 1:]:
        if not line.strip():
            continue

        row = _split_csv_line(line, delimiter)
        row = _fit_csv_row(row, column_count)

        if any(cell.strip() for cell in row):
            rows.append(row)

    return pandas.DataFrame(rows, columns=columns)


def _read_generic_csv(input_path, delimiter=None):
    if not _has_content(input_path):
        return pandas.DataFrame()

    if delimiter is None:
        delimiter = _sniff_delimiter(input_path)

    if delimiter is not None:
        try:
            return pandas.read_csv(input_path, sep=delimiter, engine="c")
        except Exception:
            try:
                return pandas.read_csv(input_path, sep=delimiter, engine="c", encoding="latin-1")
            except Exception:
                pass

    try:
        return pandas.read_csv(input_path, sep=None, engine="python")
    except UnicodeDecodeError:
        return pandas.read_csv(input_path, sep=None, engine="python", encoding="latin-1")


def _has_content(input_path):
    whitespace = b"\x00\r\n\t "
    try:
        with open(input_path, "rb") as file_handle:
            while True:
                chunk = file_handle.read(65536)

                if not chunk:
                    return False

                if any(byte not in whitespace for byte in chunk):
                    return True
    except OSError:
        return True


def _sniff_delimiter(input_path):
    try:
        with open(input_path, "rb") as file_handle:
            sample = file_handle.read(8192)
    except OSError:
        return None

    text = None

    for encoding in ("utf-8-sig", "latin-1"):
        try:
            text = sample.decode(encoding)
            break
        except UnicodeDecodeError:
            continue

    if text is None:
        text = sample.decode("latin-1", errors="replace")

    comma_count = 0
    semicolon_count = 0

    for line in text.splitlines():
        stripped = line.strip()

        if not stripped:
            continue

        comma_count += _count_unquoted(stripped, ",")
        semicolon_count += _count_unquoted(stripped, ";")

    if comma_count == 0 and semicolon_count == 0:
        return None

    if comma_count == semicolon_count:
        return None

    return "," if comma_count > semicolon_count else ";"


def _count_unquoted(line, character):
    count = 0
    in_quotes = False
    index = 0
    line_length = len(line)

    while index < line_length:
        current = line[index]

        if current == '"':
            if in_quotes and index + 1 < line_length and line[index + 1] == '"':
                index += 2
                continue

            in_quotes = not in_quotes
        elif current == character and not in_quotes:
            count += 1

        index += 1

    return count


def _read_text_lines(input_path):
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            with open(input_path, encoding=encoding, newline="") as file_handle:
                return file_handle.read().splitlines()
        except UnicodeDecodeError:
            continue

    return []


def _find_table_header(lines):
    window = [
        (index, line)
        for index, line in enumerate(lines[:CSV_HEADER_SCAN_LINES])
        if line.strip()
    ]

    if not window:
        return None, None, None, None

    best = None

    for delimiter in CSV_DELIMITERS:
        parsed = [_split_csv_line(line, delimiter) for _, line in window]
        counts = [len(cells) for cells in parsed]
        expected, occurrences = Counter(counts).most_common(1)[0]

        if expected < 2:
            continue

        score = (occurrences, expected)

        if best is None or score > best[0]:
            best = (score, delimiter, parsed, expected)

    if best is None:
        return None, None, None, None

    _, delimiter, parsed, expected = best

    for index, cells in enumerate(parsed):
        if len(cells) == expected and _looks_like_header(cells):
            return window[index][0], delimiter, cells, expected

    for index, cells in enumerate(parsed):
        if _looks_like_header(cells):
            return window[index][0], delimiter, cells, expected

    for index, cells in enumerate(parsed):
        if len(cells) == expected:
            return window[index][0], delimiter, cells, expected

    return None, None, None, None


def _looks_like_header(cells):
    if len(cells) < 2 or not all(cell.strip() for cell in cells):
        return False

    return not any(_HEADER_DIGIT.search(cell) for cell in cells)


def _is_uniform_table(lines, delimiter, expected):
    for line in lines[:CSV_HEADER_SCAN_LINES]:
        if not line.strip():
            continue

        if len(_split_csv_line(line, delimiter)) != expected:
            return False

    return True


def _split_csv_line(line, delimiter):
    try:
        return next(csv.reader([line], delimiter=delimiter))
    except (csv.Error, StopIteration):
        return [line]


def _fit_csv_row(row, column_count):
    row = [cell.strip() for cell in row]

    if len(row) == column_count:
        return row

    if len(row) > column_count and column_count >= 3:
        fixed_tail_count = column_count - 2
        description = " ".join(cell for cell in row[1:-fixed_tail_count] if cell).strip()
        return [row[0], description, *row[-fixed_tail_count:]]

    return row + [""] * (column_count - len(row))


class _RowBuilder:

    def __init__(self):
        self.header = None
        self.rows = []

    def add_tables(self, tables):
        for table in tables:
            if not table:
                continue

            if self.header is None:
                self.header = table[0]
                self.rows.extend(table)
            elif _same_row(table[0], self.header):
                self.rows.extend(table[1:])
            else:
                self.rows.extend(table)


def _append_table_without_duplicate_header(table, header, rows):
    current_header = table[0]

    if header is None:
        rows.extend(table)
        return current_header, rows

    if _same_row(current_header, header):
        rows.extend(table[1:])
    else:
        rows.extend(table)

    return header, rows


def _same_row(first_row, second_row):
    return _normalize_row(first_row) == _normalize_row(second_row)


def _normalize_row(row):
    return [" ".join(cell.lower().split()) for cell in row]


def _normalize_table(table):
    max_columns = max(len(row) for row in table)

    for row in table:
        missing = max_columns - len(row)

        if missing:
            row.extend([""] * missing)

    return table


_SIMPLE_INTEGER = re.compile(r"[+-]?\d+")
_TOKEN_SEPARATOR = re.compile(r"[\n\r\t ]")
_HEADER_DIGIT = re.compile(r"\d")
CSV_DELIMITERS = (",", ";", "\t", "|")
CSV_HEADER_SCAN_LINES = int(os.environ.get("KONVERTER_HEADER_SCAN_LINES", "200"))

# Penyaring cepat: token yang lolos ini adalah satu-satunya yang mungkin bisa
# diubah menjadi angka oleh _to_number_from_token(). Token lain langsung
# dikembalikan apa adanya tanpa melempar InvalidOperation.
_NUMERIC_TOKEN_SCREEN = re.compile(
    r"[+-]?(?:[\d_.,]+(?:[eE][+-]?\d+)?|(?:s?nan|inf(?:inity)?))",
    re.IGNORECASE,
)


def _is_numeric_candidate(token):
    if _NUMERIC_TOKEN_SCREEN.fullmatch(token):
        return True

    # Decimal() mengabaikan garis bawah di posisi mana pun (mis. "_-58").
    if "_" in token:
        return bool(_NUMERIC_TOKEN_SCREEN.fullmatch(token.replace("_", "")))

    return False


def _normalize_nominal_values(dataframe, progress=None, percent_range=None):
    columns = list(dataframe.columns)
    total = len(columns)
    reporting = progress is not None and percent_range is not None and total > 0
    start_percent = end_percent = 0

    if reporting:
        start_percent, end_percent = percent_range

    for position, column in enumerate(columns, start=1):
        column_series = dataframe[column]
        cleaned_series = _clean_series_token(column_series)

        if not _has_identifier_value(cleaned_series):
            dataframe[column] = _normalize_nominal_column(column_series, cleaned_series)

        if reporting:
            percent = start_percent + int(round((end_percent - start_percent) * position / total))
            _report_progress(progress, percent, "Menyusun kolom data")

    return dataframe


def _has_identifier_value(cleaned_series):
    # _clean_number_token sudah membuang koma, jadi pola berkelompok tidak
    # mungkin cocok lagi; cukup periksa "0" diikuti digit desimal.
    for token in cleaned_series:
        if isinstance(token, str) and token[:1] == "0" and token[1:].isdecimal():
            return True

    return False


def _clean_series_token(column_series):
    return column_series.map(_clean_number_token)


def _normalize_nominal_column(column_series, cleaned_series=None):
    if cleaned_series is None:
        cleaned_series = _clean_series_token(column_series)

    values = column_series.tolist()
    tokens = cleaned_series.tolist()

    # Kolom teks murni tidak perlu diproses satu per satu.
    if not any(_is_numeric_candidate(token) for token in tokens):
        return column_series

    result = []

    for index, value in enumerate(values):
        token = tokens[index]

        if _SIMPLE_INTEGER.fullmatch(token):
            number = _to_simple_integer(token)
            result.append(value if number is None else number)
        elif value is None:
            result.append(None)
        elif not token:
            result.append(value)
        else:
            number = _to_number_from_token(token)
            result.append(value if number is None else number)

    return result


def _to_simple_integer(token):
    try:
        return int(token)
    except (ValueError, TypeError):
        return None


def _normalize_cell(value):
    if value is None:
        return None

    token = _clean_number_token(value)

    if not token:
        return value

    number = _to_number_from_token(token)
    return value if number is None else number


def _clean_number_token(value):
    token = str(value).strip()
    token = token.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    token = token.replace(" ", "")
    token = token.rstrip("CDcd")

    if token in {"-", "--", ".", ","}:
        return ""

    return token


def _to_number(value):
    return _to_number_from_token(_clean_number_token(value))


def _to_number_from_token(token):
    if not token:
        return None

    # Buang pecahan ",00"/".00" lebih dulu. Tanpa ini, format yang memakai
    # pemisah yang sama untuk ribuan dan desimal (mis. 150.000.00 atau
    # 150,000,00) terbaca salah atau gagal dibaca sebagai angka.
    if len(token) >= 3 and token[-3:] in {",00", ".00"}:
        token = token[:-3]
        if not token:
            return None

    lowered_token = token.lower()

    if "e" in lowered_token:
        mantissa, separator, exponent = lowered_token.partition("e")

        try:
            return _to_integral(Decimal(mantissa) * (Decimal(10) ** int(exponent)))
        except (InvalidOperation, ValueError):
            return None

    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", token):
        token = token.replace(".", "").replace(",", ".")
    else:
        token = token.replace(",", "")

    try:
        return _to_integral(Decimal(token))
    except InvalidOperation:
        return None


def _to_integral(number):
    integral = number.to_integral_value()
    return int(integral) if number == integral else float(number)
