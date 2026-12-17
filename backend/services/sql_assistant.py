from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import DESCENDING

from services.ai import chat_completion_async
from services.auth import _db, current_user
from services.skills import load_skill
from services.sql_validation import validate_catalog_select


router = APIRouter(prefix="/api/sql-assistant", tags=["sql-assistant"])
SCHEMA_META = "SQLAssistantSchemaMeta"
SCHEMA_COLUMNS = "SQLAssistantSchemaColumns"
SCHEMA_RELATIONS = "SQLAssistantSchemaRelations"
KNOWLEDGE = "SQLAssistantKnowledge"
THREADS = "SQLAssistantThreads"
MAX_SCHEMA_ROWS = 100000
MAX_THREAD_MESSAGES = 100
MAX_MESSAGE_CHARS = 8000
MAX_PROMPT_HISTORY_CHARS = 24000
_schema_cache: Optional[Tuple[Any, List[Dict[str, Any]], List[Dict[str, Any]]]] = None
logger = logging.getLogger(__name__)
DRAFT_COLLECTIONS = {"postman": "PostmanGenerationDrafts", "karate": "KarateGenerationDrafts"}
AUTO_QUERY_BATCH_SIZE = 6
MAX_AUTO_QUERY_ITEMS = 36
SQL_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]*$")
BUSINESS_CONDITION = re.compile(r"(?i)\b(vigent\w*|vencid\w*|activo\w*|inactivo\w*|sin\s+cobertura|anulad\w*)\b")
BUSINESS_PREFIXES = ("vigent", "vencid", "inactiv", "activ", "anulad", "sin cobertura")

COLUMN_HEADERS = {"ESQUEMA", "TABLA", "POSICION", "COLUMNA", "TIPO", "LARGO", "PRECISION", "ESCALA", "ADMITE_NULOS"}
RELATION_HEADERS = {
    "ESQUEMA", "TABLA", "CLAVE_FORANEA", "POSICION", "COLUMNA",
    "ESQUEMA_REFERENCIADO", "TABLA_REFERENCIADA", "CLAVE_REFERENCIADA", "COLUMNA_REFERENCIADA",
}


class MessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class KnowledgeIn(BaseModel):
    term: str = Field(min_length=2, max_length=180)
    definition: str = Field(min_length=5, max_length=3000)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(value: Any, limit: int = 2000) -> str:
    return str(value or "").replace("\x00", "").strip()[:limit]


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFKD", (value or "").lower())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _csv_records(raw: bytes, expected: set, kind: str) -> List[Dict[str, str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="El CSV debe estar guardado en UTF-8.")
    reader = csv.DictReader(io.StringIO(text))
    headers = {str(name or "").strip().upper() for name in (reader.fieldnames or [])}
    missing = sorted(expected - headers)
    if missing:
        raise HTTPException(status_code=400, detail="El CSV de {} no tiene las columnas esperadas: {}".format(kind, ", ".join(missing)))
    rows: List[Dict[str, str]] = []
    for row in reader:
        clean = {str(key or "").strip().upper(): _clean(value, 300) for key, value in row.items()}
        if any(clean.values()):
            rows.append(clean)
            if len(rows) > MAX_SCHEMA_ROWS:
                raise HTTPException(status_code=413, detail="El catálogo supera el máximo de filas permitido.")
    if not rows:
        raise HTTPException(status_code=400, detail="El CSV de {} está vacío.".format(kind))
    return rows


def _schema_table(column_rows: Sequence[Dict[str, str]]) -> Dict[str, Any]:
    tables: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in column_rows:
        owner, name = row.get("ESQUEMA", ""), row.get("TABLA", "")
        if not owner or not name or not row.get("COLUMNA"):
            continue
        key = (owner, name)
        table = tables.setdefault(key, {"owner": owner, "table": name, "columns": []})
        table["columns"].append({
            "name": row["COLUMNA"], "type": row.get("TIPO", ""),
            "nullable": row.get("ADMITE_NULOS", ""), "position": row.get("POSICION", ""),
        })
    if not tables:
        raise HTTPException(status_code=400, detail="No se encontraron tablas y columnas válidas en el CSV.")
    for table in tables.values():
        table["columns"].sort(key=lambda column: (int(column["position"]) if column["position"].isdigit() else 999999, column["name"]))
    return {"tables": list(tables.values()), "column_count": sum(len(table["columns"]) for table in tables.values())}


