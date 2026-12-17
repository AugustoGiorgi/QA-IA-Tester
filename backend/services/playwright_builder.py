from __future__ import annotations

import base64
import csv
import io
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from services.activity import record_activity
from services.ai import chat_completion
from services.auth import current_user
from services.files import safe_filename
from services.skills import load_skill


router = APIRouter(tags=["playwright-builder"])
MAX_FILES = 8
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 120 * 1024 * 1024
MAX_CASES = 40
MAX_STEPS_PER_CASE = 60
ALLOWED_DOCUMENTS = {".docx", ".pdf", ".xlsx", ".csv", ".txt", ".md", ".json", ".yaml", ".yml"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv"}
SENSITIVE_KEY = re.compile(r"(?i)(password|passwd|contrase(?:ñ|n)a|clave|secret|token|api.?key|credential|credencial|authorization)")
SELECTOR_EVIDENCE = re.compile(r"(?i)(data-testid|aria-label|name=|id=|getbyrole|locator\(|#[-\w]+|\.[-\w]+)")
SECRET_VALUE = re.compile(r"(?i)\b(password|passwd|contrase(?:ñ|n)a|clave|secret|token|api[_ -]?key|authorization)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)")
BEARER_VALUE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")


class DownloadIn(BaseModel):
    project_name: str = Field(max_length=120)
    initial_url: str = Field(default="", max_length=500)
    cases: List[Dict[str, Any]] = Field(max_length=MAX_CASES)
    selectors: Dict[str, str] = Field(default_factory=dict)
    test_data: Dict[str, str] = Field(default_factory=dict)
    manual_checks: List[str] = Field(default_factory=list, max_length=150)


def _safe_slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return value[:64] or "playwright-qa-project"


def _safe_text(value: Any, limit: int = 4000) -> str:
    text = str(value if value is not None else "").replace("\x00", "").strip()[:limit]
    return BEARER_VALUE.sub("Bearer [REDACTED]", SECRET_VALUE.sub(r"\1\2[REDACTED]", text))


def _docx_text(raw: bytes) -> str:
    doc = Document(io.BytesIO(raw))
    parts: List[str] = []
    for element in doc.element.body.iterchildren():
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, doc)
            if paragraph.text.strip():
                parts.append(paragraph.text.strip())
        elif element.tag.endswith("}tbl"):
            table = Table(element, doc)
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _header(value: str) -> str:
    value = "".join(char for char in unicodedata.normalize("NFKD", value) if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _xlsx_text(raw: bytes, filename: str) -> Tuple[str, List[Dict[str, str]]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    text_parts: List[str] = []
    cases: List[Dict[str, str]] = []
    ids = {"id", "caso", "id caso", "id caso de prueba", "caso de prueba", "test case", "numero", "id y escenario"}
    objectives = {"objetivo", "objetivo de la prueba", "escenario", "nombre", "nombre del caso"}
    known = ids | objectives | {"steps", "pasos", "paso a paso", "accion", "resultado esperado", "expected result", "precondiciones", "datos de prueba"}
    total_cells = 0
    try:
        for sheet in workbook.worksheets:
            rows = []
            for row_number, values in enumerate(sheet.iter_rows(values_only=True), 1):
                total_cells += len(values)
                if total_cells > 100000:
                    raise HTTPException(status_code=413, detail="La planilla es demasiado grande. Dividila antes de generar.")
                row = [_safe_text(value, 45001) for value in values]
                if any(len(value) > 45000 for value in row):
                    raise HTTPException(status_code=413, detail="Una celda contiene demasiado texto para analizarla completa.")
                if any(row):
                    rows.append((row_number, row))
            if not rows:
                continue
            header_number, header_values = max(rows[:15], key=lambda item: len({_header(value) for value in item[1]} & known))
            counts = {}
            headers = []
            for index, value in enumerate(header_values):
                name = value or f"columna_{index + 1}"
                counts[name] = counts.get(name, 0) + 1
                headers.append(name if counts[name] == 1 else f"{name} ({counts[name]})")
            normalized = {_header(value) for value in headers}
            is_case_sheet = bool(normalized & ids and normalized & (objectives | {"pasos", "steps", "resultado esperado", "expected result"}))
            text_parts.append(f"Hoja: {sheet.title}\nColumnas: " + " | ".join(headers))
            for row_number, row in rows:
                if row_number <= header_number:
                    continue
                cells = {headers[i]: row[i] for i in range(min(len(headers), len(row))) if row[i]}
                if not cells:
                    continue
                text_parts.append(f"Fila {row_number}: " + " | ".join(f"{key}: {value}" for key, value in cells.items()))
                has_case_signal = any(re.match(r"(?i)^(?:CP|TC|CASE)[\s#:_-]*\d+", value) for value in cells.values())
                if is_case_sheet or has_case_signal:
                    cases.append({"source": filename, "sheet": sheet.title, "row": str(row_number), **cells})
                    if len(cases) > MAX_CASES:
                        raise HTTPException(status_code=400, detail=f"El Excel contiene mas de {MAX_CASES} casos. Dividilo para conservar la trazabilidad.")
    finally:
        workbook.close()
    return "\n".join(text_parts), cases


def _extract_text(suffix: str, raw: bytes, filename: str) -> Tuple[str, List[Dict[str, str]]]:
    if suffix == ".docx":
        return _docx_text(raw), []
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if not text.strip():
            raise HTTPException(status_code=400, detail=f"No se pudo extraer texto del PDF {filename}. Si es escaneado, cargá además un DOCX/TXT o describí el flujo.")
        return text, []
    if suffix == ".xlsx":
        return _xlsx_text(raw, filename)
    if suffix == ".csv":
        decoded = raw.decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(decoded)))
        return "\n".join(" | ".join(cell.strip() for cell in row) for row in rows), []
    return raw.decode("utf-8-sig", errors="replace"), []


