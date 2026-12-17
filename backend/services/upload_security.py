"""Inspect FastAPI's parsed multipart uploads before any module can use them."""
import csv
import os
import re
import socket
import struct
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.params import Form
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from services.document_checks import (
    MB, OLE, Rejection, executable, inspect_csv, inspect_office, inspect_pdf, invalid, too_large,
)
from services.files import safe_filename


TEXT = {".txt", ".md", ".json", ".yaml", ".yml", ".xml", ".csv", ".http", ".curl", ""}
SOURCES = TEXT | {".xlsx", ".docx", ".pdf"}
VIDEO = {".mov", ".mp4", ".mkv", ".webm"}
IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
FORMATS = {
    "explain": {".docx"}, "testcases": {".docx"}, "quality": {".docx"}, "chat_start": {".docx"},
    "upload_feedback": {".xlsx"}, "create_session": {".xlsx", ".xls"}, "update_spreadsheet": {".xlsx", ".xls"},
    "upload_evidence_image": IMAGE, "generate_project": (SOURCES - {".xml", ".curl", ".http", ""}) | VIDEO,
    "generate_karate": SOURCES, "analyze_postman_sources": SOURCES,
}


def _antivirus(stream, path):
    # Optional local clamd only: no third-party upload and no user-supplied paths.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(20)
            conn.connect(path)
            conn.sendall(b"zINSTREAM\0")
            while True:
                chunk = stream.read(65536)
                conn.sendall(struct.pack("!I", len(chunk)) + chunk)
                if not chunk:
                    break
            reply = b""
            while not reply.endswith(b"\0") and len(reply) < 4096:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                reply += chunk
            if reply.endswith(b" FOUND\0"):
                raise Rejection("antivirus", "El antivirus local detectó una amenaza en el archivo.")
            if reply != b"stream: OK\0":
                raise OSError("scan incomplete")
    except (OSError, AttributeError) as exc:
        raise Rejection("scanner_unavailable", "No se pudo completar la revisión antivirus. Volvé a intentar.", 503) from exc
    finally:
        stream.seek(0)


def _collection(data):
    # Inspect only executable Postman events, never example bodies, test names or free text.
    from services.postman_generator import MAX_SOURCE_TEXT_CHARS, _clean, _try_load_structured
    text = data.decode("utf-8-sig", errors="replace")
    if len(text) > MAX_SOURCE_TEXT_CHARS:
        too_large("El texto supera el límite de procesamiento de la pantalla.")
    root = _try_load_structured(_clean(text, MAX_SOURCE_TEXT_CHARS))
    pending = list(root) if isinstance(root, list) else [root]
    seen = set()
    while pending:
        item = pending.pop()
        if not isinstance(item, dict) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item.get("item"), list):
            pending.extend(item["item"])
        elif not isinstance(item.get("request"), dict):
            continue
        events = item.get("event")
        if not isinstance(events, list):
            continue
        for event in events:
            script = event.get("script") if isinstance(event, dict) else None
            if not isinstance(script, dict) or event.get("disabled") is True or event.get("listen") not in ("test", "prerequest"):
                continue
            source = script.get("exec")
            if isinstance(source, list):
                source = "\n".join(line for line in source if isinstance(line, str))
            if isinstance(source, str) and re.search(
                r"(?m)^[ \t]*eval\s*\(\s*(?:pm\.response\.text\(\)|responseBody)\s*\)\s*;?[ \t]*\r?$", source
            ):
                raise Rejection("remote_code", "Un script de Postman ejecuta directamente la respuesta de un servidor.")


