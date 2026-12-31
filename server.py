from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
from http import cookies
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse
from xml.sax.saxutils import escape as xml_escape

from database import AppError, Database, DEFAULT_PRODUCT_FILE, RETURN_STATUSES, STATUSES, normalize_return_tracking_no, now_text
from shipping import (
    Kuaidi100LabelClient,
    label_config_public,
    label_enabled,
    parse_auth_callback,
    verify_callback_signature,
)
from tracking import detect_tracking_company, manual_refresh_stale_before, query_tracking, tracking_auto_enabled, tracking_config_public, tracking_interval_minutes, tracking_stale_before
from tracking_queue import TrackingQueue
from http_limits import HttpRequestError, RequestReadLimitsMixin, reject_overloaded_request
from runtime_metrics import METRICS, request_category
from bounded_exports import prepare_export
import pospal_receipts
import receipt_photo


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def client_release() -> str:
    """One opaque release per build. No timestamps, credentials or per-request disk scans."""
    digest = hashlib.sha256(os.environ.get("RENDER_GIT_COMMIT", "").encode())
    for path in sorted([*STATIC_DIR.rglob("*"), *BASE_DIR.glob("*.py")]):
        if path.suffix in (".js", ".css", ".html", ".py") and path.is_file():
            digest.update(path.relative_to(BASE_DIR).as_posix().encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:24]


CLIENT_RELEASE = client_release()
DB: Database
PRODUCT_FILE_PATH = DEFAULT_PRODUCT_FILE
SESSION_SECURE = False
ALLOW_DB_RESTORE = False


def bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except ValueError:
        value = default
    return max(minimum, min(value, maximum))


MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_JSON_BODY_BYTES = 1024 * 1024
MAX_FORM_BODY_BYTES = 1024 * 1024
MAX_BATCH_PRINT_ORDERS = bounded_env_int("SCENTPOOL_MAX_BATCH_PRINT_ORDERS", 50, 1, 50)
MAX_LABEL_PDF_BYTES = 10 * 1024 * 1024
MAX_BATCH_PDF_BYTES = 60 * 1024 * 1024
MAX_REQUEST_THREADS = bounded_env_int("SCENTPOOL_MAX_REQUEST_THREADS", 8, 2, 16)
LABEL_MERGE_TIMEOUT_SECONDS = bounded_env_int("SCENTPOOL_LABEL_MERGE_TIMEOUT_SECONDS", 600, 60, 1200)
SLOW_REQUEST_MILLISECONDS = bounded_env_int("SCENTPOOL_SLOW_REQUEST_MILLISECONDS", 1000, 250, 10000)
SHIPPING_TRANSIENT_RETRIES = bounded_env_int("SCENTPOOL_SHIPPING_TRANSIENT_RETRIES", 2, 0, 3)
BATCH_PRINT_PARENT_RSS_LIMIT_MB = bounded_env_int("SCENTPOOL_BATCH_PRINT_PARENT_RSS_MB", 240, 128, 384)
TASK_ALERT_REFRESH_SECONDS = 60
DAILY_AUDIT_PATH = "/api/admin/system/daily-audit"
AUDIT_DIAGNOSTICS_PATH = "/api/admin/system/audit-diagnostics"
MAX_AUDIT_QUERY_LENGTH = 64
MAX_AUDIT_AUTHORIZATION_LENGTH = 512
TRACKING_SYNC_LOCK = threading.Lock()
RETURN_TRACKING_SYNC_LOCK = threading.Lock()
LABEL_BATCH_PRINT_LOCK = threading.Lock()
EXPORT_LOCK = threading.Lock()
SHIPPING_QUEUE_EVENT = threading.Event()
TRACKING_QUEUE_EVENT = threading.Event()
SHIPPING_IDLE_DELAYS_SECONDS = (2, 5, 15, 60)
TRACKING_INCIDENT_KEY = "tracking:kuaidi100"


def log_audit_print_event(kind: str, outcome: str, started_at: float) -> None:
    """Emit fixed, aggregate-only timing evidence for the read-only audit probe."""
    if kind not in {"batch_print", "merge"} or outcome not in {"success", "failure"}:
        return
    duration_ms = max(0, round((time.perf_counter() - started_at) * 1000))
    slow = 1 if duration_ms >= SLOW_REQUEST_MILLISECONDS else 0
    try:
        print(
            f"[audit-print] kind={kind} outcome={outcome} "
            f"duration_ms={duration_ms} slow={slow}",
            flush=True,
        )
    except (OSError, ValueError):
        pass


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def format_items_for_export(items: Any) -> str:
    grouped: Dict[str, list[str]] = {}
    for item in items or []:
        category = str(item.get("product_category") or "未分类")
        name = str(item.get("product_name") or item.get("product_barcode") or "")
        quantity = item.get("quantity") or 0
        grouped.setdefault(category, []).append(f"{name} x{quantity}")
    return "\n".join(f"{category}：{'、'.join(names)}" for category, names in grouped.items())


EXPORT_HEADERS = [
    "业务ID",
    "发货单ID",
    "提交时间",
    "门店",
    "门店订单号",
    "状态",
    "收件人",
    "联系电话",
    "快递地址",
    "商品明细",
    "备注",
    "快递公司",
    "快递单号",
    "物流状态",
    "最新轨迹",
    "上次查询",
    "签收时间",
    "发货备注",
    "发货时间",
    "发货大类", "发货类型", "归属类型", "原订单编号", "关联退货编号",
]

EXPORT_COLUMN_WIDTHS = [28, 10, 20, 14, 18, 10, 12, 16, 36, 52, 24, 12, 22, 14, 46, 20, 20, 24, 20]
EXPORT_COLUMN_WIDTHS += [16, 16, 14, 24, 16]


def export_rows(shipments: Any) -> list[list[Any]]:
    rows = []
    for row in shipments:
        rows.append(
            [
                row["business_id"],
                row["id"],
                row["created_at"],
                row["store_name_snapshot"],
                row["store_order_no"],
                row["status"],
                row["recipient_name"],
                row["phone"],
                row["address"],
                format_items_for_export(row["items"]),
                row["remark"],
                row["express_company"],
                row["tracking_no"],
                row["tracking_status"],
                row["tracking_last_event"],
                row["tracking_last_checked_at"],
                row["tracking_signed_at"],
                row["shipping_note"],
                row["shipped_at"],
                {"ordinary": "普通发货", "aftersales": "售后发货", "cooperation": "合作寄送", "legacy": "历史未分类", "inventory":"进销存"}.get(row.get("shipment_group"), "历史未分类"),
                row.get("shipment_type_label", "历史未分类"),
                "进销存" if row.get("shipment_group") == "inventory" else ("合作团队" if row.get("store_kind") == "team" else "实体门店"),
                row.get("original_business_id") or "", row.get("related_return_id") or "",
            ]
        )
    return rows


def excel_col(index: int) -> str:
    value = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        value = chr(65 + remainder) + value
    return value


def xlsx_cell(row_index: int, col_index: int, value: Any, style: int) -> str:
    ref = f"{excel_col(col_index)}{row_index}"
    text = xml_escape("" if value is None else str(value))
    return f'<c r="{ref}" t="inlineStr" s="{style}"><is><t xml:space="preserve">{text}</t></is></c>'


def build_table_xlsx(headers: list[str], data_rows: list[list[Any]], widths: list[int], sheet_name: str) -> bytes:
    rows = [headers, *data_rows]
    max_col = excel_col(len(headers))
    dimension = f"A1:{max_col}{max(len(rows), 1)}"
    cols = "".join(
        f'<col min="{idx}" max="{idx}" width="{width}" customWidth="1"/>'
        for idx, width in enumerate(widths, start=1)
    )
    sheet_rows = []
    for row_index, row in enumerate(rows, start=1):
        style = 1 if row_index == 1 else 2
        cells = "".join(xlsx_cell(row_index, col_index, value, style) for col_index, value in enumerate(row, start=1))
        sheet_rows.append(f'<row r="{row_index}">{cells}</row>')

    sheet_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <dimension ref="{dimension}"/>
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{''.join(sheet_rows)}</sheetData>
  <autoFilter ref="{dimension}"/>
  <pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>
