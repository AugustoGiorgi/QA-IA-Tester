# backend/services/generator.py
from typing import Dict, Any, List, Optional
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_BREAK

from services.ai import AIResponseError, build_messages, complete, json_object

def _safe_json_loads(text: str) -> Dict[str, Any]:
    data = json_object(text)
    lists = {
        "Objetivos", "Alcance", "FueraDeAlcance", "Actores", "ReglasDeNegocio", "CasosBorde",
        "DatosDePrueba", "CriteriosDeAceptacionGlobales", "RequisitosNoFuncionales",
        "Dependencias", "Integraciones", "Supuestos", "Riesgos",
    }
    valid = all(isinstance(data.get(key), str) for key in ("Titulo", "ResumenEjecutivo"))
    valid = valid and all(isinstance(data.get(key), list) and all(isinstance(item, str) for item in data[key]) for key in lists)
    stories = data.get("HistoriasDeUsuario")
    flows = data.get("Flujos")
    valid = valid and isinstance(stories, list) and all(
        isinstance(story, dict) and all(isinstance(story.get(key), str) for key in ("ID", "Como", "Quiero", "Para"))
        and isinstance(story.get("CriteriosDeAceptacion"), list)
        and all(isinstance(item, str) for item in story["CriteriosDeAceptacion"]) for story in (stories or [])
    )
    valid = valid and isinstance(flows, dict) and isinstance(flows.get("Principal"), list) and isinstance(flows.get("Alternativos"), list)
    if valid:
        valid = all(isinstance(item, str) for item in flows["Principal"]) and all(
            isinstance(path, list) and all(isinstance(item, str) for item in path) for path in flows["Alternativos"]
        )
    if not valid:
        raise AIResponseError("El documento generado no tiene la estructura requerida. No se guardo una version incompleta.")
    return data

def generate_functional_json(context: Dict[str, Any], feedback_snippets: Optional[List[str]] = None) -> Dict[str, Any]:
    ctx_lines = []
    for k, v in context.items():
        if v is None:
            continue
        if isinstance(v, list):
            ctx_lines.append(f"{k}: " + ", ".join([str(x) for x in v]))
        else:
            ctx_lines.append(f"{k}: {v}")
    ctx = "\n".join(ctx_lines)

    messages = build_messages("documento-funcional", f"Contexto de negocio/alcance:\n{ctx}", feedback_snippets)
    resp = complete(messages, temperature=0.1, operation="documento-funcional", response_format={"type": "json_object"})
    data = _safe_json_loads(resp)
    return data

def _add_heading(doc: Document, text: str, level: int):
    run = doc.add_heading(level=level).add_run(text)
    run.font.size = Pt(14 if level >= 2 else 16)

def _add_list(doc: Document, items: List[Any]):
    for it in items or []:
        p = doc.add_paragraph(str(it))
        p.style = "List Bullet"

def _add_table_hu(doc: Document, historias: List[Dict[str, Any]]):
    if not historias:
        return
    table = doc.add_table(rows=1, cols=5)
    hdr = table.rows[0].cells
    headers = ["ID", "Como", "Quiero", "Para", "Criterios de aceptación"]
    for i, h in enumerate(headers):
        hdr[i].text = h
    for hu in historias:
        row = table.add_row().cells
        row[0].text = str(hu.get("ID", "HU"))
        row[1].text = str(hu.get("Como", ""))
        row[2].text = str(hu.get("Quiero", ""))
        row[3].text = str(hu.get("Para", ""))
        ca = hu.get("CriteriosDeAceptacion", []) or []
        row[4].text = "\n".join([f"- {x}" for x in ca])

def functional_json_to_docx(data: Dict[str, Any], out_path: str):
    doc = Document()
    # Título
    doc.add_heading(data.get("Titulo", "Documento Funcional"), 0)

    # Resumen
    if data.get("ResumenEjecutivo"):
        _add_heading(doc, "Resumen ejecutivo", 1)
        doc.add_paragraph(str(data["ResumenEjecutivo"]))

    # Objetivos & Alcance
    if data.get("Objetivos"):
        _add_heading(doc, "Objetivos", 1)
        _add_list(doc, data["Objetivos"])
    if data.get("Alcance"):
        _add_heading(doc, "Alcance (In-scope)", 1)
        _add_list(doc, data["Alcance"])
    if data.get("FueraDeAlcance"):
        _add_heading(doc, "Fuera de alcance (Out-of-scope)", 1)
        _add_list(doc, data["FueraDeAlcance"])

    # Actores
    if data.get("Actores"):
        _add_heading(doc, "Actores", 1)
        _add_list(doc, data["Actores"])

    # Historias
    if data.get("HistoriasDeUsuario"):
        _add_heading(doc, "Historias de usuario", 1)
        _add_table_hu(doc, data["HistoriasDeUsuario"])

    # Reglas de negocio
    if data.get("ReglasDeNegocio"):
        _add_heading(doc, "Reglas de negocio", 1)
        _add_list(doc, data["ReglasDeNegocio"])

    # Flujos
    flujos = data.get("Flujos") or {}
    if flujos:
        _add_heading(doc, "Flujos", 1)
        principal = flujos.get("Principal") or []
        if principal:
            _add_heading(doc, "Flujo principal", 2)
            for idx, paso in enumerate(principal, 1):
                doc.add_paragraph(f"{idx}. {paso}")
        alternos = flujos.get("Alternativos") or []
        if alternos:
            _add_heading(doc, "Flujos alternativos", 2)
            for alt in alternos:
                doc.add_paragraph().add_run("\n").add_break(WD_BREAK.LINE)
                for idx, paso in enumerate(alt, 1):
                    doc.add_paragraph(f"{idx}. {paso}")

    # Casos borde
    if data.get("CasosBorde"):
        _add_heading(doc, "Casos borde", 1)
        _add_list(doc, data["CasosBorde"])

    # Datos de prueba
    if data.get("DatosDePrueba"):
        _add_heading(doc, "Datos de prueba (ejemplos)", 1)
        _add_list(doc, data["DatosDePrueba"])

    # Criterios de aceptación globales
    if data.get("CriteriosDeAceptacionGlobales"):
        _add_heading(doc, "Criterios de aceptación (globales)", 1)
        _add_list(doc, data["CriteriosDeAceptacionGlobales"])

    # NFR
    if data.get("RequisitosNoFuncionales"):
        _add_heading(doc, "Requisitos NO funcionales", 1)
        _add_list(doc, data["RequisitosNoFuncionales"])

    # Dependencias & Integraciones
    if data.get("Dependencias"):
        _add_heading(doc, "Dependencias", 1)
        _add_list(doc, data["Dependencias"])
    if data.get("Integraciones"):
        _add_heading(doc, "Integraciones", 1)
        _add_list(doc, data["Integraciones"])

    # Supuestos & Riesgos
    if data.get("Supuestos"):
        _add_heading(doc, "Supuestos", 1)
        _add_list(doc, data["Supuestos"])
    if data.get("Riesgos"):
        _add_heading(doc, "Riesgos", 1)
        _add_list(doc, data["Riesgos"])

    doc.save(out_path)
