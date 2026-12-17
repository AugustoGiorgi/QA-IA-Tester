# backend/main.py  (Python 3.8+)
import asyncio
import logging
import os
import re
import secrets
import time
import traceback
from pathlib import Path
from typing import List, Dict, Optional
from urllib.parse import quote

from fastapi import FastAPI, UploadFile, File, Form, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse, JSONResponse, FileResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from dotenv import load_dotenv
from openai import OpenAIError, RateLimitError, AuthenticationError, APITimeoutError, APIConnectionError
from sqlalchemy.orm import Session

from database import Base, engine, get_db
from models import Feedback
from schemas import FeedbackOut, GenerateFunctionalIn

# Servicios
from services.parsing import docx_to_text
from services.testcases import case_rows_from_markdown, generate_testcases_markdown
from services.ai import AIResponseError, MAX_FEEDBACK_SNIPPETS, build_messages, complete
from services.skills import skill_revision
from services.generator import generate_functional_json, functional_json_to_docx
from services.project_chat import chat_proyectos
from services.files import safe_filename, safe_stem, save_upload
from services.auth import require_roles
from services.activity import record_activity
from services.quality_records import router as quality_records_router
from services.qa_profiles import router as qa_profiles_router
from services.qa_audit import ProfileAuditMiddleware
from services.upload_security import screen_uploads

# Evaluador determinístico + reporter
from services.quality_template import evaluate_docx_against_template
from services.reporting import build_markdown_report

# Playwright project builder (single flow)
from services.playwright_builder import router as playwright_builder_router
from services.postman_generator import router as postman_generator_router
from services.karate_generator import router as karate_generator_router
from services.evidence_generator import router as evidence_generator_router
from services.sql_assistant import router as sql_assistant_router

# ⬇️ Chat de recomendaciones (calidad)

# ⬇️ NUEVO: Coach de Documento Funcional (ida y vuelta)

# Utilidad de Excel (usa plantilla)
from utils.excel import to_excel_bytes

load_dotenv()
logger = logging.getLogger("qa_doc_analyzer")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False

# --- App FASTAPI ---
app = FastAPI(title="QA Doc Analyzer API", dependencies=[Depends(screen_uploads)])


@app.exception_handler(AIResponseError)
async def incomplete_ai_response(request, exc):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(OpenAIError)
async def provider_error(request, exc):
    status = 502
    detail = "El proveedor de IA no pudo completar la solicitud. Intenta nuevamente."
    if isinstance(exc, RateLimitError):
        status = 429
        detail = ("El servicio de IA no tiene cuota disponible. Revisa el saldo y los limites de la cuenta."
                  if getattr(exc, "code", None) == "insufficient_quota"
                  else "La IA alcanzo su limite temporal de solicitudes. Espera un momento antes de reintentar.")
    elif isinstance(exc, APITimeoutError):
        status, detail = 504, "El proveedor de IA supero el tiempo de espera. Intenta con un documento mas pequeno."
    elif isinstance(exc, AuthenticationError):
        status, detail = 503, "La configuracion del servicio de IA requiere revision del administrador."
    elif isinstance(exc, APIConnectionError):
        status, detail = 503, "No se pudo conectar con el proveedor de IA. Intenta nuevamente mas tarde."
    return JSONResponse(status_code=status, content={"detail": detail})

# ⚠️ Desactivar redirects automáticos de barra final/inicial
try:
    app.router.redirect_slashes = False
except Exception:
    pass

app.include_router(qa_profiles_router)
app.add_middleware(ProfileAuditMiddleware)
app.include_router(quality_records_router)

# Router de Chat contextual (repreguntas sobre el DF)
from services.routes_chat import router as chat_router
app.include_router(chat_router, dependencies=[Depends(require_roles("qa", "lider"))])

# Montar router de chat de recomendaciones

# Montar router NUEVO del coach funcional

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Paths/Dirs ---
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
DATA_DIR = BACKEND_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
(DATA_DIR / "feedback").mkdir(exist_ok=True)
(DATA_DIR / "outputs").mkdir(exist_ok=True)
(DATA_DIR / "templates").mkdir(exist_ok=True)