def _ffmpeg_path() -> Optional[str]:
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _video_frames(raw: bytes, filename: str) -> List[bytes]:
    binary = _ffmpeg_path()
    if not binary:
        raise HTTPException(status_code=503, detail="El servidor no tiene FFmpeg disponible para analizar videos.")
    with tempfile.TemporaryDirectory(prefix="qa-playwright-") as temp:
        source = Path(temp) / safe_filename(filename)
        source.write_bytes(raw)
        output_pattern = str(Path(temp) / "frame_%02d.jpg")
        demuxer = "matroska" if source.suffix.lower() in (".mkv", ".webm") else "mov"
        inputs = ["-nostdin", "-protocol_whitelist", "file", "-f", demuxer, "-i", str(source)]
        probe = subprocess.run([binary, *inputs], capture_output=True, text=True, timeout=20)
        duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr or "")
        duration = 60.0
        if duration_match:
            hours, minutes, seconds = duration_match.groups()
            duration = max(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 1.0)
        interval = max(duration / 12, 1.0)
        # Browser recordings can end before the first sampling interval and lack duration metadata.
        video_filter = f"fps=1/{interval:.3f}:eof_action=pass,scale=1100:-2"
        result = subprocess.run(
            [binary, "-y", "-hide_banner", "-loglevel", "error", *inputs, "-vf", video_filter, "-frames:v", "12", output_pattern],
            capture_output=True,
            text=True,
            timeout=150,
        )
        frames = sorted(Path(temp).glob("frame_*.jpg"))
        if result.returncode or not frames:
            raise HTTPException(status_code=400, detail="No se pudieron extraer imágenes del video. Verificá el archivo e intentá con MP4 o WebM.")
        return [frame.read_bytes() for frame in frames]


def _prompt(project_name: str, initial_url: str, comments: str, sources: List[Dict[str, Any]], seed_cases: List[Dict[str, str]]) -> str:
    return (
        f"PROYECTO: {project_name}\nURL BASE (contexto, no inventes rutas): {initial_url or 'no informada'}\n"
        f"COMENTARIOS QA:\n{comments or 'Sin comentarios'}\n\n"
        f"CASOS_ORIGEN (prioridad y cardinalidad estricta):\n{json.dumps(seed_cases, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"FUENTES EXTRAÍDAS:\n{json.dumps(sources, ensure_ascii=False, separators=(',', ':'))}"
    )