</worksheet>"""
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font><sz val="11"/><color theme="1"/><name val="Arial"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Arial"/></font>
  </fonts>
  <fills count="3">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1D1D1F"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left style="thin"><color rgb="FFE5E5EA"/></left><right style="thin"><color rgb="FFE5E5EA"/></right><top style="thin"><color rgb="FFE5E5EA"/></top><bottom style="thin"><color rgb="FFE5E5EA"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="3">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""
    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="{xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return output.getvalue()


def build_shipments_xlsx(shipments: Any) -> bytes:
    return build_table_xlsx(EXPORT_HEADERS, export_rows(shipments), EXPORT_COLUMN_WIDTHS, "发货明细")


def safe_filename_part(value: Any) -> str:
    text = str(value or "").strip()
    for char in '\\/:*?"<>|':
        text = text.replace(char, "-")
    text = "_".join(text.split())
    return text or "未命名"


def export_store_part(query: Dict[str, str], shipments: Any) -> str:
    store_id = str(query.get("store_id", "")).strip()
    if store_id:
        for store in DB.list_stores(include_inactive=True):
            if str(store["id"]) == store_id:
                return safe_filename_part(store["name"])

    store_names = sorted({str(row.get("store_name_snapshot") or "").strip() for row in shipments if row.get("store_name_snapshot")})
    if len(store_names) == 1:
        return safe_filename_part(store_names[0])
    return "全部门店"


def export_date_part(query: Dict[str, str]) -> str:
    date_from = str(query.get("date_from", "")).strip()
    date_to = str(query.get("date_to", "")).strip()
    if date_from and date_to:
        return safe_filename_part(date_from if date_from == date_to else f"{date_from}至{date_to}")
    if date_from:
        return safe_filename_part(f"{date_from}起")
    if date_to:
        return safe_filename_part(f"至{date_to}")
    return local_now().strftime("%Y-%m-%d")


def export_filename(query: Dict[str, str], shipments: Any, extension: str) -> str:
    return f"{export_store_part(query, shipments)}_{export_date_part(query)}.{extension}"


def attachment_header(filename: str, fallback: str) -> str:
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def inline_header(filename: str, fallback: str) -> str:
    return f"inline; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def current_process_rss_mb() -> Optional[float]:
    """Return the current Linux RSS without allocating a diagnostic snapshot."""
    status_path = Path("/proc/self/status")
    if not status_path.is_file():
        return None
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def ensure_batch_print_memory_available() -> None:
    current_rss = current_process_rss_mb()
    if current_rss is not None and current_rss >= BATCH_PRINT_PARENT_RSS_LIMIT_MB:
        raise AppError(
            "网站当前内存较高，为保护正在处理的订单，本次批量打印没有开始。"
            "请等待几分钟后重试；如果仍然出现，请减少勾选数量并联系管理员。",
            503,
        )


def build_batch_label_pdf_file(shipments: list[Dict[str, Any]], work_dir: Path) -> Path:
    job_path = work_dir / "job.json"
    output_path = work_dir / "labels.pdf"
    job_shipments = []
    for shipment in shipments:
        business_id = str(shipment.get("business_id") or shipment.get("id") or "未知")
        label_urls = [part.strip() for part in str(shipment.get("label_url") or "").split(",") if part.strip()]
        if not label_urls:
            raise AppError(f"订单 {business_id} 没有可打印的面单。", 409)
        job_shipments.append(
            {
                "id": shipment.get("id"),
                "business_id": business_id,
                "label_urls": label_urls,
            }
        )
    job_path.write_text(
        json.dumps(
            {
                "shipments": job_shipments,
                "max_label_bytes": MAX_LABEL_PDF_BYTES,
                "max_total_bytes": MAX_BATCH_PDF_BYTES,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    command = [
        sys.executable,
        str(BASE_DIR / "label_pdf.py"),
        "--job",
        str(job_path),
        "--output",
        str(output_path),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=LABEL_MERGE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AppError("批量面单合并超时，请减少勾选数量后重试。", 504) from exc
    child_result: Dict[str, Any] = {}
    for line in reversed((completed.stdout or "").splitlines()):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            child_result = parsed
            break
    if completed.returncode != 0 or not output_path.is_file():
        message = ""
        if child_result:
            message = str(child_result.get("error") or "")
        raise AppError(
            message or "批量面单合并没有完成，请减少勾选数量后重试；订单尚未标记为已打印。",
            502,
        )
    if output_path.stat().st_size > MAX_BATCH_PDF_BYTES:
        raise AppError("合并后的面单文件超过限制，请减少勾选数量后重试。", 413)
    print(
        "[labels] merged "
        f"orders={len(shipments)} pages={int(child_result.get('pages') or 0)} "
        f"source_bytes={int(child_result.get('source_bytes') or 0)} "
        f"output_bytes={output_path.stat().st_size}",
        flush=True,
    )
    return output_path


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def local_now() -> datetime:
    return datetime.fromisoformat(now_text())


def return_tracking_interval_minutes() -> int:
    raw = os.environ.get("SCENTPOOL_RETURN_TRACKING_INTERVAL_MINUTES", "720").strip()
    try:
        value = int(raw)
    except ValueError:
        value = 720
    return max(60, value)


def return_tracking_stale_before() -> str:
    from datetime import timedelta

    return (local_now() - timedelta(minutes=return_tracking_interval_minutes())).isoformat(timespec="seconds")


def save_database_backup() -> Path:
    backup_dir = Path(DB.path).parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"scentpool-before-restore-{local_now().strftime('%Y%m%d-%H%M%S')}.db"
    return DB.backup_to(backup_path)


def validate_database_file(path: Path) -> None:
    required_tables = {"stores", "users", "sessions", "products", "shipments", "shipment_items"}
    probe = Database(str(path))
    try:
        with probe.connect() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    except Exception as exc:
        raise AppError("数据库备份文件无法读取。") from exc
    tables = {row["name"] for row in rows}
    missing = sorted(required_tables - tables)
    if missing:
        raise AppError(f"数据库备份缺少必要数据表：{', '.join(missing)}")


def restore_database(payload: bytes) -> None:
    db_path = Path(DB.path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="scentpool-restore-", suffix=".db", dir=str(db_path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        validate_database_file(temp_path)
        save_database_backup()
        os.replace(temp_path, db_path)
        DB.initialize(
            PRODUCT_FILE_PATH,
            production=os.environ.get("SCENTPOOL_ENV", "").strip().lower() == "production",
            admin_password=os.environ.get("SCENTPOOL_ADMIN_PASSWORD", ""),
        )
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def record_tracking_service_incident(result: Dict[str, Any], affected_count: int = 1) -> None:
    DB.record_operational_incident(
        TRACKING_INCIDENT_KEY,
        category="物流查询",
        incident_type="物流服务异常",
        status="系统检查中",
        message=str(result.get("error") or "快递100接口暂时不可用，系统将在下一轮自动重试。"),
        affected_count=max(1, int(affected_count or 1)),
    )


def clear_tracking_service_incident() -> None:
    DB.clear_operational_incident(TRACKING_INCIDENT_KEY)


def tracking_service_result_from_error(exc: AppError, last_event: str = "") -> Dict[str, Any]:
    system_error = bool(exc.details.get("tracking_service_error"))
    return {
        "provider": str(exc.details.get("provider") or "kuaidi100"),
        "tracking_status": "查询失败",
        "state_code": "",
        "last_event": last_event,
        "checked_at": now_text(),
        "signed_at": "",
        "error": exc.message,
        "raw": "",
        "is_signed": False,
        "system_error": system_error,
        "error_scope": "tracking_provider" if system_error else "shipment",
        "http_status": int(exc.details.get("http_status") or 0),
        "provider_reached": False,
    }


def refresh_tracking_for_shipment(shipment: Dict[str, Any], *, persist=True) -> Dict[str, Any]:
    if shipment.get("tracking_provider") == "huolala":
        raise AppError("货拉拉由门店确认收货，无需查询快递物流。", 409)
    try:
        result = query_tracking(shipment)
    except AppError as exc:
        result = tracking_service_result_from_error(
            exc,
            str(shipment.get("tracking_last_event") or ""),
        )
    if result.get("system_error"):
        if persist:
            record_tracking_service_incident(result)
        return {
            **result,
            "id": int(shipment["id"]),
            "status": str(shipment.get("status") or "已发货"),
            "tracking_status": str(shipment.get("tracking_status") or "待查询"),
        }
    if persist and result.get("provider_reached", True):
        clear_tracking_service_incident()
    if (
        result.get("tracking_status") == "查询失败"
        and shipment.get("booking_status") == "已出单"
        and shipment.get("booking_task_id")
        and not shipment.get("tracking_last_event")
        and not result.get("last_event")
    ):
        result = {
            **result,
            "tracking_status": "等待揽收",
            "state_code": "",
            "last_event": "",
            "error": "",
            "is_signed": False,
        }
    return DB.apply_tracking_result(int(shipment["id"]), result) if persist else result


def refresh_tracking_for_return(return_order: Dict[str, Any], *, persist=True) -> Dict[str, Any]:
    # The queue reads raw rows, including historical numbers with spaces.
    return_order = {**return_order, "tracking_no": normalize_return_tracking_no(return_order.get("tracking_no"))}
    company = str(return_order.get("express_company") or "").strip()
    company_code = str(return_order.get("express_company_code") or "").strip()
    company_source = str(return_order.get("express_company_source") or "manual").strip()
    tracking_status = str(return_order.get("tracking_status") or "").strip()
    needs_detection = (
        not company
        or not company_code
        or company_source in {"manual", "auto_pending"}
        or tracking_status == "查询失败"
    )
    detection_error = ""
    detection_service_error = False

    if needs_detection:
        try:
            detected = detect_tracking_company(return_order["tracking_no"])
            company = str(detected.get("express_company") or "").strip()
            company_code = str(detected.get("company_code") or "").strip()
            company_source = "kuaidi100"
            return_order = {
                **return_order,
                "express_company": company,
                "express_company_code": company_code,
                "express_company_source": company_source,
            }
        except AppError as exc:
            detection_error = exc.message
            detection_service_error = bool(exc.details.get("tracking_service_error"))
        except Exception as exc:
            print(f"[tracking] 退货快递公司识别异常：{type(exc).__name__}")
            detection_error = "系统暂时无法完成快递公司识别，请稍后在退货看板重试。"
        if detection_error and not company and not company_code:
            result = {
                "provider": "kuaidi100",
                "tracking_status": "查询失败",
                "state_code": "",
                "last_event": return_order.get("tracking_last_event") or "",
                "checked_at": now_text(),
                "signed_at": "",
                "error": f"快递公司自动识别失败：{detection_error}",
                "raw": "",
                "is_signed": False,
                "system_error": detection_service_error,
                "error_scope": "tracking_provider" if detection_service_error else "return",
                "provider_reached": False,
            }
            if detection_service_error:
                if persist:
                    record_tracking_service_incident(result)
                return {
                    **result,
                    "id": int(return_order["id"]),
                    "status": str(return_order.get("status") or "待查询"),
                    "tracking_status": str(return_order.get("tracking_status") or "待查询"),
                }
            return DB.apply_return_tracking_result(int(return_order["id"]), result) if persist else result

    try:
        result = query_tracking(return_order)
    except AppError as exc:
        result = tracking_service_result_from_error(
            exc,
            str(return_order.get("tracking_last_event") or ""),
        )
    except Exception as exc:
        print(f"[tracking] 退货物流查询异常：{type(exc).__name__}")
        result = {
            "provider": "kuaidi100",
            "tracking_status": "查询失败",
            "state_code": "",
            "last_event": return_order.get("tracking_last_event") or "",
            "checked_at": now_text(),
            "signed_at": "",
            "error": "系统暂时无法完成退货物流查询，请稍后在退货看板重试。",
            "raw": "",
            "is_signed": False,
        }
    if result.get("system_error"):
        if persist:
            record_tracking_service_incident(result)
        return {
            **result,
            "id": int(return_order["id"]),
            "status": str(return_order.get("status") or "待查询"),
            "tracking_status": str(return_order.get("tracking_status") or "待查询"),
        }
    if persist and result.get("provider_reached", True):
        clear_tracking_service_incident()
    if detection_error and not detection_service_error and result.get("tracking_status") == "查询失败":
        detection_detail = detection_error.rstrip("。；; ")
        query_error = str(result.get("error") or "暂时没有取得物流信息。").rstrip("。；; ")
        saved_company = company or company_code or "未知快递公司"
        result = {
            **result,
            "error": f"快递公司重新识别失败：{detection_detail}；按已保存的“{saved_company}”查询也失败：{query_error}。",
        }
    if company_source == "kuaidi100" and company and company_code:
        result = {
            **result,
            "express_company": company,
            "express_company_code": company_code,
            "express_company_source": company_source,
        }
    return DB.apply_return_tracking_result(int(return_order["id"]), result) if persist else result


def recently_checked(row: Dict[str, Any]) -> bool:
    checked_at = str(row.get("tracking_last_checked_at") or "").strip()
    if not checked_at:
        return False
    try:
        return datetime.fromisoformat(checked_at) > datetime.fromisoformat(manual_refresh_stale_before())
    except ValueError:
        return False


def require_manual_tracking_allowed(row: Dict[str, Any]) -> None:
    if recently_checked(row):
        raise AppError("该单号 30 分钟内已查询过，请稍后再试，避免快递100锁单。", 429)


def sync_tracking_batch(*, force: bool = False, limit: int = 20) -> Dict[str, Any]:
    if not TRACKING_SYNC_LOCK.acquire(blocking=False):
        return {"checked": 0, "signed": 0, "errors": 0, "skipped_recent": 0, "remaining": 0, "busy": True}
    stale_before = manual_refresh_stale_before() if force else tracking_stale_before()
    try:
        total = DB.tracking_candidate_count()
        eligible = DB.tracking_candidate_count(stale_before=stale_before)
        candidates = DB.tracking_candidates(stale_before=stale_before, limit=limit)
        checked = 0
        attempted = 0
        signed = 0
        errors = 0
        service_error = ""
        for shipment in candidates:
            result = refresh_tracking_for_shipment(shipment)
            attempted += 1
            if result.get("system_error"):
                service_error = str(result.get("error") or "物流查询服务暂时不可用。")
                record_tracking_service_incident(result, affected_count=eligible)
                break
            checked += 1
            signed += 1 if result.get("status") == "已签收" else 0
            errors += 1 if result.get("tracking_status") == "查询失败" else 0
        return {
            "checked": checked,
            "attempted": attempted,
            "signed": signed,
            "errors": errors,
            "service_error": service_error,
            "provider_incident": bool(service_error),
            "skipped_recent": max(0, total - eligible),
            "remaining": max(0, eligible - checked),
            "busy": False,
        }
    finally:
        TRACKING_SYNC_LOCK.release()


def sync_return_tracking_batch(*, force: bool = False, limit: int = 20) -> Dict[str, Any]:
    if not RETURN_TRACKING_SYNC_LOCK.acquire(blocking=False):
        return {"checked": 0, "signed": 0, "errors": 0, "busy": True}
    try:
        candidates = DB.return_tracking_candidates(
            stale_before="" if force else return_tracking_stale_before(), limit=limit
        )
        checked = 0
        attempted = 0
        signed = 0
        errors = 0
        service_error = ""
        for return_order in candidates:
            result = refresh_tracking_for_return(return_order)
            attempted += 1
            if result.get("system_error"):
                service_error = str(result.get("error") or "物流查询服务暂时不可用。")
                record_tracking_service_incident(result, affected_count=len(candidates))
                break
            checked += 1
            signed += 1 if result.get("status") == "已签收" else 0
            errors += 1 if result.get("tracking_status") == "查询失败" else 0
        return {
            "checked": checked,
            "attempted": attempted,
            "signed": signed,
            "errors": errors,
            "service_error": service_error,
            "provider_incident": bool(service_error),
            "busy": False,
        }
    finally:
        RETURN_TRACKING_SYNC_LOCK.release()


def process_next_tracking_job(connection) -> bool:
    queue = TrackingQueue(DB)
    job = queue.claim(connection)
    if not job:
        return False
    started = time.monotonic()
    try:
        refresh = refresh_tracking_for_shipment if job["kind"] == "shipment" else refresh_tracking_for_return
        result = refresh(job["row"], persist=False)
    except Exception:
        result = {"system_error": True, "error": "物流查询暂时未完成，系统将按规则重试。"}
    outcome = queue.finish(connection, job, result, (time.monotonic() - started) * 1000)
    METRICS.observe("tracking_provider",(time.monotonic()-started)*1000, bool(result.get("system_error") or result.get("tracking_status")=="查询失败"))
    METRICS.observe("tracking_wait",max(0,job["started_at"]-job["created_at"])*1000)
    if not outcome.get("discarded"):
        if result.get("system_error"):
            record_tracking_service_incident(result)
        elif result.get("provider_reached", True):
            clear_tracking_service_incident()
    return True


def tracking_worker(stop_event=None) -> None:
    stop_event = stop_event or threading.Event()
    connection = None
    next_schedule = time.monotonic() + 60
    next_prune = time.monotonic() + 300
    idle_index = 0
    try:
        while not stop_event.is_set():
            try:
                if connection is None:
                    connection = DB.connect()
                if time.monotonic() >= next_prune:
                    TrackingQueue(DB).prune(connection)
                    next_prune = time.monotonic() + 3600
                if tracking_auto_enabled() and time.monotonic() >= next_schedule:
                    TrackingQueue(DB).schedule(connection, {"shipment": tracking_interval_minutes()*60,
                                                          "return": return_tracking_interval_minutes()*60})
                    next_schedule = time.monotonic() + 30
                if process_next_tracking_job(connection):
                    idle_index = 0
                    continue
            except Exception as exc:
                print(f"[tracking-queue] worker_failure={type(exc).__name__}", flush=True)
                if connection is not None:
                    connection.close(); connection = None
            TRACKING_QUEUE_EVENT.wait(SHIPPING_IDLE_DELAYS_SECONDS[idle_index])
            TRACKING_QUEUE_EVENT.clear()
            idle_index = min(idle_index+1, len(SHIPPING_IDLE_DELAYS_SECONDS)-1)
    finally:
        if connection is not None:
            connection.close()


def start_tracking_worker() -> None:
    # Manual/initial work always runs; AUTO only controls periodic scheduling.
    thread = threading.Thread(target=tracking_worker, name="scentpool-tracking", daemon=True)
    thread.start()


def process_next_shipping_job(connection: Optional[sqlite3.Connection] = None) -> bool:
    job = DB.claim_next_shipping_job(connection)
    if not job:
        return False
    client = Kuaidi100LabelClient.from_env()
    settings = job["shipping_settings_snapshot"]
    result: Dict[str, Any] = {"success": False, "error": "电子面单下单失败。", "raw": ""}
    max_attempts = SHIPPING_TRANSIENT_RETRIES + 1
    for attempt in range(max_attempts):
        try:
            result = client.create_label(job, settings)
        except Exception as exc:
            print(f"[shipping] unexpected label error: {type(exc).__name__}", flush=True)
            result = {
                "success": False,
                "error": "系统处理电子面单时发生内部错误，订单没有被删除。请联系管理员并提供业务ID。",
                "raw": "",
            }
        if result.get("success") or not result.get("retryable"):
            break
        if attempt + 1 < max_attempts:
            print(
                f"[shipping] transient failure; retry={attempt + 1}/{SHIPPING_TRANSIENT_RETRIES}",
                flush=True,
            )
            time.sleep(1 + attempt * 2)
    if not result.get("success") and result.get("retryable") and SHIPPING_TRANSIENT_RETRIES:
        original_error = str(result.get("error") or "电子面单请求失败。")
        result["error"] = (
            f"{original_error} 系统已自动重试 {SHIPPING_TRANSIENT_RETRIES} 次仍未成功，"
            "请稍后点击“重试失败订单”。"
        )
    completed = DB.complete_shipping_job(int(job["batch_item_id"]), result, expected_attempt=job["booking_attempt"])
    if completed.get("tracking_no"):
        TRACKING_QUEUE_EVENT.set()
    return True


def notify_shipping_worker() -> None:
    SHIPPING_QUEUE_EVENT.set()


def shipping_worker(stop_event: Optional[threading.Event] = None) -> None:
    stop_event = stop_event or threading.Event()
    worker_connection: Optional[sqlite3.Connection] = None
    idle_index = 0
    next_stale_check = 0.0
    try:
        while not stop_event.is_set():
            try:
                if worker_connection is None:
                    worker_connection = DB.connect()
                if time.monotonic() >= next_stale_check:
                    recovered = DB.reset_stale_shipping_jobs(worker_connection)
                    next_stale_check = time.monotonic() + 60
                    if recovered.get("requeued") or recovered.get("failed"):
                        print(f"[shipping] recovered stale jobs: {recovered}", flush=True)
                if label_enabled() and process_next_shipping_job(worker_connection):
                    idle_index = 0
                    continue
            except Exception as exc:
                print(f"[shipping] 批量下单任务失败：{exc}", flush=True)
                if worker_connection is not None:
                    worker_connection.close()
                    worker_connection = None

            delay = SHIPPING_IDLE_DELAYS_SECONDS[idle_index]
            woke_for_work = SHIPPING_QUEUE_EVENT.wait(delay)
            SHIPPING_QUEUE_EVENT.clear()
            if woke_for_work:
                idle_index = 0
            else:
                idle_index = min(idle_index + 1, len(SHIPPING_IDLE_DELAYS_SECONDS) - 1)
    finally:
        if worker_connection is not None:
            worker_connection.close()


def start_shipping_worker() -> None:
    thread = threading.Thread(target=shipping_worker, name="scentpool-shipping", daemon=True)
    thread.start()


class FixedThreadPoolHTTPServer(HTTPServer):
    def __init__(self, server_address: tuple[str, int], handler_class: type[BaseHTTPRequestHandler], max_workers: int):
        self.max_workers = max(2, int(max_workers))
        self._request_slots = threading.BoundedSemaphore(self.max_workers)
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="scentpool-http",
        )
        self._executor_closed = False
        super().__init__(server_address, handler_class)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            reject_overloaded_request(request)
            return
        try:
            self._executor.submit(self._process_request, request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def _process_request(self, request: Any, client_address: Any) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._request_slots.release()

    def server_close(self) -> None:
        super().server_close()
        if not self._executor_closed:
            self._executor_closed = True
            self._executor.shutdown(wait=True, cancel_futures=True)


def process_memory_diagnostics() -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "active_threads": threading.active_count(),
        "request_thread_limit": MAX_REQUEST_THREADS,
    }
    status_path = Path("/proc/self/status")
    if status_path.exists():
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                result["rss_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("VmHWM:"):
                result["peak_rss_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("Threads:"):
                result["os_threads"] = int(line.split()[1])
    return result


class Handler(RequestReadLimitsMixin, BaseHTTPRequestHandler):
    server_version = "ScentpoolExpress/1.0"

    def do_GET(self) -> None:
        self.route()

    def do_POST(self) -> None:
        self.route()

    def do_PATCH(self) -> None:
        self.route()

    def do_PUT(self) -> None:
        self.route()

    def do_DELETE(self) -> None:
        self.route()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()

    def route(self) -> None:
        started_at = time.perf_counter()
        self._request_started_at = started_at
        path = urlparse(self.path).path
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}

            if path == "/" and "inventory_task" in parse_qs(parsed.query, keep_blank_values=True):
                values = parse_qs(parsed.query, keep_blank_values=True)
                if set(values) != {"inventory_task"} or len(values["inventory_task"]) != 1 or not re.fullmatch(r"[1-9][0-9]{0,11}", values["inventory_task"][0]):
                    raise AppError("库存任务链接无效。", 400)
                user = DB.user_for_session(self.session_token())
                if user:
                    self.require_admin(user)
                self.serve_file(STATIC_DIR / "inventory-task.html", "text/html; charset=utf-8")
                return

            if path.startswith("/api/"):
                self.route_api(path, query)
                return
            if path.startswith("/static/"):
                self.serve_static(path)
                return
            if path in {"/", "/login", "/submit", "/special/new", "/shipments", "/returns/new", "/returns", "/admin", "/admin/returns", "/admin/stores", "/admin/products", "/admin/shipping", "/reports/fulfillment"}:
                self.serve_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return
            self.error_json("页面不存在。", 404)
        except HttpRequestError as exc:
            self.close_connection = True
            self.error_json(exc.message, exc.status)
        except AppError as exc:
            self.error_json(exc.message, exc.status, exc.details)
        except sqlite3.IntegrityError as exc:
            if "tracking_queue_full" in str(exc):
                self.error_json("物流任务暂时达到安全上限，本次修改未保存。请保留填写内容，稍后重试。", 503)
            else:
                self.error_json("本次操作未保存，数据状态已变化，请刷新核对后重试。", 409)
        except Exception as exc:  # pragma: no cover - final safety net for local prototype
            print(f"[request-error] type={type(exc).__name__}",flush=True)
            self.error_json("系统暂时未完成处理，请先核对操作结果再重试。", 500)
        finally:
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            if path.startswith("/api/") and path != "/api/health":
                METRICS.observe(request_category(self.command,path),elapsed_ms,getattr(self,"_response_status",200)>=400)
            if path.startswith("/api/") and path != "/api/health" and elapsed_ms >= SLOW_REQUEST_MILLISECONDS:
                print(f"[slow-request] {self.command} {path} {elapsed_ms:.0f}ms")

    def route_api(self, path: str, query: Dict[str, str]) -> None:
        if path == "/api/inventory/v1/receipt-audit" and self.command=="GET" and not query:
            from inventory_integration import receipt_audit
            self.send_json(receipt_audit(DB, self.headers.get_all("Authorization") or []),
                           headers={"Cache-Control":"no-store"})
            return
        if path.startswith("/api/inventory/"):
            from inventory_integration import handle
            handle(self, DB)
            return
        if path == "/api/health" and self.command == "GET":
            self.send_health()
            return

        if path == "/api/login" and self.command == "POST":
            body = self.read_json()
            user = DB.authenticate(str(body.get("username", "")), str(body.get("password", "")))
            if not user:
                raise AppError("账号或密码不正确。", 401)
            token = DB.create_session(user["id"])
            self.send_json({"user": {**user, "receipt_scan": pospal_receipts.enabled(user), "receipt_photo": receipt_photo.enabled(user), "receipt_partner": bool(pospal_receipts.partner(user))}}, headers={"Set-Cookie": self.session_cookie(token)})
            return

        if path == "/api/logout" and self.command == "POST":
            token = self.session_token()
            if token:
                DB.delete_session(token)
            self.send_json({"ok": True}, headers={"Set-Cookie": self.expired_session_cookie()})
            return

        if path == "/api/integrations/kuaidi100/label-auth-callback" and self.command == "POST":
            state = str(query.get("state") or "")
            credentials = parse_auth_callback(str(self.read_form().get("param") or ""))
            DB.consume_label_auth_session(state)
            DB.save_label_authorization(credentials)
            html = """<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\"><title>菜鸟授权成功</title>
            <style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;padding:48px;background:#f5f5f7;color:#1d1d1f}main{max-width:520px;margin:auto;background:white;padding:32px;border-radius:12px}a{color:#06c}</style>
            <main><h1>菜鸟电子面单授权成功</h1><p>授权信息已经写入万物香铺快递系统。</p><a href=\"/admin/shipping\">返回面单设置</a></main></html>"""
            self.send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/integrations/kuaidi100/label-print-callback" and self.command == "POST":
            form = self.read_form()
            task_id = str(form.get("taskId") or "").strip()
            param_raw = str(form.get("param") or "")
            sign = str(form.get("sign") or "")
            if not task_id or not param_raw:
                raise AppError("打印回调参数不完整。")
            salt = DB.booking_salt_for_task(task_id)
            if not verify_callback_signature(param_raw, sign, salt):
                raise AppError("打印回调签名不正确。", 403)
            try:
                callback_param = json.loads(param_raw)
            except json.JSONDecodeError as exc:
                raise AppError("打印回调内容不是有效 JSON。") from exc
            DB.apply_label_print_callback(task_id, param_raw, callback_param)
            self.send_json({"result": True, "returnCode": "200", "message": "成功"})
            return

        if path == DAILY_AUDIT_PATH:
            self.require_audit_token()
            if self.command != "GET":
                self.send_json({"error": "该接口仅支持 GET 请求。"}, status=405, headers={"Allow": "GET"})
                return
            date_text = self.audit_date_parameter()
            try:
                report = DB.daily_audit(date_text)
            except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
                raise AppError("业务日报暂时不可用。", 503) from None
            self.send_json(report)
            return

        if path == AUDIT_DIAGNOSTICS_PATH:
            self.require_audit_token()
            if self.command != "GET":
                self.send_json({"error": "该接口仅支持 GET 请求。"}, status=405, headers={"Allow": "GET"})
                return
            if urlparse(self.path).query:
                raise AppError("该接口不接受查询参数。")
            self.send_json(
                {
                    "sampled_at": now_text(),
                    "storage": {"connections": DB.connection_diagnostics(), "connection_limits": {
                        "request_workers": MAX_REQUEST_THREADS, "background_connections": 2,
                        "transient_background_connections": 2,
                        "peak_active_upper_bound": MAX_REQUEST_THREADS + 4}},
                }
            )
            return

        user = self.require_user()

        driver_task = re.fullmatch(r"/api/admin/inventory-tasks/([1-9][0-9]{0,11})/huolala", path)
        if driver_task and self.command == "POST":
            self.require_admin(user)
            from inventory_integration import confirm_huolala
            self.send_json(confirm_huolala(DB, int(driver_task[1]), user, self.read_json()))
            return
        confirm_task = re.fullmatch(r"/api/admin/inventory-tasks/([1-9][0-9]{0,11})/confirm-shipped", path)
        if confirm_task and self.command == "POST":
            self.require_admin(user)
            from inventory_integration import confirm_physical
            self.send_json(confirm_physical(DB, int(confirm_task[1]), user, self.read_json().get("label_version")))
            return
        inventory_task = re.fullmatch(r"/api/admin/inventory-tasks/([1-9][0-9]{0,11})", path)
        if inventory_task and self.command == "GET":
            self.require_admin(user)
            from inventory_integration import admin_task
            self.send_json({"task": admin_task(DB, int(inventory_task[1]), user)})
            return

        if path.startswith("/api/tracking/tasks/") and self.command == "GET":
            self.send_json({"task": TrackingQueue(DB).task(path.rsplit("/",1)[-1], user)})
            return

        if path == "/api/submissions/status" and self.command == "GET":
            self.send_json(DB.submission_status(user, query))
            return

        if path == "/api/me" and self.command == "GET":
            self.send_json({"user": {**user, "receipt_scan": pospal_receipts.enabled(user), "receipt_photo": receipt_photo.enabled(user), "receipt_partner": bool(pospal_receipts.partner(user))}})
            return

        if path == "/api/stores" and self.command == "GET":
            include_inactive = user["role"] == "admin" and query.get("all") == "1"
            stores = DB.list_stores(include_inactive=include_inactive)
            if user["role"] == "staff":
                stores = [row for row in stores if row["id"] == user["store_id"]]
            if user["role"] == "admin":
                stores = [dict(s, receipt_required=pospal_receipts.requires_receipt(s["id"])) for s in stores]
            self.send_json({"stores": stores})
            return

        if path == "/api/stores" and self.command == "POST":
            self.require_admin(user)
            body = self.read_json()
            store = DB.create_store(
                str(body.get("name", "")),
                str(body.get("username", "")),
                str(body.get("password", "")),
                str(body.get("kind") or "store"),
            )
            self.send_json({"store": store}, status=201)
            return

        if path.startswith("/api/stores/") and self.command == "PATCH":
            self.require_admin(user)
            store_id = int(path.rsplit("/", 1)[-1])
            body = self.read_json()
            self.send_json({"store": DB.update_store(store_id, bool(body.get("active")))})
            return

        if path == "/api/products" and self.command == "GET":
            if query.get("all") == "1":
                self.require_admin(user)
                products = DB.list_products(active_only=False)
                self.send_json({"products": products})
            else:
                self.send_json({"categories": DB.grouped_products()})
            return

        if path == "/api/products" and self.command == "POST":
            self.require_admin(user)
            product = DB.upsert_product(self.read_json())
            self.send_json({"product": product, "products": DB.list_products(active_only=False)}, status=201)
            return

        if path.startswith("/api/products/") and self.command == "DELETE":
            self.require_admin(user)
            barcode = unquote(path.split("/", 3)[-1])
            self.send_json({"product": DB.delete_product(barcode), "products": DB.list_products(active_only=False)})
            return

        if path == "/api/products/import" and self.command == "POST":
            self.require_admin(user)
            if self.is_multipart():
                filename, payload = self.read_multipart_file("product_file")
                if not filename.lower().endswith(".xlsx"):
                    raise AppError("请上传 .xlsx 商品文件。")
                target = Path(PRODUCT_FILE_PATH)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                product_path = str(target)
            else:
                body = self.read_json()
                product_path = str(body.get("path") or PRODUCT_FILE_PATH)
            result = DB.import_products(product_path)
            self.send_json({"result": result, "products": DB.list_products(active_only=False)})
            return

        if path == "/api/admin/backup.db" and self.command == "GET":
            self.require_admin(user)
            filename = f"scentpool-backup-{local_now().strftime('%Y%m%d-%H%M%S')}.db"
            with tempfile.TemporaryDirectory(prefix="scentpool-download-backup-") as directory:
                backup_path = DB.backup_to(Path(directory) / "scentpool.db")
                self.send_file(
                    backup_path,
                    "application/octet-stream",
                    attachment_header(filename, "scentpool-backup.db"),
                )
            return

        if path == "/api/admin/restore-db" and self.command == "POST":
            self.require_admin(user)
            if not ALLOW_DB_RESTORE:
                raise AppError("数据库恢复接口未开启。需要临时设置 SCENTPOOL_ALLOW_DB_RESTORE=1。", 403)
            filename, payload = self.read_multipart_file("backup_file")
            if not filename.lower().endswith(".db"):
                raise AppError("请上传 .db 数据库备份文件。")
            restore_database(payload)
            self.send_json({"ok": True, "summary": DB.database_summary()})
            return

        if path == "/api/admin/tracking/config" and self.command == "GET":
            self.require_admin(user)
            config = tracking_config_public()
            config["return_interval_minutes"] = return_tracking_interval_minutes()
            self.send_json({"tracking": config, "shipping": label_config_public()})
            return

        if path == "/api/admin/system/diagnostics" and self.command == "GET":
            self.require_admin(user)
            self.send_json(
                {
                    "time": now_text(),
                    "process": process_memory_diagnostics(),
                    "runtime": {"requests":METRICS.summary(),"tracking_queue":TrackingQueue(DB).summary()},
                    "storage": DB.storage_diagnostics(),
                }
            )
            return

        if path == "/api/admin/task-alerts" and self.command == "GET":
            self.require_admin(user)
            alerts = DB.task_alerts()
            alerts["refresh"] = {
                "alerts_seconds": TASK_ALERT_REFRESH_SECONDS,
                "shipment_tracking_minutes": tracking_interval_minutes(),
                "return_tracking_minutes": return_tracking_interval_minutes(),
            }
            self.send_json(alerts)
            return

        if path == "/api/admin/task-alerts/resolve" and self.command == "POST":
            self.require_admin(user)
            body = self.read_json()
            alerts = DB.resolve_task_alert(
                str(body.get("alert_key") or ""),
                str(body.get("fingerprint") or ""),
                int(user["id"]),
            )
            alerts["refresh"] = {
                "alerts_seconds": TASK_ALERT_REFRESH_SECONDS,
                "shipment_tracking_minutes": tracking_interval_minutes(),
                "return_tracking_minutes": return_tracking_interval_minutes(),
            }
            self.send_json(alerts)
            return

        if path == "/api/admin/shipping-settings" and self.command == "GET":
            self.require_admin(user)
            self.send_json({"settings": DB.get_shipping_settings(public=True), "shipping": label_config_public()})
            return

        if path == "/api/admin/shipping-settings" and self.command == "PUT":
            self.require_admin(user)
            self.send_json({"settings": DB.update_shipping_settings(self.read_json()), "shipping": label_config_public()})
            return

        if path == "/api/admin/fulfillment-profiles" and self.command == "PUT":
            self.require_admin(user)
            self.send_json({"settings": DB.save_fulfillment_profile(user, self.read_json())})
            return

        if path == "/api/admin/label-auth/cainiao" and self.command == "POST":
            self.require_admin(user)
            state = DB.create_label_auth_session()
            current = DB.get_shipping_settings()
            result = Kuaidi100LabelClient.from_env().begin_cainiao_authorization(
                state, str(current.get("partner_id") or "")
            )
            if not result.get("success"):
                raise AppError(str(result.get("error") or "无法创建菜鸟授权链接。"), 502)
            if result.get("authorized") and result.get("credentials"):
                DB.save_label_authorization(result["credentials"])
            self.send_json({"authorization": result, "settings": DB.get_shipping_settings(public=True)})
            return

        if path == "/api/admin/label-branches/refresh" and self.command == "POST":
            self.require_admin(user)
            current = DB.get_shipping_settings()
            result = Kuaidi100LabelClient.from_env().get_third_info(
                {
                    "partnerId": current.get("partner_id"),
                    "partnerKey": current.get("partner_key"),
                    "net": current.get("partner_net"),
                }
            )
            if not result.get("success"):
                raise AppError(str(result.get("error") or "刷新面单余额失败。"), 502)
            self.send_json({"settings": DB.save_label_branches(result.get("branches") or [])})
            return

        if path == "/api/admin/shipping-batches/preview" and self.command == "POST":
            self.require_admin(user)
            body = self.read_json()
            filters = body.get("filters") if isinstance(body.get("filters"), dict) else {}
            page,page_size=self.pagination_parameters(body)
            self.send_json({"preview": DB.preview_shipping_batch(user, filters,page=page,page_size=page_size,profile_id=body.get("profile_id"))})
            return

        if path == "/api/admin/shipping-batches" and self.command == "POST":
            self.require_admin(user)
            shipping_config = label_config_public()
            if not shipping_config.get("enabled"):
                raise AppError("电子面单服务未开启，请在 Render 设置 SCENTPOOL_KUAIDI100_LABEL_ENABLED=1。", 503)
            if not shipping_config.get("configured"):
                missing = "、".join(shipping_config.get("missing") or [])
                raise AppError(f"电子面单配置不完整，Render 缺少：{missing or '必要环境变量'}。", 503)
            settings = DB.get_shipping_settings()
            body = self.read_json()
            if not body.get("profile_id"):
                raise AppError("请手动选择本批次发货方案，系统不会自动选择快递或寄件地址。", 409)
            if not settings.get("partner_id") or not settings.get("partner_key"):
                raise AppError("请先在电子面单设置中完成菜鸟账号授权。", 409)
            choices = body.get("shipments") if isinstance(body.get("shipments"), list) else []
            batch = DB.create_shipping_batch(
                user,
                choices,
                body.get("filters") if isinstance(body.get("filters"), dict) else {},
                selection_mode=str(body.get("selection_mode") or "selected"),
                preview_fingerprint=str(body.get("preview_fingerprint") or ""),
                express_company=str(body.get("express_company") or ""),
                profile_id=body.get("profile_id"),
            )
            notify_shipping_worker()
            self.send_json(batch, status=202)
            return

        if path.startswith("/api/admin/shipping-batches/") and path.endswith("/retry") and self.command == "POST":
            self.require_admin(user)
            batch_id = int(path.split("/")[4])
            batch = DB.retry_shipping_batch(batch_id)
            notify_shipping_worker()
            self.send_json(batch)
            return

        if path.startswith("/api/admin/shipping-batches/") and self.command == "GET":
            self.require_admin(user)
            batch_id = int(path.rsplit("/", 1)[-1])
            page,page_size=self.pagination_parameters(query)
            self.send_json(DB.get_shipping_batch(batch_id,page=page,page_size=page_size,status=str(query.get("status") or "")))
            return

        if path == "/api/admin/tracking/sync" and self.command == "POST":
            self.require_admin(user)
            body = self.read_json()
            task = TrackingQueue(DB).request(user, "shipment", request_key=str(body.get("submission_key") or body.get("client_request_id") or ""))
            TRACKING_QUEUE_EVENT.set()
            self.send_json({"queued": True, "task": task, "message": task["message"]}, status=202)
            return

        if path == "/api/admin/return-tracking/sync" and self.command == "POST":
            self.require_admin(user)
            body = self.read_json()
            task = TrackingQueue(DB).request(user, "return", request_key=str(body.get("submission_key") or body.get("client_request_id") or ""))
            TRACKING_QUEUE_EVENT.set()
            self.send_json({"queued": True, "task": task, "message": task["message"]}, status=202)
            return

        if path == "/api/receipts/photo" and self.command == "POST":
            self.send_json(receipt_photo.detect(user, self))
            return

        if path == "/api/receipts/verify" and self.command == "POST":
            pospal_receipts.verify_number(user, self.read_json().get("sn"))
            self.send_json({"verified": True})
            return

        if path == "/api/receipts/lookup" and self.command == "POST":
            try:
                self.send_json(pospal_receipts.lookup(DB, user, self.read_json()))
            except AppError as exc:
                if not exc.details.get("not_synced"):
                    raise
                self.send_json({"pending": True})
            return

        if path == "/api/shipments" and self.command == "POST":
            shipment = DB.create_shipment(user, self.read_json())
            self.send_json({"shipment": shipment}, status=201)
            return

        if path == "/api/reports/fulfillment-items" and self.command == "GET":
            from fulfillment_reports import read_report
            self.send_json(read_report(DB, user, query))
            return

        if path == "/api/reports/fulfillment-items.xlsx" and self.command == "GET":
            from fulfillment_reports import export_report
            if not EXPORT_LOCK.acquire(blocking=False):
                raise AppError("已有一个数据导出正在进行，请稍后重试。订单未被修改。", 503)
            try:
                with tempfile.TemporaryDirectory(prefix="scentpool-report-") as directory:
                    output, filters = export_report(DB, user, query, directory,
                        workbook_template=build_table_xlsx([], [], [], "template"))
                    filename = f"发货统计-{filters['channel']}-{filters['date_from']}-{filters['date_to']}.xlsx"
                    self.send_file(output, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   attachment_header(filename, "fulfillment-report.xlsx"))
            finally:
                EXPORT_LOCK.release()
            return

        if path == "/api/shipments/summary" and self.command == "GET":
            self.send_json({"counts": DB.shipment_status_counts(user, query), "statuses": STATUSES})
            return

        if path == "/api/shipments" and self.command == "GET":
            try:
                page = int(query.pop("page", "1"))
                page_size = int(query.pop("page_size", "50"))
            except (TypeError, ValueError):
                raise AppError("页码和每页数量必须是正整数。") from None
            if page < 1 or page_size < 1:
                raise AppError("页码和每页数量必须是正整数。")
            if page_size > 50:
                raise AppError("每页最多显示 50 单。")
            result = DB.list_shipments_page(user, query, page=page, page_size=page_size)
            self.send_json({**result, "statuses": STATUSES})
            return

        if path.startswith("/api/shipments/") and path.endswith("/tracking/refresh") and self.command == "POST":
            self.require_admin(user)
            shipment_id = int(path.split("/")[3])
            shipment = DB.get_shipment(shipment_id, user)
            task = TrackingQueue(DB).request(user, "shipment", shipment_id)
            TRACKING_QUEUE_EVENT.set()
            self.send_json({"shipment": shipment, "queued": True, "task": task, "message": task["message"]}, status=202)
            return

        if path.startswith("/api/shipments/") and path.endswith("/label/cancel") and self.command == "POST":
            self.require_admin(user)
            shipment_id = int(path.split("/")[3])
            body = self.read_json()
            booking = DB.booking_for_cancel(shipment_id)
            inventory = booking.get("inventory_source_kind") != "express"
            if inventory:
                from inventory_integration import cancel_version, begin_cancel, cancel_rejected
                if body.get("expected_cancel_version") != cancel_version(booking):
                    raise AppError("库存面单已变化或尚未核对，请从总部任务页刷新后重新确认取消。", 409)
                begin_cancel(DB, shipment_id, body["expected_cancel_version"])
            result = Kuaidi100LabelClient.from_env().cancel_label(
                booking,
                DB.shipping_settings_for_company(str(booking.get("express_company") or "")),
                str(body.get("reason") or "订单信息需要修改"),
            )
            if not result.get("success"):
                if inventory:
                    if not result.get("rejected"):
                        raise AppError("取消结果未核实，已锁定实发确认。请总部先与承运商核对。", 502)
                    cancel_rejected(DB, shipment_id, body["expected_cancel_version"])
                raise AppError(str(result.get("error") or "取消电子面单失败。"), 502)
            DB.mark_booking_cancelled(shipment_id, str(result.get("raw") or ""), expected_request_id=booking["booking_request_id"])
            self.send_json({"shipment": DB.get_shipment(shipment_id, user), "provider_code": result.get("code", "")})
            return

        if path.startswith("/api/shipments/") and path.endswith("/label/reprint") and self.command == "POST":
            self.require_admin(user)
            shipment_id = int(path.split("/")[3])
            shipment = DB.get_shipment(shipment_id, user)
            if not shipment.get("booking_task_id"):
                raise AppError("这个订单没有可复打的电子面单。", 409)
            settings = DB.get_shipping_settings()
            result = Kuaidi100LabelClient.from_env().reprint(
                str(shipment.get("booking_task_id") or ""), str(settings.get("printer_siid") or "")
            )
            if not result.get("success"):
                raise AppError(str(result.get("error") or "电子面单复打失败。"), 502)
            DB.mark_label_reprint(shipment_id, str(result.get("raw") or ""))
            self.send_json({"shipment": DB.get_shipment(shipment_id, user)})
            return

        if path.startswith("/api/shipments/") and path.endswith("/label/printed") and self.command == "POST":
            self.require_admin(user)
            shipment_id = int(path.split("/")[3])
            DB.mark_label_printed(shipment_id)
            self.send_json({"shipment": DB.get_shipment(shipment_id, user)})
            return

        if path == "/api/admin/labels/batch-print" and self.command == "POST":
            self.require_admin(user)
            request_started = time.perf_counter()
            try:
                body = self.read_json()
                shipment_ids = body.get("shipment_ids") if isinstance(body.get("shipment_ids"), list) else []
                if len(shipment_ids) > MAX_BATCH_PRINT_ORDERS:
                    raise AppError(f"单次最多合并 {MAX_BATCH_PRINT_ORDERS} 张面单，请分批打印。", 413)
                if not LABEL_BATCH_PRINT_LOCK.acquire(blocking=False):
                    raise AppError(
                        "已有一批面单正在生成，请等待当前下载完成后再试。订单状态没有改变。",
                        409,
                    )
                try:
                    ensure_batch_print_memory_available()
                    shipments = DB.batch_print_shipments(shipment_ids)
                    with tempfile.TemporaryDirectory(prefix="scentpool-label-merge-") as directory:
                        merge_started = time.perf_counter()
                        try:
                            payload_path = build_batch_label_pdf_file(shipments, Path(directory))
                        except Exception:
                            log_audit_print_event("merge", "failure", merge_started)
                            raise
                        log_audit_print_event("merge", "success", merge_started)
                        filename = f"面单_{local_now().strftime('%Y-%m-%d_%H%M')}_{len(shipments)}单.pdf"
                        self.send_file(
                            payload_path,
                            "application/pdf",
                            inline_header(filename, "scentpool-labels.pdf"),
                        )
                        DB.mark_labels_printed([int(row["id"]) for row in shipments])
                finally:
                    LABEL_BATCH_PRINT_LOCK.release()
            except Exception:
                log_audit_print_event("batch_print", "failure", request_started)
                raise
            log_audit_print_event("batch_print", "success", request_started)
            return

        if re.fullmatch(r"/api/shipments/[1-9][0-9]*/recipient", path) and self.command == "PATCH":
            shipment = DB.update_shipment_recipient(int(path.split("/")[3]), user, self.read_json())
            self.send_json({"shipment": shipment, "message": "收件信息已更新。"})
            return

        if path.startswith("/api/shipments/") and path.endswith("/context") and self.command == "PATCH":
            shipment = DB.update_shipment_context(int(path.split("/")[3]), user, self.read_json())
            self.send_json({"shipment": shipment})
            return

        if path.startswith("/api/shipments/") and path.endswith("/items") and self.command == "PATCH":
            shipment_id = int(path.split("/")[3])
            shipment = DB.update_shipment_items(shipment_id, user, self.read_json())
            self.send_json({"shipment": shipment})
            return

        if path.startswith("/api/shipments/") and path.endswith("/remark") and self.command == "PATCH":
            shipment_id = int(path.split("/")[3])
            shipment = DB.update_shipment_remark(shipment_id, user, self.read_json())
            self.send_json({"shipment": shipment})
            return

        if path.startswith("/api/shipments/") and self.command == "PATCH":
            self.require_admin(user)
            shipment_id = int(path.rsplit("/", 1)[-1])
            update_result = DB.update_shipment(shipment_id, self.read_json())
            shipment = DB.get_shipment(shipment_id, user)
            if update_result.get("should_refresh_tracking"):
                TRACKING_QUEUE_EVENT.set()
            task=self.saved_tracking_task(user,"shipment",shipment_id) if update_result.get("should_refresh_tracking") else None
            self.send_json({"shipment": shipment, "task":task,"tracking_queued": bool(update_result.get("should_refresh_tracking")), "message": "已保存，物流信息在后台更新，可继续操作。" if update_result.get("should_refresh_tracking") else "已保存。"})
            return

        if path.startswith("/api/shipments/") and self.command == "DELETE":
            shipment_id = int(path.rsplit("/", 1)[-1])
            self.send_json({"shipment": DB.delete_shipment(shipment_id, user)})
            return

        if path == "/api/returns" and self.command == "POST":
            return_order = DB.create_return_order(user, self.read_json())
            return_order = DB.get_return_order(int(return_order["id"]), user)
            TRACKING_QUEUE_EVENT.set()
            self.send_json({"return_order": return_order, "task":self.saved_tracking_task(user,"return",return_order["id"]),"tracking_queued": True, "message": "已保存，物流信息在后台更新，可继续操作。"}, status=201)
            return

        if path == "/api/returns" and self.command == "GET":
            page,page_size=self.pagination_parameters(query)
            self.send_json({**DB.list_return_orders_page(user,query,page=page,page_size=page_size), "statuses": RETURN_STATUSES})
            return

        if path == "/api/returns/summary" and self.command == "GET":
            self.send_json(DB.return_status_counts(user,query))
            return

        if path.startswith("/api/returns/") and path.endswith("/tracking") and self.command == "GET":
            self.send_json({"return_order":DB.get_return_order(int(path.split("/")[3]),user)})
            return

        if path.startswith("/api/returns/") and path.endswith("/tracking/refresh") and self.command == "POST":
            return_id = int(path.split("/")[3])
            return_order = DB.get_return_order(return_id, user)
            task = TrackingQueue(DB).request(user, "return", return_id)
            TRACKING_QUEUE_EVENT.set()
            self.send_json({"return_order": return_order, "queued": True, "task": task, "message": task["message"]}, status=202)
            return

        if path == "/api/export/shipments.csv" and self.command == "GET":
            self.require_admin(user)
            self.send_bounded_export(user,query,"csv")
            return

        if path == "/api/export/shipments.xlsx" and self.command == "GET":
            self.require_admin(user)
            self.send_bounded_export(user,query,"xlsx")
            return

        self.error_json("接口不存在。", 404)

    def serve_static(self, path: str) -> None:
        rel = path.removeprefix("/static/").strip("/")
        file_path = (STATIC_DIR / rel).resolve()
        if not str(file_path).startswith(str(STATIC_DIR.resolve())) or not file_path.exists():
            self.error_json("文件不存在。", 404)
            return
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript"}:
            content_type += "; charset=utf-8"
        self.serve_file(file_path, content_type, cache_control="public, max-age=300")

    def serve_file(self, path: Path, content_type: str, *, cache_control: str = "no-cache") -> None:
        data = path.read_bytes()
        if path == STATIC_DIR / "index.html":
            data = data.replace(b"__CLIENT_RELEASE__", CLIENT_RELEASE.encode("ascii"))
            cache_control = "no-store"
        data, content_encoding = self.compressible_payload(data, content_type)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, data: Any, status: int = 200, headers: Optional[Dict[str, str]] = None) -> None:
        payload = json_bytes(data)
        payload, content_encoding = self.compressible_payload(payload, "application/json")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
            self.send_header("Vary", "Accept-Encoding")
        started_at = getattr(self, "_request_started_at", None)
        if started_at is not None:
            self.send_header("Server-Timing", f"app;dur={(time.perf_counter() - started_at) * 1000:.1f}")
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def compressible_payload(self, payload: bytes, content_type: str) -> tuple[bytes, str]:
        accepts_gzip = "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
        is_compressible = content_type.startswith("text/") or content_type.startswith("application/json") or "javascript" in content_type
        if not accepts_gzip or not is_compressible or len(payload) < 1024:
            return payload, ""
        return gzip.compress(payload, compresslevel=5), "gzip"

    def send_csv(self, shipments: Any, filename: str) -> None:
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(EXPORT_HEADERS)
        writer.writerows(export_rows(shipments))
        payload = ("\ufeff" + stream.getvalue()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", attachment_header(filename, "scentpool-shipments.csv"))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_bounded_export(self,user,query,extension):
        if not EXPORT_LOCK.acquire(blocking=False):
            raise AppError("已有一个数据导出正在进行，请稍后重试。订单未被修改。",503)
        try:
            with tempfile.TemporaryDirectory(prefix="scentpool-export-") as directory:
                path,hint,_count=prepare_export(DB,user,query,directory,extension,headers=EXPORT_HEADERS,
                    widths=EXPORT_COLUMN_WIDTHS,row_builder=export_rows,template_builder=build_table_xlsx,cell_builder=xlsx_cell)
                content_type="text/csv; charset=utf-8" if extension=="csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                self.send_file(path,content_type,attachment_header(export_filename(query,hint,extension),f"scentpool-shipments.{extension}"))
        finally:
            EXPORT_LOCK.release()

    def send_response(self,code,message=None):
        self._response_status=code
        super().send_response(code,message)

    def send_xlsx(self, shipments: Any, filename: str) -> None:
        payload = build_shipments_xlsx(shipments)
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.send_header("Content-Disposition", attachment_header(filename, "scentpool-shipments.xlsx"))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_bytes(self, payload: bytes, content_type: str, content_disposition: str = "") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if content_disposition:
            self.send_header("Content-Disposition", content_disposition)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_file(self, path: Path, content_type: str, content_disposition: str = "") -> None:
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if content_disposition:
            self.send_header("Content-Disposition", content_disposition)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def send_health(self) -> None:
        try:
            DB.health_check()
            self.send_json(
                {
                    "ok": True,
                    "database": True,
                    "time": now_text(),
                }
            )
        except Exception as exc:
            self.send_json({"ok": False, "database": False, "error": str(exc)}, status=503)

    def error_json(self, message: str, status: int, details: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {"error": message}
        if details:
            payload.update(details)
        self.send_json(payload, status=status)

    def is_multipart(self) -> bool:
        return self.headers.get("Content-Type", "").lower().startswith("multipart/form-data")

    def read_multipart_file(self, field_name: str) -> tuple[str, bytes]:
        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        if not content_type.lower().startswith("multipart/form-data"):
            raise AppError("请使用 multipart/form-data 上传文件。")
        if length <= 0:
            raise AppError("上传文件为空。")
        if length > MAX_UPLOAD_BYTES:
            raise AppError("上传文件不能超过 20MB。", 413)

        raw = self.read_request_body(MAX_UPLOAD_BYTES)
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        message = BytesParser(policy=email_policy).parsebytes(header + raw)
        for part in message.iter_parts():
            disposition = part.get_content_disposition()
            name = part.get_param("name", header="content-disposition")
            if disposition == "form-data" and name == field_name:
                filename = part.get_filename() or ""
                payload = part.get_payload(decode=True) or b""
                if not filename or not payload:
                    raise AppError("请选择要上传的文件。")
                return filename, payload
        raise AppError("没有找到上传文件。")

    def read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY_BYTES:
            raise AppError("请求内容不能超过 1MB。", 413)
        try:
            raw = self.read_request_body(MAX_JSON_BODY_BYTES).decode("utf-8")
        except UnicodeDecodeError:
            raise AppError("请求内容编码不正确，请重新提交。") from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AppError("请求 JSON 格式不正确。") from exc
        if not isinstance(data, dict):
            raise AppError("请求内容必须是对象。")
        return data

    @staticmethod
    def pagination_parameters(query):
        try:
            page=int(query.get("page",1)); page_size=int(query.get("page_size",50))
        except (TypeError,ValueError):
            raise AppError("页码和每页数量必须是正整数。") from None
        if page<1 or not 1<=page_size<=50:
            raise AppError("页码须为正数，每页最多显示 50 单。")
        return page,page_size

    @staticmethod
    def saved_tracking_task(user, kind, record_id):
        try:
            return TrackingQueue(DB).request(user,kind,record_id,subscribe=True)
        except Exception:
            # Business + query intent have already committed. A progress-receipt failure is not a failed save.
            return None

    def read_form(self) -> Dict[str, str]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_FORM_BODY_BYTES:
            raise AppError("表单内容不能超过 1MB。", 413)
        raw = self.read_request_body(MAX_FORM_BODY_BYTES).decode("utf-8") if length > 0 else ""
        return {key: values[-1] for key, values in parse_qs(raw, keep_blank_values=True).items()}

    def cookie_attributes(self, max_age: int) -> str:
        attrs = f"Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
        if SESSION_SECURE:
            attrs += "; Secure"
        return attrs

    def session_cookie(self, token: str) -> str:
        return f"scentpool_session={token}; {self.cookie_attributes(14 * 24 * 3600)}"

    def expired_session_cookie(self) -> str:
        return f"scentpool_session=; {self.cookie_attributes(0)}"

    def session_token(self) -> str:
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        morsel = jar.get("scentpool_session")
        return morsel.value if morsel else ""

    def require_audit_token(self) -> None:
        authorization_values = self.headers.get_all("Authorization") or []
        supplied = ""
        valid_header = False
        if len(authorization_values) == 1:
            authorization = str(authorization_values[0])
            if len(authorization) <= MAX_AUDIT_AUTHORIZATION_LENGTH:
                scheme, separator, candidate = authorization.partition(" ")
                valid_header = bool(
                    separator
                    and scheme.lower() == "bearer"
                    and candidate
                    and candidate == candidate.strip()
                    and " " not in candidate
                )
                if valid_header:
                    supplied = candidate

        configured = os.environ.get("SCENTPOOL_AUDIT_TOKEN", "")
        configured_valid = bool(configured.strip()) and len(configured) <= MAX_AUDIT_AUTHORIZATION_LENGTH
        expected = configured if configured_valid else ""
        supplied_digest = hashlib.sha256(supplied.encode("utf-8")).digest()
        expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
        authenticated = secrets.compare_digest(supplied_digest, expected_digest)
        if not (valid_header and configured_valid and authenticated):
            raise AppError("审计接口认证失败。", 401)

    def audit_date_parameter(self) -> str:
        raw_query = urlparse(self.path).query
        if len(raw_query) > MAX_AUDIT_QUERY_LENGTH:
            raise AppError("date 参数必须是 YYYY-MM-DD 格式。")
        try:
            params = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        except ValueError:
            raise AppError("date 参数必须是 YYYY-MM-DD 格式。") from None
        if set(params) != {"date"} or len(params["date"]) != 1:
            raise AppError("date 参数必须是 YYYY-MM-DD 格式。")
        date_text = params["date"][0]
        if len(date_text) != 10 or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_text):
            raise AppError("date 参数必须是 YYYY-MM-DD 格式。")
        try:
            parsed_date = datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            raise AppError("date 参数必须是有效日期。") from None
        if parsed_date.strftime("%Y-%m-%d") != date_text:
            raise AppError("date 参数必须是有效日期。")
        return date_text

    def require_user(self) -> Dict[str, Any]:
        user = DB.user_for_session(self.session_token())
        if not user:
            raise AppError("请先登录。", 401)
        return user

    def require_admin(self, user: Dict[str, Any]) -> None:
        if user.get("role") != "admin":
            raise AppError("需要总部权限。", 403)

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.path == "/api/health" and args and str(args[0]).startswith("GET /api/health"):
            return
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}")