# Montar frontend si existe
FRONTEND_DIR = PROJECT_ROOT / "frontend"
if FRONTEND_DIR.exists():
    @app.get("/app/{legacy_page}", include_in_schema=False)
    async def legacy_page(legacy_page: str):
        if legacy_page in {"login.html", "usuarios.html", "calidad.html", "chat-funcional.html", "importacion.html"}:
            return RedirectResponse("/app/index.html")
        target = FRONTEND_DIR / legacy_page
        if not target.is_file() or target.parent != FRONTEND_DIR:
            raise HTTPException(status_code=404)
        return FileResponse(target)

    app.mount("/app", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    @app.get("/")
    async def root_front():
        return FileResponse(FRONTEND_DIR / "index.html")

# --- DB ---
Base.metadata.create_all(bind=engine)

# --- Helpers ---
def get_recent_feedback_snippets(db: Session, limit: int = MAX_FEEDBACK_SNIPPETS, source_doc_name: Optional[str] = None) -> List[str]:
    if not source_doc_name:
        return []
    rows = db.query(Feedback).filter(
        Feedback.source_doc_name == safe_filename(source_doc_name)
    ).order_by(Feedback.created_at.desc()).limit(limit).all()
    snippets: List[str] = []
    for r in rows:
        if r.notes:
            snippets.append(f"Ajustes previos ({r.filename}): {r.notes}")
    return snippets

# === Health ===
@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "revision": os.getenv("RENDER_GIT_COMMIT", "local"),
        "skills_revision": skill_revision(),
    }

# === 1) ENTENDIMIENTO ===
@app.post("/api/explain", response_class=PlainTextResponse)
async def explain(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(require_roles("qa", "lider")),
):
    if not (file.filename or "").lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Subí un .docx")
    filename = safe_filename(file.filename)
    tmp_path = await save_upload(file, DATA_DIR / filename)
    try:
        text = await run_in_threadpool(docx_to_text, str(tmp_path))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="No se pudo leer el DOCX. Verifica que no este danado.") from exc
    finally:
        tmp_path.unlink(missing_ok=True)
    if not text.strip():
        raise HTTPException(status_code=400, detail="El documento no contiene texto para analizar.")
    msgs = build_messages("entendimiento", "Documento funcional:\n" + text, get_recent_feedback_snippets(db, source_doc_name=filename))
    explanation = await run_in_threadpool(complete, msgs, operation="entendimiento")

    explanation = re.sub(r"\|", "", explanation)          # elimina tablas tipo |
    explanation = re.sub(r"-{2,}", "", explanation)       # elimina ----
    explanation = re.sub(r"\n\s*\n", "\n\n", explanation) # limpia saltos raros
    explanation = explanation.replace("  ", " ")          # espacios dobles
    explanation = explanation.strip()

    out_path = DATA_DIR / "outputs" / f"explicacion_{safe_stem(filename)}_{secrets.token_hex(4)}.txt"
    out_path.write_text(explanation, encoding="utf-8")
    await record_activity(
        user,
        "Entendimiento de funcional",
        "entendimiento",
        f"Analizo el documento {filename}",
        {
            "archivo_cargado": filename,
            "archivo_generado": out_path.name,
            "resultado_url": f"/api/outputs/{out_path.name}",
            "devolucion_ia": explanation[:4000],
        },
    )

    return PlainTextResponse(explanation)

