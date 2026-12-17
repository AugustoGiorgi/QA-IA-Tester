# services/routes_chat.py
from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from starlette.concurrency import run_in_threadpool
from pathlib import Path
from uuid import uuid4
from typing import Dict, Any
import json
import re
from openai import OpenAIError

from services.parsing import docx_to_text
from services.ai import AIResponseError, complete
from services.files import MAX_UPLOAD_BYTES
from services.skills import load_skill

router = APIRouter()

# ⬅️ IMPORTANTE: subir un nivel (de services → backend) y reutilizar /data/sessions
BACKEND_DIR = Path(__file__).resolve().parent.parent  # .../backend
SESSIONS_DIR = BACKEND_DIR / "data" / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
SESSION_ID_RE = re.compile(r"^[a-f0-9-]{32,36}$", re.I)
MAX_HISTORY_CHARS = 12000

def _session_dir(session_id: str) -> Path:
    if not SESSION_ID_RE.fullmatch(session_id or ""):
        raise HTTPException(status_code=400, detail="session_id inválido")
    d = SESSIONS_DIR / session_id
    d.mkdir(parents=True, exist_ok=True)
    return d

def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore") if path.exists() else ""

def _append_history(session_id: str, role: str, content: str):
    d = _session_dir(session_id)
    hist_path = d / "history.json"
    try:
        hist = json.loads(hist_path.read_text(encoding="utf-8"))
    except Exception:
        hist = []
    hist.append({"role": role, "content": content})
    hist_path.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")


def _prompt_history(d: Path) -> list:
    try:
        history = json.loads(_read_text(d / "history.json"))
    except (ValueError, OSError):
        return []
    if not isinstance(history, list):
        return []
    selected, used = [], 0
    for item in reversed(history):
        if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"} or not isinstance(item.get("content"), str):
            continue
        if used + len(item["content"]) > MAX_HISTORY_CHARS:
            break
        selected.append({"role": item["role"], "content": item["content"]})
        used += len(item["content"])
    return list(reversed(selected))


@router.post("/api/chat/start")
async def chat_start(file: UploadFile = File(...), explanation: str = Form("")) -> Dict[str, Any]:
    if not (file.filename or "").lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Subí un .docx")

    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="El archivo supera el límite de 20 MB.")
    session_id = str(uuid4())
    d = _session_dir(session_id)

    # Guardar el DOCX original
    docx_path = d / "doc.docx"
    docx_path.write_bytes(content)

    # Extraer texto del DOCX
    try:
        txt = await run_in_threadpool(docx_to_text, str(docx_path))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"No pude leer el DOCX: {e}")
    finally:
        docx_path.unlink(missing_ok=True)

    if not txt.strip():
        raise HTTPException(status_code=400, detail="El documento no contiene texto para iniciar el chat.")
    (d / "doc.txt").write_text(txt, encoding="utf-8")
    (d / "explanation.txt").write_text(explanation or "", encoding="utf-8")
    (d / "history.json").write_text("[]", encoding="utf-8")

    return {"session_id": session_id}

@router.post("/api/chat/ask")
async def chat_ask(payload: Dict[str, Any]) -> Dict[str, Any]:
    session_id = payload.get("session_id")
    question = payload.get("question")
    if not isinstance(session_id, str) or not isinstance(question, str) or not question.strip():
        raise HTTPException(status_code=400, detail="Falta session_id o question")
    question = question.strip()
    if len(question) > 12000:
        raise HTTPException(status_code=400, detail="La pregunta es demasiado larga.")

    d = _session_dir(session_id)
    doc_txt = _read_text(d / "doc.txt")
    if not doc_txt:
        raise HTTPException(status_code=404, detail="Sesión inválida o sin documento")

    system = {
        "role": "system",
        "content": load_skill("chat-documental"),
    }
    document = {
        "role": "user",
        "content": "=== DOCUMENTO (TEXTO PLANO) ===\n" + doc_txt,
    }
    explanation = _read_text(d / "explanation.txt")
    initial_reply = [{"role": "assistant", "content": explanation}] if explanation else []
    messages = [system, document, *initial_reply, *_prompt_history(d), {"role": "user", "content": question}]

    try:
        answer = await run_in_threadpool(complete, messages, temperature=0.1, operation="chat-documental")
    except (AIResponseError, OpenAIError, HTTPException):
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="No se pudo consultar el modelo. Intenta nuevamente.") from exc

    _append_history(session_id, "user", question)
    _append_history(session_id, "assistant", answer)

    return {"answer": answer, "session_id": session_id}