def _inspect(stream, suffix, route):
    stream.seek(0, 2)
    length = stream.tell()
    stream.seek(0)
    if not length:
        invalid("El archivo está vacío.")
    cap = 12 if route == "upload_evidence_image" else 120 if route == "generate_project" and suffix in VIDEO else 20
    if length > cap * MB:
        too_large(f"El archivo supera el límite de {cap} MB.")
    head = stream.read(128 * 1024)
    stream.seek(0)
    if executable(head):
        raise Rejection("executable", "Se detectó un programa ejecutable en lugar de un documento.")
    if os.getenv("QA_CLAMD_SOCKET"):
        _antivirus(stream, os.environ["QA_CLAMD_SOCKET"])
    if suffix in (".xlsm", ".docm"):
        inspect_office(stream.read(), ".xlsx" if suffix == ".xlsm" else ".docx")
    allowed = FORMATS.get(route, SOURCES | VIDEO | IMAGE | {".xls"})
    if route == "upload_evidence_image":
        # Clipboard images can have no suffix, or be called "blob". Validate the decoded format.
        from services.evidence_generator import _validated_image
        try:
            _validated_image(stream.read(), "captura")
        except HTTPException as exc:
            raise Rejection("size" if exc.status_code == 413 else "format", exc.detail, exc.status_code) from exc
        except (ValueError, SyntaxError, EOFError, struct.error):
            invalid("No se pudo leer la imagen.")
        return
    if suffix not in allowed:
        invalid("Formato no admitido para esta pantalla.")
    if suffix in (".docx", ".xlsx", ".xls"):
        inspect_office(stream.read(), suffix)
    elif suffix == ".pdf":
        inspect_pdf(stream.read())
    elif suffix in VIDEO:
        if suffix in (".webm", ".mkv"):
            valid = head.startswith(b"\x1aE\xdf\xa3")
        else:
            valid = head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")
        if not valid:
            invalid("El contenido no corresponde al formato de video indicado.")
    elif suffix in TEXT:
        if head.startswith((OLE, b"PK\x03\x04", b"%PDF-", b"\x89PNG\r\n\x1a\n")) or (
                b"\0" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff"))):
            invalid("El contenido es binario y no corresponde al formato de texto indicado.")
        if suffix == ".csv":
            try:
                inspect_csv(stream.read())
            except (csv.Error, ValueError, OverflowError):
                invalid("No se pudo leer el CSV.")
        elif route in ("analyze_postman_sources", "generate_karate"):
            _collection(stream.read())


def _review(uploads, route):
    count, megabytes = {"generate_project": (8, 280), "generate_karate": (12, 40),
                        "analyze_postman_sources": (12, 40)}.get(route, (1, 20))
    if len(uploads) > count or sum(file.size or 0 for file in uploads) > megabytes * MB:
        return [{"position": 0, "type": "", "code": "size", "status": 413,
                 "reason": f"Esta carga admite hasta {count} archivo(s) y {megabytes} MB en total."}]
    issues = []
    for position, upload in enumerate(uploads, 1):
        suffix = Path(safe_filename(upload.filename)).suffix.lower()
        try:
            _inspect(upload.file, suffix, route)
        except Rejection as reason:
            issues.append({
                "position": position, "type": suffix[1:].upper() if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix) else "",
                "code": reason.code, "reason": reason.reason, "status": reason.status,
            })
        finally:
            upload.file.seek(0)
    return issues


async def screen_uploads(request: Request):
    route = request.scope["route"]
    if not isinstance(getattr(route.body_field, "field_info", None), Form):
        return
    # FastAPI has already parsed the form. Reuse the spooled files, including repeated fields.
    form = await request.form()
    uploads = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
    if not uploads:
        return
    issues = await run_in_threadpool(_review, uploads, route.name)
    if issues:
        request.state.upload_rejections = issues
        issue = next((i for i in issues if i["status"] == 422), issues[0])
        prefix = "Bloqueo de seguridad" if issue["status"] == 422 else "Archivo no procesado"
        if len(uploads) > 1 and issue["position"]:
            prefix += f" (archivo {issue['position']} de {len(uploads)})"
        raise HTTPException(issue["status"], f"{prefix}: {issue['reason']}")