# === 2) CALIDAD (template unificado) ===
@app.post("/api/quality")
@app.post("/api/quality/")
async def quality(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(require_roles("funcional", "lider")),
):
    if not (file.filename or "").lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Subí un .docx")

    filename = safe_filename(file.filename)
    tmp_path = await save_upload(file, DATA_DIR / filename)

    try:
        qr = await run_in_threadpool(evaluate_docx_against_template, str(tmp_path))
        score = qr.total_score
        report_md = build_markdown_report(qr)

        out_path = DATA_DIR / "outputs" / f"calidad_{safe_stem(filename)}_{secrets.token_hex(4)}.txt"
        out_path.write_text(report_md, encoding="utf-8")
        await record_activity(
            user,
            "Calificacion de funcional",
            "calidad-funcional",
            f"Califico el documento {filename}",
            {
                "archivo_cargado": filename,
                "archivo_generado": out_path.name,
                "resultado_url": f"/api/outputs/{out_path.name}",
                "score": score,
                "devolucion_ia": report_md[:4000],
            },
        )

        def _status_local(s: float, m: float) -> str:
            if m <= 0: return "—"
            if s >= m * 0.95: return "OK"
            if s >= m * 0.5:  return "Parcial"
            return "Falta"

        sections = []
        for sr in qr.section_results:
            rating_5 = (sr.score / sr.max_points * 5) if sr.max_points else 0.0
            sections.append({
                "name": sr.name,
                "max_points": sr.max_points,
                "achieved": sr.score,
                "rating": round(rating_5, 2),
                "present": sr.score > 0,
                "status": _status_local(sr.score, sr.max_points),
                "strengths": getattr(sr, "strengths", []),
                "improvements": getattr(sr, "improvements", []),
                "rationale": getattr(sr, "rationale", ""),
                "issues": getattr(sr, "issues", []),
                "evidence": getattr(sr, "evidence", []),
            })

        return JSONResponse({
            "score": score,
            "rubric_version": qr.version,
            "report_markdown": report_md,
            "txt_path": str(out_path.name),
            "sections": sections,
        })
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass

@app.post("/api/chat-proyectos")
async def chat_endpoint(payload: dict, user=Depends(require_roles("lider"))):
    try:
        message = payload.get("message")
        session_id = payload.get("session_id", "default")

        if not message:
            return {
                "success": False,
                "error": "El campo 'message' es obligatorio"
            }

        resp = await chat_proyectos(message, session_id)

        return {
            "success": True,
            "response": resp
        }

    except HTTPException:
        raise
    except Exception as e:
        return {
            "success": False,
            "error": "Error en chat_proyectos",
            "detail": str(e)
        }        