def _parse_result(raw: str, selector_evidence: str = "") -> Dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="La IA devolvió una respuesta incompleta. Probá de nuevo o dividí los archivos.") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=502, detail="La IA no devolvio un objeto de proyecto valido.")
    cases = value.get("cases")
    if not isinstance(cases, list) or not cases:
        raise HTTPException(status_code=502, detail="No se detectaron casos suficientes en los archivos para armar el proyecto.")
    if len(cases) > MAX_CASES:
        raise HTTPException(status_code=502, detail=f"La IA propuso más de {MAX_CASES} casos; se canceló para evitar un proyecto desproporcionado.")
    result_cases = []
    for index, item in enumerate(cases, start=1):
        if not isinstance(item, dict):
            continue
        steps = item.get("steps") if isinstance(item.get("steps"), list) else []
        if len(steps) > MAX_STEPS_PER_CASE:
            raise HTTPException(status_code=502, detail="La respuesta incluye demasiados pasos. Dividi el flujo; no se recorto la prueba.")
        result_cases.append({
            "id": _safe_text(item.get("id"), 60) or f"CP-{index:02d}",
            "title": _safe_text(item.get("title"), 180) or f"Caso {index}",
            "source_reference": _safe_text(item.get("source_reference"), 240),
            "preconditions": [_safe_text(x, 500) for x in (item.get("preconditions") or []) if _safe_text(x, 500)][:20] if isinstance(item.get("preconditions", []), list) else [],
            "steps": [{
                "name": _safe_text(step.get("name"), 120) or f"Paso {n}",
                "instruction": _safe_text(step.get("instruction"), 1000),
                "action_type": step.get("action_type") if step.get("action_type") in {"navigate", "click", "fill", "select", "check", "uncheck", "press", "assert", "manual"} else "manual",
                "target": _safe_text(step.get("target"), 180),
                "selector": _safe_text(step.get("selector"), 500),
                "data_key": _safe_text(step.get("data_key"), 80),
                "value": _safe_text(step.get("value"), 500),
                "expected": _safe_text(step.get("expected"), 500),
                "assertion": step.get("assertion") if step.get("assertion") in {"visible", "text", "value"} else "manual",
            } for n, step in enumerate([x for x in steps[:MAX_STEPS_PER_CASE] if isinstance(x, dict)], start=1)]
        })
    if not result_cases:
        raise HTTPException(status_code=502, detail="La respuesta no contiene casos utilizables.")
    if any(not case["steps"] for case in result_cases):
        raise HTTPException(status_code=502, detail="Al menos un caso no incluye pasos accionables. No se preparó un proyecto incompleto; revisá las fuentes e intentá de nuevo.")
    test_data = value.get("test_data") if isinstance(value.get("test_data"), dict) else {}
    safe_data: Dict[str, str] = {}
    for key, val in test_data.items():
        key = _safe_text(key, 80)
        safe_data[key] = "TODO_COMPLETAR" if SENSITIVE_KEY.search(key) else _safe_text(val, 500)
    selectors: Dict[str, str] = {}
    for case in result_cases:
        for step in case["steps"]:
            if not step["target"] or step["action_type"] in {"navigate", "manual"}:
                step["selector_key"] = ""
                continue
            key = _safe_slug(step["target"]).replace("-", "_")
            selector = step["selector"]
            if (not SELECTOR_EVIDENCE.search(selector) or not selector_evidence
                    or selector.casefold() not in selector_evidence.casefold()
                    or re.search(r"(?i)(?:getBy\w*|locator)\s*\(", selector)):
                selector = f"TODO_SELECTOR: {step['target']}"
            if key in selectors and selectors[key] != selector:
                key = f"{key}_{len(selectors) + 1}"
            selectors[key] = selector
            step["selector_key"] = key
            data_key = step["data_key"]
            if data_key:
                if data_key not in safe_data:
                    safe_data[data_key] = "TODO_COMPLETAR" if SENSITIVE_KEY.search(data_key) else (step["value"] or "TODO_COMPLETAR")
                step["data_key"] = data_key
            if step["value"] and SENSITIVE_KEY.search(step["data_key"] or step["target"]):
                step["value"] = ""
    raw_manual = value.get("manual_checks") if isinstance(value.get("manual_checks"), list) else []
    manual = [_safe_text(x, 500) for x in raw_manual if _safe_text(x, 500)]
    for case in result_cases:
        for step in case["steps"]:
            if step["action_type"] == "manual":
                manual.append(f"{case['id']} · {step['name']}: confirmar acción o control ({step['target'] or step['instruction']}).")
            elif step.get("selector_key") and selectors.get(step["selector_key"], "").startswith("TODO_SELECTOR:"):
                manual.append(f"{case['id']} · {step['name']}: completar el selector de {step['target']}.")
            if step["action_type"] == "assert" and (
                not step["expected"] or step["assertion"] == "manual"
                or (step["assertion"] in {"text", "value"} and step["expected"] not in selector_evidence)
            ):
                step["action_type"] = "manual"
                manual.append(f"{case['id']} · {step['name']}: confirmar el tipo de asercion y el resultado esperado literal.")
        if not any(step["action_type"] == "assert" for step in case["steps"]):
            manual.append(f"{case['id']}: definir una comprobacion del resultado; el caso quedara pendiente hasta verificarla.")
    manual = list(dict.fromkeys(manual))
    if len(manual) > 150:
        raise HTTPException(status_code=502, detail="El flujo tiene demasiados pendientes. Dividilo para no perder revisiones necesarias.")
    return {"cases": result_cases, "selectors": selectors, "test_data": safe_data, "manual_checks": manual}