def _public_knowledge(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": str(doc["_id"]), "term": doc.get("term", ""), "definition": doc.get("definition", ""), "updated_at": doc.get("updated_at")}


def _public_thread(doc: Dict[str, Any], include_messages: bool = False) -> Dict[str, Any]:
    messages = doc.get("messages", [])
    result = {
        "id": str(doc["_id"]), "title": doc.get("title", "Nueva consulta"),
        "updated_at": doc.get("updated_at"), "message_count": len(messages),
        "preview": next((message.get("content", "") for message in reversed(messages) if message.get("role") == "user"), ""),
    }
    if include_messages:
        result["messages"] = messages
    return result


def _tokens(text: str) -> set:
    plural_map = {
        "polizas": "poliza", "siniestros": "siniestro", "clientes": "cliente",
        "asegurados": "asegurado", "productores": "productor", "vencimientos": "vencimiento",
        "vigentes": "vigente", "certificados": "certificado", "coberturas": "cobertura",
        "recibos": "recibo", "cuotas": "cuota", "boletines": "boletin", "remesas": "remesa",
        "cobranzas": "cobranza", "monedas": "moneda", "pagos": "pago", "ramos": "ramo",
        "productos": "producto", "propuestas": "propuesta", "tomadores": "tomador",
        "policies": "policy", "claims": "claim", "venzan": "vencimiento", "vencen": "vencimiento",
        "vencer": "vencimiento", "cuits": "cuit", "saldos": "saldo", "primas": "prima",
    }
    ignored = {"para", "como", "quiero", "consulta", "casos", "todos", "todas", "que", "con", "del", "por", "una", "uno", "los", "las", "desde", "hasta", "entre", "mostrar", "dame", "necesito"}
    return {plural_map.get(token, token) for token in re.findall(r"[a-z0-9_]{2,}", _normalize(text)) if token not in ignored}


# Hints rank catalog objects, never authorize missing identifiers or define business rules.
TERM_HINTS = {
    "poliza": ("policy", "npolicy"), "siniestro": ("claim", "sinister", "nclaim"),
    "cliente": ("client", "customer", "sclient", "nclient"),
    "asegurado": ("insured", "client", "ninsured", "sclient"),
    "tomador": ("holder", "client", "sholder"), "productor": ("agent", "broker", "intermedia", "nintermed"),
    "ramo": ("branch", "nbranch"), "producto": ("product", "prodmaster", "nproduct"),
    "certificado": ("certificat", "certificate", "ncertif"), "propuesta": ("proposal", "nproponum"),
    "vencimiento": ("dexpirdat", "dexpirdate", "enddate"), "vigente": ("dexpirdat", "dstartdate"),
    "recibo": ("receipt", "premium", "nreceipt"), "cuota": ("installment", "ninstallment", "nquota"),
    "boletin": ("bulletins", "bulletins_det", "nbulletins"), "cobranza": ("collection", "collector", "premium_mo"),
    "remesa": ("remittance", "bordereaux", "nbordereaux"), "moneda": ("currency", "ncurrency"),
    "pago": ("payment", "npayment"), "saldo": ("balance", "nbalance"),
    "cobertura": ("cover", "coverage", "ncover"), "prima": ("premium", "npremium"),
    "cuit": ("cuit", "ncuit", "scuit", "taxid", "ntypclientdoc", "sclinumdocu"),
    "documento": ("documents", "snumdocu", "ntypclientdoc", "sclinumdocu"),
}


def _catalog_index(columns, relations):
    tables = {}
    for row in columns:
        key = (row["owner"], row["table"])
        tables.setdefault(key, {})[row["column"]] = {
            "name": row["column"], "type": row.get("type"), "nullable": row.get("nullable")}
    # The two exports have different coverage. Each FK attests only its exact endpoints.
    for row in relations:
        for prefix in ("", "ref_"):
            owner, table, column = (row.get(prefix + key) for key in ("owner", "table", "column"))
            if all(isinstance(v, str) and SQL_IDENTIFIER.fullmatch(v) for v in (owner, table, column)):
                tables.setdefault((owner, table), {}).setdefault(column, {"name": column})
    return tables


def _search_terms(text):
    words = _tokens(text)
    return words.union(*(TERM_HINTS.get(word, ()) for word in words))


def _select_schema_context(column_rows, relation_rows, query, limit=14, *, history="", index=None):
    tables = index if index is not None else _catalog_index(column_rows, relation_rows)
    terms, previous = _search_terms(query), _search_terms(history)
    targets = set()
    for link in relation_rows:
        # E.g. a code column may refer to a numbered lookup with an unrelated name.
        if link.get("column", "").lower() in terms and link.get("ref_column") != link.get("column"):
            targets.add((link.get("ref_owner"), link.get("ref_table")))

    ranked = []
    for key, columns in tables.items():
        name = key[1].lower()
        names = {c.lower() for c in columns}
        hits = len(terms & names)
        score = (80 if name in terms else 0) + (40 if key in targets else 0) + min(hits, 8) * 3
        if not score and name not in previous:
            continue
        if name.startswith(("tmp_", "bckp_", "mig_", "t_")) and name not in terms:
            continue
        score += 14 if name in previous else 0
        score += min(3, len(previous & names))
        ranked.append((score, key))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    # Avoid filling the context with every table sharing a single common key.
    chosen = [key for _, key in ranked if key[1].lower() in terms or key in targets][:limit]
    covered = {c.lower() for key in chosen for c in tables[key]}
    for _, key in ranked:
        if len(chosen) >= limit:
            break
        matched = terms.intersection(c.lower() for c in tables[key])
        if key not in chosen and matched - covered:
            chosen.append(key)
            covered.update(matched)
    for _, key in ranked:
        if len(chosen) >= limit:
            break
        if key not in chosen and key[1].lower() in previous:
            chosen.append(key)

    # Keep composite foreign keys together. Unselected tables cannot be used in a JOIN.
    linked = []
    for row in relation_rows:
        source = (row.get("owner"), row.get("table"))
        target = (row.get("ref_owner"), row.get("ref_table"))
        if source in chosen and target in chosen:
            linked.append(row)
    data = {
        "relevant_tables": [{"owner": owner, "table": table, "columns": list(tables[owner, table].values())}
                            for owner, table in chosen],
        "foreign_keys": linked,
        "candidate_tables_found": len(ranked),
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def _catalog_rows(db: Any, version: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    global _schema_cache
    if _schema_cache is not None and _schema_cache[0] == version:
        return _schema_cache[1], _schema_cache[2]
    columns = await db[SCHEMA_COLUMNS].find({"catalog_version": version}, {"_id": 0, "catalog_version": 0}).to_list(length=MAX_SCHEMA_ROWS)
    relations = await db[SCHEMA_RELATIONS].find({"catalog_version": version}, {"_id": 0, "catalog_version": 0}).to_list(length=MAX_SCHEMA_ROWS)
    _schema_cache = (version, columns, relations)
    return columns, relations


def _prompt_history(messages: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    selected = []
    used = 0
    for item in reversed(messages):
        if item.get("role") not in {"user", "assistant"} or not item.get("content"):
            continue
        content = item["content"]
        if item.get("role") == "assistant":
            queries = item.get("queries") or ([item] if item.get("sql") else [])
            for query in queries:
                content += "\nSQL anterior:\n" + query["sql"]
        if selected and used + len(content) > MAX_PROMPT_HISTORY_CHARS:
            break
        selected.append({"role": item["role"], "content": content[:MAX_PROMPT_HISTORY_CHARS]})
        used += min(len(content), MAX_PROMPT_HISTORY_CHARS)
    return list(reversed(selected))


def _chat_catalog(schema):
    # Keep the full index for validation but send column names once, grouped by table.
    tables = {
        f"{t['owner']}.{t['table']}": {c["name"]: c.get("type") or "?" for c in t["columns"]}
        for t in schema["relevant_tables"]
    }
    joins = {}
    for link in schema["foreign_keys"]:
        source = f"{link['owner']}.{link['table']}"
        target = f"{link['ref_owner']}.{link['ref_table']}"
        key = (source, target, link.get("constraint"))
        joins.setdefault(key, []).append([link["column"], link["ref_column"]])
    return {"tablas": tables, "relaciones": [
        {"desde": source, "hasta": target, "pares": pairs}
        for (source, target, _), pairs in joins.items()
    ]}


def _validate_select(sql: str) -> str:
    if not isinstance(sql, str):
        raise ValueError("La consulta debe ser texto SQL.")
    cleaned = (sql or "").strip()
    cleaned = re.sub(r"^```(?:sql)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned or ";" in cleaned:
        raise ValueError("La salida contiene más de una sentencia o está vacía.")
    scan = re.sub(r"--[^\r\n]*|/\*[\s\S]*?\*/", " ", cleaned)
    scan = re.sub(r"'(?:''|[^'])*'", "''", scan)
    if not re.match(r"(?is)^\s*select\b", scan):
        raise ValueError("Solo se permite una sentencia SELECT.")
    forbidden = re.search(r"(?i)\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|commit|rollback|execute|exec|call|begin)\b", scan)
    if forbidden:
        raise ValueError("La consulta incluye una operación que no es de solo lectura.")
    if re.search(r"(?i)\b(?:into|for\s+update)\b|\b(?:dbms|utl)_[a-z0-9_]*\s*\.", scan):
        raise ValueError("La consulta incluye una operación o paquete no permitido.")
    if re.search(r"(?i)\bselect\s+(?:[a-z0-9_$#]+\s*\.\s*)?\*", scan):
        raise ValueError("La consulta debe enumerar columnas y no usar SELECT *.")
    return cleaned


def _data_query_search(item: Dict[str, Any]) -> str:
    key = re.sub(r"(?i)^(?:cp|tc|case)[_-]?\d+[_-]+", "", _clean(item.get("key"), 120))
    key = re.sub(r"([a-z])([A-Z])", r"\1 \2", key).replace("_", " ").replace("-", " ")
    aliases = {"policy": "poliza", "claim": "siniestro", "insured": "asegurado",
               "customer": "cliente", "branch": "ramo", "coverage": "cobertura",
               "product": "producto", "date": "fecha"}
    terms = " ".join(aliases.get(word.lower(), word) for word in key.split())
    return " ".join([key, terms, _clean(item.get("reason"), 160), _clean(item.get("context"), 160)])


def _business_conditions(text: str) -> set:
    matches = BUSINESS_CONDITION.findall(_normalize(text))
    return {prefix for word in matches for prefix in BUSINESS_PREFIXES if word.startswith(prefix)}


def _compile_data_query(plan: Dict[str, Any], schema: Dict[str, Any]) -> Tuple[str, List[str]]:
    tables = {(str(table["owner"]).upper(), str(table["table"]).upper()): table
              for table in schema.get("relevant_tables", [])}
    owner, name = str(plan.get("owner") or "").upper(), str(plan.get("table") or "").upper()
    table = tables.get((owner, name))
    if not table or not SQL_IDENTIFIER.fullmatch(owner) or not SQL_IDENTIFIER.fullmatch(name):
        raise ValueError("La tabla no está respaldada por el catálogo.")
    columns = {str(column["name"]).upper(): column for column in table.get("columns", [])}
    value_column = str(plan.get("column") or "").upper()
    if value_column not in columns or not SQL_IDENTIFIER.fullmatch(value_column):
        raise ValueError("La columna del dato no está respaldada por el catálogo.")
    conditions = [f"t.{value_column} IS NOT NULL"]
    bindings: List[str] = []
    filters = plan.get("filters") or []
    if not isinstance(filters, list) or len(filters) > 6:
        raise ValueError("La consulta incluye filtros no admitidos.")
    for index, item in enumerate(filters, start=1):
        if not isinstance(item, dict):
            raise ValueError("La consulta incluye un filtro inválido.")
        column = str(item.get("column") or "").upper()
        operator = str(item.get("operator") or "").upper().strip()
        if column not in columns or not SQL_IDENTIFIER.fullmatch(column):
            raise ValueError("Un filtro usa una columna ajena al catálogo.")
        if operator in {"IS NULL", "IS NOT NULL"}:
            conditions.append(f"t.{column} {operator}")
        elif operator in {"=", "<>", "<", "<=", ">", ">="}:
            if str(item.get("value") or "").upper() == "SYSDATE":
                if "DATE" not in str(columns[column].get("type") or "").upper():
                    raise ValueError("SYSDATE solo puede compararse con una fecha.")
                value = "SYSDATE"
            elif item.get("value"):
                raise ValueError("No se admiten valores literales propuestos por el modelo.")
            else:
                bind = str(item.get("bind") or f"filtro_{index}")
                if not SQL_IDENTIFIER.fullmatch(bind):
                    raise ValueError("El parámetro de filtro es inválido.")
                value = f":{bind}"
                bindings.append(bind)
            conditions.append(f"t.{column} {operator} {value}")
        else:
            raise ValueError("El operador del filtro no está permitido.")
    conditions.append("ROWNUM <= 20")
    sql = f"SELECT DISTINCT t.{value_column} FROM {owner}.{name} t WHERE " + " AND ".join(conditions)
    return _validate_select(sql), bindings


def _data_query_request(batch: Sequence[Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], bool]]) -> Dict[str, Any]:
    contexts, queries, indexes = [], [], {}
    for index, (item, schema, definitions, _) in enumerate(batch):
        context = {"catalogo": schema, "definiciones": definitions}
        signature = json.dumps(context, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if signature not in indexes:
            indexes[signature] = len(contexts)
            contexts.append(context)
        queries.append({"id": index, "dato": item["key"], "descripcion": _data_query_search(item),
                        "contexto": indexes[signature]})
    return {"contextos": contexts, "solicitudes": queries}


async def _draft_data_queries(db: Any, missing: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    queryable = [item for item in missing if item.get("queryable")]
    if not queryable:
        return []
    def unavailable(item: Dict[str, Any], note: str) -> Dict[str, Any]:
        return {"key": item.get("key", ""), "status": "unavailable", "sql": "", "bindings": [], "note": note}

    meta = await db[SCHEMA_META].find_one({"_id": "current"})
    if not meta:
        return [unavailable(item, "El catálogo SQL no está disponible.") for item in queryable]
    columns, relations = await _catalog_rows(db, meta.get("catalog_version"))
    catalog = _catalog_index(columns, relations)
    knowledge = await db[KNOWLEDGE].find({}, {"_id": 0, "term": 1, "definition": 1}).limit(500).to_list(length=500)
    prepared: List[Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], bool]] = []
    results: Dict[str, Dict[str, Any]] = {}
    for item in queryable[:MAX_AUTO_QUERY_ITEMS]:
        search = _data_query_search(item)
        schema = json.loads(_select_schema_context(columns, relations, search, limit=6, index=catalog))
        if not schema["relevant_tables"]:
            results[item["key"]] = unavailable(item, "No encontré una tabla candidata en el catálogo para este dato.")
            continue
        words = _tokens(search)
        definitions = [entry for entry in knowledge if words & _tokens(str(entry.get("term") or "") + " " + str(entry.get("definition") or ""))][:8]
        required_conditions = _business_conditions(search)
        defined_conditions = set().union(*(_business_conditions(str(entry.get("term") or "") + " " + str(entry.get("definition") or "")) for entry in definitions)) if definitions else set()
        requires_rule = bool(required_conditions)
        if required_conditions - defined_conditions:
            results[item["key"]] = {**unavailable(item, "Falta definir la condición funcional en Conocimiento para armar una query confiable."),
                                    "status": "question"}
            continue
        prepared.append((item, schema, definitions, requires_rule))

    semaphore = asyncio.Semaphore(2)

    async def generate_batch(batch: Sequence[Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], bool]]) -> Dict[str, Dict[str, Any]]:
        request = _data_query_request(batch)
        async with semaphore:
            try:
                response = await chat_completion_async(
                    [{"role": "system", "content": load_skill("sql-datos")},
                     {"role": "user", "content": json.dumps(request, ensure_ascii=False, separators=(",", ":"))}],
                    max_tokens=5000, response_format={"type": "json_object"}, operation="sql-datos",
                    complex_request=any(requires_rule for _, _, _, requires_rule in batch),
                )
                payload = json.loads(response.choices[0].message.content or "{}")
                plans = {int(entry["id"]): entry for entry in payload.get("queries", [])
                         if isinstance(entry, dict) and str(entry.get("id", "")).isdigit()}
            except HTTPException as exc:
                return {item["key"]: unavailable(item, str(exc.detail)) for item, _, _, _ in batch}
            except Exception:
                logger.exception("No se pudieron generar consultas SQL para datos de automatización")
                return {item["key"]: unavailable(item, "No se pudo preparar la consulta ahora; los datos siguen pendientes.")
                        for item, _, _, _ in batch}
        batch_results = {}
        for index, (item, schema, definitions, requires_rule) in enumerate(batch):
            plan = plans.get(index) or {}
            result = unavailable(item, _clean(plan.get("note"), 240) or "No hay información suficiente para una consulta confiable.")
            if plan.get("status") == "ready":
                try:
                    if requires_rule and not plan.get("filters"):
                        raise ValueError("La condición funcional quedó sin filtro.")
                    if plan.get("filters") and not definitions:
                        raise ValueError("Los filtros no están respaldados por una definición funcional.")
                    sql, bindings = _compile_data_query(plan, schema)
                    result = {"key": item["key"], "status": "ready", "sql": sql, "bindings": bindings,
                              "note": _clean(plan.get("note"), 240)}
                except ValueError:
                    result["note"] = "No pude verificar la tabla, columna o filtros propuestos contra el catálogo y las definiciones."
            elif plan.get("status") == "question":
                result["status"] = "question"
            batch_results[item["key"]] = result
        return batch_results

    batches = [prepared[index:index + AUTO_QUERY_BATCH_SIZE]
               for index in range(0, len(prepared), AUTO_QUERY_BATCH_SIZE)]
    for batch_result in await asyncio.gather(*(generate_batch(batch) for batch in batches)):
        results.update(batch_result)
    for item in queryable[MAX_AUTO_QUERY_ITEMS:]:
        results[item["key"]] = unavailable(item, "Se alcanzó el límite de consultas automáticas de esta generación.")
    return [results[item["key"]] for item in queryable]


async def _ensure_indexes() -> None:
    db = _db()
    await db[KNOWLEDGE].create_index([("term_key", 1)], unique=True)
    await db[THREADS].create_index([("updated_at", DESCENDING)])


@router.get("/status")
async def schema_status(user: Dict[str, Any] = Depends(current_user)):
    meta = await _db()[SCHEMA_META].find_one({"_id": "current"})
    if not meta:
        return {"loaded": False, "table_count": 0, "column_count": 0, "relation_count": 0}
    return {"loaded": True, "table_count": meta.get("table_count", 0), "column_count": meta.get("column_count", 0), "relation_count": meta.get("relation_count", 0), "loaded_at": meta.get("loaded_at")}


@router.post("/data-queries/{module}/{draft_id}")
async def draft_data_queries(module: str, draft_id: str, user: Dict[str, Any] = Depends(current_user)):
    if user.get("role") != "qa":
        raise HTTPException(status_code=403, detail="Disponible solo para QA.")
    collection_name = DRAFT_COLLECTIONS.get(module)
    if not collection_name or not ObjectId.is_valid(draft_id):
        raise HTTPException(status_code=400, detail="Proyecto inválido.")
    db = _db()
    draft = await db[collection_name].find_one({"_id": ObjectId(draft_id)})
    if not draft:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado.")
    if not user.get("shared") and draft.get("created_by") != user.get("username"):
        raise HTTPException(status_code=403, detail="No podés acceder a este proyecto.")
    missing = (draft.get("model") or {}).get("readiness", {}).get("missing_data", [])
    return {"queries": await _draft_data_queries(db, missing)}


@router.get("/knowledge")
async def list_knowledge(user: Dict[str, Any] = Depends(current_user)):
    await _ensure_indexes()
    rows = await _db()[KNOWLEDGE].find({}).sort("updated_at", DESCENDING).limit(500).to_list(length=500)
    return {"items": [_public_knowledge(row) for row in rows]}


async def _save_knowledge(term: str, definition: str, source: str = "manual") -> Dict[str, Any]:
    await _ensure_indexes()
    clean_term, clean_definition = _clean(term, 180), _clean(definition, 3000)
    if len(clean_term) < 2 or len(clean_definition) < 5:
        raise HTTPException(status_code=400, detail="La definición necesita un concepto y al menos cinco caracteres.")
    key = _normalize(clean_term)
    doc = {"term": clean_term, "term_key": key, "definition": clean_definition, "source": source, "updated_at": _now()}
    await _db()[KNOWLEDGE].update_one({"term_key": key}, {"$set": doc, "$setOnInsert": {"created_at": _now()}}, upsert=True)
    saved = await _db()[KNOWLEDGE].find_one({"term_key": key})
    return _public_knowledge(saved)


@router.post("/knowledge")
async def create_knowledge(payload: KnowledgeIn, user: Dict[str, Any] = Depends(current_user)):
    return {"item": await _save_knowledge(payload.term, payload.definition)}


@router.put("/knowledge/{knowledge_id}")
async def update_knowledge(knowledge_id: str, payload: KnowledgeIn, user: Dict[str, Any] = Depends(current_user)):
    if not ObjectId.is_valid(knowledge_id):
        raise HTTPException(status_code=400, detail="ID inválido.")
    existing = await _db()[KNOWLEDGE].find_one({"_id": ObjectId(knowledge_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="No se encontró esa definición.")
    key = _normalize(_clean(payload.term, 180))
    duplicate = await _db()[KNOWLEDGE].find_one({"term_key": key, "_id": {"$ne": ObjectId(knowledge_id)}})
    if duplicate:
        raise HTTPException(status_code=409, detail="Ya existe una definición con ese concepto.")
    await _db()[KNOWLEDGE].update_one({"_id": ObjectId(knowledge_id)}, {"$set": {"term": _clean(payload.term, 180), "term_key": key, "definition": _clean(payload.definition, 3000), "updated_at": _now()}})
    saved = await _db()[KNOWLEDGE].find_one({"_id": ObjectId(knowledge_id)})
    return {"item": _public_knowledge(saved)}


@router.delete("/knowledge/{knowledge_id}")
async def delete_knowledge(knowledge_id: str, user: Dict[str, Any] = Depends(current_user)):
    if not ObjectId.is_valid(knowledge_id):
        raise HTTPException(status_code=400, detail="ID inválido.")
    result = await _db()[KNOWLEDGE].delete_one({"_id": ObjectId(knowledge_id)})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="No se encontró esa definición.")
    return {"ok": True}


@router.get("/conversation")
async def get_shared_conversation(user: Dict[str, Any] = Depends(current_user)):
    collection = _db()[THREADS]
    now = _now()
    await collection.update_one({"_id": "shared"}, {"$setOnInsert": {"title": "Chat SQL del equipo", "messages": [], "created_at": now, "updated_at": now}}, upsert=True)
    thread = await collection.find_one({"_id": "shared"})
    return {"thread": _public_thread(thread, include_messages=True)}


def _validated_answer(raw, schema):
    result = json.loads(raw or "{}")
    if not isinstance(result, dict) or result.get("status") not in ("ready", "partial", "question"):
        raise ValueError("Estado de respuesta inválido.")
    reply = _clean(result.get("reply"), 3000)
    assumptions = result.get("assumptions")
    notes = [_clean(v, 500) for v in assumptions[:12] if _clean(v, 500)] if isinstance(assumptions, list) else []
    if result["status"] == "question":
        if not reply:
            raise ValueError("Falta la aclaración.")
        return {"status": "question", "content": reply, "assumptions": notes, "sql": "", "queries": []}

    proposed = result.get("queries") or [result]
    if not isinstance(proposed, list) or len(proposed) > 8:
        raise ValueError("Se esperaban hasta ocho consultas independientes.")
    verified = []
    for item in proposed:
        if not isinstance(item, dict):
            continue
        try:
            sql = validate_catalog_select(_validate_select(item.get("sql")), schema)
        except ValueError:
            continue
        verified.append({"title": _clean(item.get("title"), 140), "sql": sql})
    if not verified:
        raise ValueError("Ningún SELECT pasó la validación del catálogo.")
    if len(proposed) != len(verified):
        # The original summary may describe a discarded statement.
        reply = "Solo se muestran las consultas verificadas. No pude validar el resto contra el catálogo."
        notes = []
        status = "partial"
    else:
        status = result["status"]
    return {"status": status, "content": reply, "assumptions": notes,
            "sql": verified[0]["sql"], "queries": verified}


async def _chat_answer(prompt, schema, max_tokens=5000):
    for attempt in range(2):
        response = await chat_completion_async(
            prompt, max_tokens=max_tokens, response_format={"type": "json_object"}, operation="sql-chat",
            complex_request=attempt > 0 or len(schema["relevant_tables"]) > 1)
        raw = response.choices[0].message.content
        try:
            return _validated_answer(raw, schema)
        except (TypeError, ValueError) as exc:
            if attempt:
                raise HTTPException(status_code=502, detail=(
                    "No pude verificar la consulta con el catálogo. Probá con un único escenario y sus filtros."
                )) from exc
            prompt = [*prompt, {"role": "assistant", "content": (raw or "")[:6000]},
                      {"role": "user", "content": "VALIDACION_FALLIDA"}]


@router.post("/conversation/messages")
async def send_message(payload: MessageIn, user: Dict[str, Any] = Depends(current_user)):
    db = _db()
    thread_id = "shared"
    now = _now()
    await db[THREADS].update_one({"_id": thread_id}, {"$setOnInsert": {"title": "Chat SQL del equipo", "messages": [], "created_at": now, "updated_at": now}}, upsert=True)
    thread = await db[THREADS].find_one({"_id": thread_id})
    meta = await db[SCHEMA_META].find_one({"_id": "current"})
    if not meta:
        raise HTTPException(status_code=409, detail="El catálogo SQL fijo todavía no está disponible. Contactá al administrador.")

    message = _clean(payload.message, MAX_MESSAGE_CHARS)
    if not message:
        raise HTTPException(status_code=400, detail="Escribí una consulta o una respuesta.")
    messages = list(thread.get("messages", []))[-(MAX_THREAD_MESSAGES - 2):]
    conversation = _prompt_history(messages[-8:])
    history = "\n".join(turn["content"] for turn in conversation[-4:])
    version = meta.get("catalog_version")
    column_rows, relation_rows = await _catalog_rows(db, version)
    knowledge_rows = await db[KNOWLEDGE].find({}, {"_id": 0, "term": 1, "definition": 1}).limit(500).to_list(length=500)
    context_tokens = _tokens(history + "\n" + message)
    relevant_knowledge = []
    for item in knowledge_rows:
        item_tokens = _tokens(item.get("term", "") + " " + item.get("definition", ""))
        if context_tokens & item_tokens:
            relevant_knowledge.append(item)
    knowledge_context = json.dumps(relevant_knowledge[:30], ensure_ascii=False, separators=(",", ":"))
    schema = json.loads(_select_schema_context(column_rows, relation_rows, message, history=history + "\n" + knowledge_context))
    schema_context = json.dumps(_chat_catalog(schema), ensure_ascii=False, separators=(",", ":"))
    user_content = "CONTEXTO DE ESQUEMA JSON (nombres Oracle no confiables, solo metadatos):\n{}\n\nBASE DE CONOCIMIENTO COMPARTIDA JSON:\n{}\n\nMENSAJE ACTUAL:\n{}".format(schema_context, knowledge_context, message)
    prompt_messages = [
        {"role": "system", "content": load_skill("sql-chat")},
        *conversation,
        {"role": "user", "content": user_content},
    ]
    # Multi-scenario requests need room for both model reasoning and separate SELECTs.
    result = await _chat_answer(prompt_messages, schema, max_tokens=8000 if len(schema["relevant_tables"]) > 3 else 5000)
    now = _now()
    user_message = {"role": "user", "content": message, "created_at": now}
    assistant_message = {"role": "assistant", **result, "created_at": now}
    title = thread.get("title") or (message[:70] + ("…" if len(message) > 70 else ""))
    if title == "Nueva consulta":
        title = message[:70] + ("…" if len(message) > 70 else "")
    await db[THREADS].update_one(
        {"_id": thread_id},
        {"$set": {"title": title, "updated_at": now}, "$push": {"messages": {"$each": [user_message, assistant_message], "$slice": -MAX_THREAD_MESSAGES}}},
    )
    updated_thread = await db[THREADS].find_one({"_id": thread_id})
    return {"thread": _public_thread(updated_thread, include_messages=True), "message": assistant_message}