# === 3) CASOS DE PRUEBA (Excel con plantilla) ===
@app.post("/api/testcases")
async def testcases(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(require_roles("qa")),
):
    if not (file.filename or "").lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Subí un .docx")
    request_id = secrets.token_hex(4)
    original_name = safe_filename(file.filename)
    logger.info("testcase_request_received request_id=%s filename=%s", request_id, original_name)
    try:
        tmp_path = await save_upload(file, DATA_DIR / original_name)
    except HTTPException:
        raise
    except Exception:
        logger.exception("No se pudo guardar archivo para casos de prueba")
        raise HTTPException(status_code=500, detail="No se pudo guardar el archivo subido.")

    try:
        text = await run_in_threadpool(docx_to_text, str(tmp_path))
    except Exception:
        logger.exception("No se pudo leer DOCX para casos de prueba")
        raise HTTPException(status_code=400, detail="No se pudo leer el DOCX. Verificá que el archivo no esté dañado.")
    finally:
        tmp_path.unlink(missing_ok=True)

    if not text or len(text.strip()) < 40:
        raise HTTPException(status_code=400, detail="No se pudo extraer texto suficiente del DOCX.")

    feedback = get_recent_feedback_snippets(db, source_doc_name=original_name)
    logger.info(
        "testcase_request_started request_id=%s filename=%s document_chars=%d feedback_snippets=%d",
        request_id,
        original_name,
        len(text),
        len(feedback),
    )
    try:
        generation = asyncio.create_task(generate_testcases_markdown(text, feedback, request_id))
        started_at = time.monotonic()
        while not generation.done():
            try:
                await asyncio.wait_for(asyncio.shield(generation), timeout=5)
            except asyncio.TimeoutError:
                if await request.is_disconnected():
                    logger.warning("testcase_generation_cancelled request_id=%s elapsed_seconds=%.0f", request_id, time.monotonic() - started_at)
                    generation.cancel()
                    try:
                        await generation
                    except asyncio.CancelledError:
                        pass
                    raise HTTPException(status_code=499, detail="Generacion cancelada.")
                elapsed = time.monotonic() - started_at
                if int(elapsed) % 20 < 5:
                    logger.warning("testcase_generation_still_running request_id=%s elapsed_seconds=%.0f", request_id, elapsed)
        table_md = await generation
    except (AIResponseError, HTTPException, OpenAIError):
        raise
    except Exception as exc:
        logger.error("Fallo generación IA de casos request_id=%s filename=%s error=%s\n%s", request_id, original_name, type(exc).__name__, traceback.format_exc())
        raise HTTPException(
            status_code=502,
            detail=f"No se pudieron generar los casos con IA. Revisá configuración/cuota/modelo de OpenAI. Detalle: {type(exc).__name__}",
        )

    try:
        rows = case_rows_from_markdown(table_md)
        excel_bytes = await run_in_threadpool(to_excel_bytes, rows)
        output_name = f"casos_{safe_stem(original_name)}_{request_id}.xlsx"
        out_path = DATA_DIR / "outputs" / output_name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(excel_bytes)
    except AIResponseError:
        raise
    except Exception:
        logger.exception("No se pudo armar Excel de casos")
        raise HTTPException(status_code=500, detail="Se generaron los casos, pero falló la creación del Excel.")

    await record_activity(
        user,
        "Generacion de casos de prueba",
        "casos",
        f"Genero casos de prueba desde {original_name}",
        {
            "archivo_cargado": original_name,
            "archivo_generado": output_name,
            "resultado_url": f"/api/outputs/{output_name}",
            "cantidad_casos": len(rows),
        },
    )
    download_name = f"casos_{safe_stem(original_name)}.xlsx"
    return StreamingResponse(
        iter([excel_bytes]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=casos.xlsx; filename*=UTF-8''{quote(download_name)}"}
    )

# === 4) FEEDBACK ===
@app.post("/api/feedback", response_model=FeedbackOut)
async def upload_feedback(
    file: UploadFile = File(...),
    source_doc_name: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Subí un .xlsx con los casos ajustados")

    filename = safe_filename(file.filename)
    dest = await save_upload(file, DATA_DIR / "feedback" / filename)

    row = Feedback(
        filename=filename,
        source_doc_name=safe_filename(source_doc_name) if source_doc_name else None,
        notes=notes,
        stored_path=str(dest)
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    return row

@app.get("/api/feedback", response_model=List[FeedbackOut])
async def list_feedback(db: Session = Depends(get_db)):
    rows = db.query(Feedback).order_by(Feedback.created_at.desc()).all()
    return rows

# === 5) Descarga de outputs .txt ===
@app.get("/api/outputs/{filename}")
async def download_output(filename: str):
    filename = safe_filename(filename)
    path = DATA_DIR / "outputs" / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    media_type = "text/plain"
    if path.suffix.lower() == ".xlsx":
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return FileResponse(path, media_type=media_type, filename=filename)

# === 6) Generador de DOC Funcional (+ evaluación con modelo nuevo)
@app.post("/api/functional/generate")
async def generate_functional(
    payload: GenerateFunctionalIn,
    db: Session = Depends(get_db),
    user=Depends(require_roles("funcional")),
):
    data = generate_functional_json(payload.dict(), get_recent_feedback_snippets(db))
    safe_title = safe_stem((payload.titulo or "Documento_Funcional").strip().replace(" ", "_"))
    out_docx = DATA_DIR / "outputs" / f"funcional_{safe_title}.docx"
    functional_json_to_docx(data, str(out_docx))

    qr = evaluate_docx_against_template(str(out_docx))
    report = build_markdown_report(qr)
    out_txt = DATA_DIR / "outputs" / f"calidad_{out_docx.stem}.txt"
    out_txt.write_text(report, encoding="utf-8")

    return JSONResponse({
        "docx_filename": out_docx.name,
        "quality_score": qr.total_score,
        "quality_report_txt": out_txt.name
    })

@app.get("/api/outputs/docx/{filename}")
async def download_docx(filename: str):
    filename = safe_filename(filename)
    path = DATA_DIR / "outputs" / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=filename
    )

app.include_router(playwright_builder_router, prefix="/api/playwright", dependencies=[Depends(require_roles("qa"))])
app.include_router(postman_generator_router)
app.include_router(karate_generator_router)
app.include_router(evidence_generator_router)
app.include_router(sql_assistant_router, dependencies=[Depends(require_roles("qa"))])