def _source_context(files: List[Tuple[str, bytes]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]], List[bytes]]:
    sources: List[Dict[str, Any]] = []
    seeds: List[Dict[str, str]] = []
    frames: List[bytes] = []
    source_budget = 90000
    seen_files = set()
    for filename, raw in files:
        identity = (filename, raw)
        if identity in seen_files:
            continue
        seen_files.add(identity)
        suffix = Path(filename).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            frames.extend(_video_frames(raw, filename))
            sources.append({"name": filename, "type": "video", "note": "Frames secuenciales extraídos del video; no contienen selectores DOM."})
        else:
            text, file_cases = _extract_text(suffix, raw, filename)
            if text.strip():
                if suffix == ".xlsx" and file_cases:
                    text = "Las filas de casos se incluyen individualmente en CASOS_ORIGEN."
                content = _safe_text(text, len(text))
                if len(content) > 45000 or len(content) > source_budget:
                    raise HTTPException(status_code=413, detail="Los documentos contienen demasiado texto para analizarlos completos. Dividilos en generaciones mas chicas.")
                if content:
                    sources.append({"name": filename, "type": suffix.lstrip("."), "content": content})
                    source_budget -= len(content)
            for item in file_cases:
                seed = {}
                for key, value in item.items():
                    key = _safe_text(key, 80)
                    seed[key] = "[REDACTED]" if SENSITIVE_KEY.search(key) else _safe_text(value, len(str(value)))
                seeds.append(seed)
    if not sources:
        raise HTTPException(status_code=400, detail="Los archivos no contienen texto ni video procesable.")
    if len(seeds) > MAX_CASES:
        raise HTTPException(status_code=400, detail=f"Se detectaron más de {MAX_CASES} casos estructurados; dividí el archivo.")
    if len(json.dumps(seeds, ensure_ascii=False)) > 90000:
        raise HTTPException(status_code=413, detail="Los casos contienen demasiado texto para analizarlos completos. Dividi la planilla.")
    return sources, seeds, frames