def main() -> None:
    production = os.environ.get("SCENTPOOL_ENV", "").strip().lower() == "production"
    default_host = os.environ.get("HOST") or ("0.0.0.0" if production or os.environ.get("PORT") else "127.0.0.1")
    default_port = int(os.environ.get("PORT") or 8765)
    default_db = os.environ.get("SCENTPOOL_DB_PATH") or (
        "/var/data/scentpool.db" if production else str(BASE_DIR / "data" / "scentpool.db")
    )
    default_products = os.environ.get("SCENTPOOL_PRODUCT_FILE") or (
        "/var/data/products.xlsx" if production else DEFAULT_PRODUCT_FILE
    )

    parser = argparse.ArgumentParser(description="Scentpool Express Sync")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", default=default_port, type=int)
    parser.add_argument("--db", default=default_db)
    parser.add_argument("--products", default=default_products)
    args = parser.parse_args()

    global ALLOW_DB_RESTORE, DB, PRODUCT_FILE_PATH, SESSION_SECURE
    ALLOW_DB_RESTORE = env_flag("SCENTPOOL_ALLOW_DB_RESTORE")
    PRODUCT_FILE_PATH = args.products
    SESSION_SECURE = env_flag("SCENTPOOL_SESSION_SECURE") or production
    DB = Database(args.db)
    if production:
        pospal_receipts.load_release_config()
        from inventory_backup import before_plans, before_receipts, verify_counts
        baseline = before_plans(DB)
        if baseline is None:
            baseline = before_receipts(DB)
    DB.initialize(
        args.products,
        production=production,
        admin_password=os.environ.get("SCENTPOOL_ADMIN_PASSWORD", ""),
    )
    if production:
        verify_counts(DB, baseline)
    if production and DB.default_credentials_active():
        raise RuntimeError("生产数据库仍可使用默认账号密码登录，请先重置 admin 和门店账号密码。")

    server = FixedThreadPoolHTTPServer((args.host, args.port), Handler, MAX_REQUEST_THREADS)
    print(f"万物香铺快递同步已启动：http://{args.host}:{args.port}")
    print(f"数据库：{args.db}")
    print(f"商品文件：{args.products}")
    if not production:
        print("本地开发默认账号：admin / scentpool2026、store01 / scentpool2026")
    start_tracking_worker()
    start_shipping_worker()
    server.serve_forever()


if __name__ == "__main__":
    main()
