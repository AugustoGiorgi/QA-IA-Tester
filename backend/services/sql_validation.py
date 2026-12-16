"""Static Oracle checks against supplied metadata; never opens a DB connection."""

from collections import defaultdict
from typing import Any, Dict

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError, OptimizeError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope


def validate_catalog_select(sql: str, context: Dict[str, Any]) -> str:
    try:
        tree = parse_one(sql, read="oracle")
        if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            raise ValueError("Se esperaba una consulta SELECT.")
        if any(tree.find_all(exp.Anonymous)):
            raise ValueError("La consulta incluye funciones que no se pueden verificar.")
        schema = defaultdict(dict)
        for item in context.get("relevant_tables", []):
            schema[item["owner"]][item["table"]] = {
                column["name"]: column.get("type") or "UNKNOWN" for column in item["columns"]
            }
        added_owner = False
        sources = [source for scope in traverse_scope(tree) for source in scope.sources.values()
                   if isinstance(source, exp.Table)]
        for table in sources:
            if table.catalog:
                raise ValueError("No se permiten fuentes externas al catalogo.")
            name = table.name if table.this.args.get("quoted") else table.name.upper()
            owner = table.db.upper()
            if name == "DUAL" and owner in {"", "SYS"}:
                schema[owner]["DUAL"] = {"DUMMY": "VARCHAR2"}
                continue
            candidates = [key for key, tables in schema.items() if name in tables and (not owner or owner == key)]
            if len(candidates) != 1:
                raise ValueError("La tabla no esta identificada de forma unica en el catalogo.")
            # Qualification needs an explicit owner when metadata spans schemas.
            table.set("db", exp.to_identifier(candidates[0]))
            added_owner = added_owner or not owner
        output_sql = tree.sql(dialect="oracle") if added_owner else sql
        for column in list(tree.find_all(exp.Column)):
            if not column.table and column.name.upper() == "ROWNUM":
                column.replace(exp.Literal.number(1))
        qualify(tree, dialect="oracle", schema=dict(schema), infer_schema=False,
                validate_qualify_columns=True, allow_partial_qualification=False)
        return output_sql
    except (ParseError, OptimizeError, KeyError, TypeError) as exc:
        raise ValueError("La consulta usa objetos o columnas no respaldados por el catalogo.") from exc