def _generate(project_name: str, initial_url: str, comments: str, files: List[Tuple[str, bytes]]) -> Dict[str, Any]:
    sources, seed_cases, frames = _source_context(files)
    prompt = _prompt(project_name, initial_url, comments, sources, seed_cases)
    user_content: Any = prompt
    if frames:
        user_content = [{"type": "text", "text": prompt}]
        user_content.extend({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii")}} for frame in frames)
    response = chat_completion(
        messages=[
            {"role": "system", "content": load_skill("playwright")},
            {"role": "user", "content": user_content},
        ],
        temperature=0.1,
        max_tokens=12000,
        response_format={"type": "json_object"},
        operation="playwright",
    )
    raw = response.choices[0].message.content or ""
    evidence = "\n".join(
        [str(source.get("content", "")) for source in sources]
        + [json.dumps(seed_cases, ensure_ascii=False)]
    )
    generated = _parse_result(raw, evidence)
    if seed_cases and len(generated["cases"]) != len(seed_cases):
        raise HTTPException(status_code=502, detail=f"Se recibieron {len(seed_cases)} casos del Excel y la respuesta no conservó esa cantidad. No se descargó un ZIP incompleto; intentá de nuevo.")
    if not initial_url:
        generated["manual_checks"].append("Confirmar la URL del ambiente antes de ejecutar los casos.")
    if len(generated["manual_checks"]) > 150:
        raise HTTPException(status_code=502, detail="El flujo tiene demasiados pendientes. Dividilo para conservarlos completos.")
    return {"project_name": project_name, "initial_url": initial_url, **generated}


def _js(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2).replace("</", "<\\/")


def _comment(value: Any) -> str:
    return re.sub(r"\s+", " ", _safe_text(value, 1000)).replace("*/", "* /")


def _render_step(step: Dict[str, Any], selectors: Dict[str, str], data: Dict[str, str]) -> List[str]:
    lines = [f"    await test.step({_js(step.get('name') or 'Paso')}, async () => {{"]
    instruction = _comment(step.get("instruction"))
    action = step.get("action_type", "manual")
    key = step.get("selector_key", "")
    selector = selectors.get(key, "") if key else ""
    if action == "navigate":
        url = step.get("value") or ""
        lines.append(f"      // Navegación indicada por la fuente: {instruction}")
        if url and not re.search(r"(?i)TODO|completar|pendiente", url):
            lines.append(f"      await page.goto({_js(url)});")
        else:
            lines.append("      // TODO QA: confirmar la URL/ruta real; no estaba definida en las fuentes.")
    elif action == "manual" or not key or selector.startswith("TODO_SELECTOR:"):
        lines.append(f"      // TODO QA: {instruction or 'Completar la acción observada.'}")
        if key:
            lines.append(f"      // Selector pendiente: selectors[{_js(key)}]")
    else:
        locator = f"page.locator(selectors[{_js(key)}])"
        if action == "click":
            lines.append(f"      await {locator}.click();")
        elif action == "fill":
            value_key = step.get("data_key", "")
            if value_key and value_key in data:
                lines.append(f"      await {locator}.fill(String(testData[{_js(value_key)}] ?? '')); // {instruction}")
            elif step.get("value"):
                lines.append(f"      await {locator}.fill({_js(step['value'])}); // {instruction}")
            else:
                lines.append(f"      // TODO QA: completar el dato requerido para {instruction}.")
        elif action == "select":
            value_key = step.get("data_key", "")
            value = f"String(testData[{_js(value_key)}] ?? '')" if value_key and value_key in data else _js(step.get("value", ""))
            lines.append(f"      await {locator}.selectOption({value}); // Confirmar que el control sea un select.")
        elif action in {"check", "uncheck"}:
            lines.append(f"      await {locator}.{action}();")
        elif action == "press":
            if step.get("value"):
                lines.append(f"      await {locator}.press({_js(step['value'])});")
            else:
                lines.append("      // TODO QA: confirmar la tecla indicada por la fuente.")
        elif action == "assert" and step.get("expected"):
            assertion = step.get("assertion", "manual")
            if assertion == "visible":
                lines.append(f"      await expect({locator}).toBeVisible();")
            elif assertion == "text":
                lines.append(f"      await expect({locator}).toHaveText({_js(step['expected'])});")
            elif assertion == "value":
                lines.append(f"      await expect({locator}).toHaveValue({_js(step['expected'])});")
            else:
                lines.append("      // TODO QA: definir la asercion; no se sustituyo por una comprobacion de visibilidad.")
        else:
            lines.append(f"      // TODO QA: confirmar interacción: {instruction}")
    lines.append("    });")
    return lines


def _spec(case: Dict[str, Any], selectors: Dict[str, str], data: Dict[str, str], initial_url: str, env_names: Dict[str, str]) -> str:
    lines = [
        "import { test, expect } from '@playwright/test';",
        "import { readFileSync } from 'node:fs';",
        "import { resolve } from 'node:path';",
        "",
        "const qaData = JSON.parse(readFileSync(resolve(__dirname, 'qa-data.json'), 'utf8'));",
        "const selectors: Record<string, string> = qaData.selectors;",
        "const testData: Record<string, string> = { ...qaData.testData };",
        *[f"testData[{_js(key)}] = process.env.{env_name} || testData[{_js(key)}] || '';" for key, env_name in env_names.items()],
        f"const initialUrl = process.env.BASE_URL || qaData.initialUrl || {_js(initial_url)};",
        "",
        f"test({_js(case['id'] + ' - ' + case['title'])}, async ({{ page }}) => {{",
    ]
    steps = case.get("steps", [])
    unresolved = not any(step.get("action_type") == "assert" for step in steps) or any(
        step.get("action_type") == "manual"
        or (step.get("action_type") == "assert" and (
            step.get("assertion", "manual") == "manual" or not step.get("expected")
        ))
        or (step.get("action_type") in {"navigate", "press"} and (
            not step.get("value") or re.search(r"(?i)TODO|completar|pendiente", str(step.get("value")))
        ))
        or (step.get("action_type") in {"fill", "select"} and not step.get("data_key") and (
            not step.get("value") or re.search(r"(?i)TODO|completar|pendiente", str(step.get("value")))
        ))
        for step in steps
    )
    if unresolved:
        lines.append("  test.fixme(true, 'TODO QA: completar pasos o aserciones manuales antes de ejecutar.');")
    keys = list(dict.fromkeys(step.get("selector_key") for step in steps
                             if step.get("action_type") != "navigate"))
    lines.append(f"  test.fixme({_js(keys)}.some(key => !key || !selectors[key] || /TODO|completar|pendiente/i.test(selectors[key])), 'Completar selectores pendientes.');")
    data_keys = list(dict.fromkeys(step.get("data_key") for step in steps if step.get("data_key")))
    if data_keys:
        lines.append(f"  test.fixme({_js(data_keys)}.some(key => !testData[key] || /TODO|completar|pendiente/i.test(testData[key])), 'Completar datos pendientes.');")
    lines.append("  test.fixme(!initialUrl || /TODO|completar|pendiente/i.test(initialUrl), 'Completar la URL inicial del ambiente.');")
    lines.append("  await page.goto(initialUrl); // Ambiente configurable en BASE_URL o qa-data.json.")
    for precondition in case.get("preconditions", []):
        lines.append(f"  // Precondición indicada: {_comment(precondition)}")
    for step in case.get("steps", []):
        lines.extend(_render_step(step, selectors, data))
    lines.extend(["});", ""])
    return "\n".join(lines)


def _build_zip(payload: DownloadIn) -> bytes:
    selectors = {str(k): _safe_text(v, 1000) for k, v in payload.selectors.items()}
    data: Dict[str, str] = {}
    env_names: Dict[str, str] = {}
    env_lines = ["BASE_URL="]
    for key, value in payload.test_data.items():
        key = _safe_text(key, 80)
        if SENSITIVE_KEY.search(key):
            env_key = "TEST_" + re.sub(r"[^A-Z0-9]+", "_", key.upper()).strip("_")
            env_names[key] = env_key
            env_lines.append(f"{env_key}=")
            data[key] = f"process.env.{env_key} || ''"
        else:
            data[key] = _safe_text(value, 500)
    data_json: Dict[str, Any] = {"selectors": selectors, "testData": {k: ("" if k in env_names else v) for k, v in data.items()}, "initialUrl": payload.initial_url}
    config = """import 'dotenv/config';
import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  fullyParallel: false,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: { baseURL: process.env.BASE_URL || undefined, trace: 'retain-on-failure', screenshot: 'only-on-failure' },
});
"""
    package = {"name": _safe_slug(payload.project_name), "version": "1.0.0", "private": True, "scripts": {"test": "playwright test"}, "devDependencies": {"@playwright/test": "^1.56.0", "dotenv": "^16.6.1", "typescript": "^5.9.0"}}
    readme = (
        f"# {payload.project_name}\n\n"
        f"Borrador Playwright: {len(payload.cases)} caso(s), {len(payload.manual_checks)} pendiente(s) de revisión.\n\n"
        "## Preparar y ejecutar\n\n1. Instalar Node.js LTS.\n2. Ejecutar `npm install`.\n3. Ejecutar `npx playwright install chromium`.\n4. Copiar `.env.example` a `.env` y completar `BASE_URL` y variables sensibles.\n5. Completar los `TODO_SELECTOR` de `tests/qa-data.json`.\n6. Ejecutar `npm test`.\n\n"
        "## Importante\n\nNo se ejecutó contra el sistema real. Los selectores solo se completan si una fuente técnica los aporta literalmente; el video por sí solo no revela el DOM. Los pasos y resultados esperados se limitan a lo documentado. Revisá los pendientes antes de ejecutar.\n\n"
        "## Casos incluidos\n\n" + "\n".join(f"- {case['id']} — {case['title']} ({case.get('source_reference') or 'origen no indicado'})" for case in payload.cases) + "\n\n"
        "## Pendientes\n\n" + ("\n".join(f"- {item}" for item in payload.manual_checks) if payload.manual_checks else "No se detectaron pendientes adicionales.") + "\n"
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("package.json", json.dumps(package, ensure_ascii=False, indent=2))
        archive.writestr("playwright.config.ts", config)
        archive.writestr("tests/qa-data.json", json.dumps(data_json, ensure_ascii=False, indent=2))
        for index, case in enumerate(payload.cases, start=1):
            slug = _safe_slug(f"{case.get('id', index)}-{case.get('title', 'caso')}")
            archive.writestr(f"tests/{index:02d}-{slug}.spec.ts", _spec(case, selectors, data, payload.initial_url, env_names))
        archive.writestr("README.md", readme)
        archive.writestr(".env.example", "\n".join(env_lines) + "\n")
        archive.writestr(".gitignore", ".env\nnode_modules/\nplaywright-report/\ntest-results/\n")
    return output.getvalue()


@router.post("/generate")
async def generate_project(
    files: List[UploadFile] = File(...),
    project_name: str = Form(...),
    initial_url: str = Form(""),
    comments: str = Form(""),
    user: Dict[str, Any] = Depends(current_user),
):
    if user.get("role") != "qa":
        raise HTTPException(status_code=403, detail="El generador Playwright está disponible solo para QA.")
    if not files or len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Cargá entre 1 y {MAX_FILES} archivos.")
    project_name = _safe_text(project_name, 120)
    if not project_name:
        raise HTTPException(status_code=400, detail="Ingresá el nombre del proyecto.")
    input_files: List[Tuple[str, bytes]] = []
    total = 0
    for upload in files:
        filename = safe_filename(upload.filename or "")
        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_DOCUMENTS | VIDEO_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Formato no admitido: {filename}.")
        cap = MAX_VIDEO_BYTES if suffix in VIDEO_EXTENSIONS else MAX_DOCUMENT_BYTES
        raw = await upload.read(cap + 1)
        if len(raw) > cap:
            raise HTTPException(status_code=413, detail=f"El archivo {filename} supera el límite permitido.")
        total += len(raw)
        if total > MAX_VIDEO_BYTES + MAX_FILES * MAX_DOCUMENT_BYTES:
            raise HTTPException(status_code=413, detail="El conjunto de archivos supera el límite permitido.")
        input_files.append((filename, raw))
    try:
        draft = await run_in_threadpool(_generate, project_name, _safe_text(initial_url, 500), _safe_text(comments, 6000), input_files)
    except (HTTPException, OpenAIError):
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"No se pudo generar el proyecto ({type(exc).__name__}). Revisá los archivos e intentá de nuevo.") from exc
    await record_activity(user, "Generación Playwright", "playwright", f"Generó proyecto Playwright: {project_name}", {"case_count": len(draft["cases"])})
    return {"draft": draft}


@router.post("/download")
async def download_project(payload: DownloadIn, user: Dict[str, Any] = Depends(current_user)):
    if user.get("role") != "qa":
        raise HTTPException(status_code=403, detail="El generador Playwright está disponible solo para QA.")
    if not payload.cases:
        raise HTTPException(status_code=400, detail="No hay casos en el proyecto para descargar.")
    archive = await run_in_threadpool(_build_zip, payload)
    filename = _safe_slug(payload.project_name) + "-playwright.zip"
    return StreamingResponse(
        io.BytesIO(archive),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
