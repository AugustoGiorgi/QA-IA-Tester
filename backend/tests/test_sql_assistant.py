import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from services.skills import load_skill
from services.sql_assistant import (
    COLUMN_HEADERS,
    RELATION_HEADERS,
    _csv_records,
    _schema_table,
    _select_schema_context,
    _chat_catalog,
    _validated_answer,
    _chat_answer,
    _catalog_rows,
    _prompt_history,
    _compile_data_query,
    _draft_data_queries,
    _validate_select,
    draft_data_queries,
    router,
    MessageIn,
    send_message,
    KNOWLEDGE,
    SCHEMA_COLUMNS,
    SCHEMA_META,
    SCHEMA_RELATIONS,
    THREADS,
)


class SqlAssistantTests(unittest.TestCase):
    def test_imports_column_and_relation_csv_headers(self):
        columns = (
            '"ESQUEMA","TABLA","POSICION","COLUMNA","TIPO","LARGO","PRECISION","ESCALA","ADMITE_NULOS"\n'
            '"INSUDB","POLICY",1,"NPOLICY","NUMBER",22,10,0,"N"\n'
            '"INSUDB","POLICY",2,"DEXPIRDAT","DATE",7,,,"Y"\n'
        ).encode()
        relations = (
            '"ESQUEMA","TABLA","CLAVE_FORANEA","POSICION","COLUMNA","ESQUEMA_REFERENCIADO","TABLA_REFERENCIADA","CLAVE_REFERENCIADA","COLUMNA_REFERENCIADA"\n'
            '"INSUDB","POLICY","FK_POLICY_CLIENT",1,"NCLIENT","INSUDB","CLIENT","PK_CLIENT","NCLIENT"\n'
        ).encode()
        column_rows = _csv_records(columns, COLUMN_HEADERS, "columnas")
        relation_rows = _csv_records(relations, RELATION_HEADERS, "relaciones")
        schema = _schema_table(column_rows)
        self.assertEqual(len(schema["tables"]), 1)
        self.assertEqual(schema["column_count"], 2)
        self.assertEqual(relation_rows[0]["TABLA_REFERENCIADA"], "CLIENT")

    def test_rejects_wrong_schema_file(self):
        with self.assertRaises(HTTPException) as raised:
            _csv_records(b"OWNER,TABLE\nA,B\n", COLUMN_HEADERS, "columnas")
        self.assertEqual(raised.exception.status_code, 400)

    def test_retrieves_tables_from_spanish_query_and_relationships(self):
        columns = [
            {"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"},
            {"owner": "INSUDB", "table": "POLICY", "column": "DEXPIRDAT", "type": "DATE"},
            {"owner": "INSUDB", "table": "CLIENT", "column": "NCLIENT", "type": "NUMBER"},
            {"owner": "INSUDB", "table": "CLAIM", "column": "NCLAIM", "type": "NUMBER"},
        ]
        relations = [{"owner": "INSUDB", "table": "POLICY", "column": "NCLIENT", "ref_owner": "INSUDB", "ref_table": "CLIENT", "ref_column": "NCLIENT"}]
        result = _select_schema_context(columns, relations, "buscar pólizas vigentes del cliente")
        self.assertIn('"table":"POLICY"', result)
        self.assertIn('"table":"CLIENT"', result)
        self.assertNotIn('"table":"CLAIM"', result)

    def test_plural_business_words_match_schema_hints(self):
        columns = [{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]
        result = _select_schema_context(columns, [], "pólizas vigentes")
        self.assertIn('"table":"POLICY"', result)

    def test_foreign_keys_supply_only_attested_columns_and_whole_joins(self):
        relations = [
            {"owner": "QA", "table": "PREMIUM", "column": column, "ref_owner": "QA",
             "ref_table": "CERTIFICAT", "ref_column": column, "constraint": "FK_CERT"}
            for column in ("NBRANCH", "NPRODUCT", "NPOLICY", "NCERTIF")
        ] + [
            {"owner": "QA", "table": "BULLETINS_DET", "column": "NRECEIPT",
             "ref_owner": "QA", "ref_table": "PREMIUM", "ref_column": "NRECEIPT"},
            {"owner": "QA", "table": "PREMIUM", "column": "SCLIENT",
             "ref_owner": "QA", "ref_table": "CLIENT", "ref_column": "SCLIENT"},
        ]
        schema = json.loads(_select_schema_context([], relations, "recibos con boletín y certificados de clientes"))
        compact = _chat_catalog(schema)
        self.assertEqual(compact["tablas"]["QA.CLIENT"], {"SCLIENT": "?"})
        self.assertIn("NRECEIPT", compact["tablas"]["QA.PREMIUM"])
        join = next(row for row in compact["relaciones"] if row["hasta"] == "QA.CERTIFICAT")
        self.assertEqual(len(join["pares"]), 4)
        valid = "SELECT p.NRECEIPT FROM QA.PREMIUM p WHERE ROWNUM <= 20"
        answer = _validated_answer(json.dumps({"status": "ready", "sql": valid}), schema)
        self.assertEqual(answer["sql"], valid)
        with self.assertRaises(ValueError):
            _validated_answer(json.dumps({"status": "ready", "sql": "SELECT c.CUIT FROM QA.CLIENT c"}), schema)

    def test_current_request_outranks_unrelated_history_and_finds_currency_reference(self):
        relations = [{"owner": "QA", "table": "OPERACION", "column": "NCURRENCY",
                      "ref_owner": "QA", "ref_table": "TABLE11", "ref_column": "NCODIGINT"}]
        columns = [{"owner": "QA", "table": "CLAIM", "column": "NCLAIM", "type": "NUMBER"}]
        schema = json.loads(_select_schema_context(columns, relations, "dos códigos de moneda",
                                                   limit=2, history="siniestros"))
        self.assertEqual(set(_chat_catalog(schema)["tablas"]), {"QA.OPERACION", "QA.TABLE11"})
        self.assertEqual(len(schema["foreign_keys"]), 1)

    def test_document_candidates_do_not_imply_a_confirmed_cuit_column(self):
        columns = [{"owner": "QA", "table": "MASSIVE_POLICY", "column": name}
                   for name in ("NTYPCLIENTDOC", "SCLINUMDOCU")]
        context = json.loads(_select_schema_context(columns, [], "Necesito CUITs de prueba"))
        source = _chat_catalog(context)["tablas"]["QA.MASSIVE_POLICY"]
        self.assertEqual(set(source), {"NTYPCLIENTDOC", "SCLINUMDOCU"})

    def test_multi_answer_only_keeps_verified_statements_and_preserves_history(self):
        schema = {"relevant_tables": [{"owner": "QA", "table": "POLICY", "columns": [{"name": "NPOLICY"}]}]}
        valid = ["SELECT p.NPOLICY FROM QA.POLICY p", "SELECT COUNT(*) FROM QA.POLICY"]
        proposed = valid + ["DELETE FROM QA.POLICY", "SELECT p.FAKE FROM QA.POLICY p",
                            "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL"]
        answer = _validated_answer(json.dumps({"status": "ready", "reply": "Todas listas",
                                               "queries": [{"sql": sql} for sql in proposed]}), schema)
        self.assertEqual(answer["status"], "partial")
        self.assertEqual([q["sql"] for q in answer["queries"]], valid)
        self.assertNotIn("Todas listas", answer["content"])
        history = _prompt_history([{"role": "assistant", **answer}])
        for sql in valid:
            self.assertIn(sql, history[0]["content"])
        self.assertNotIn("DELETE", str(answer))

    def test_unresolved_request_cannot_include_an_unchecked_query(self):
        answer = _validated_answer(json.dumps({"status": "question", "reply": "¿Cuál es la regla?",
                                               "queries": [{"sql": "SELECT * FROM FAKE"}]}), {})
        self.assertFalse(answer["sql"])
        self.assertFalse(answer["queries"])

    def test_only_accepts_one_read_only_select(self):
        self.assertEqual(_validate_select("SELECT p.NPOLICY FROM INSUDB.POLICY p;"), "SELECT p.NPOLICY FROM INSUDB.POLICY p")
        self.assertEqual(_validate_select("SELECT COUNT(*) FROM INSUDB.POLICY"), "SELECT COUNT(*) FROM INSUDB.POLICY")
        for sql in (
            "SELECT * FROM POLICY",
            "SELECT p.* FROM POLICY p",
            "UPDATE POLICY SET SSTATUS_POL = 'A'",
            "SELECT * FROM POLICY; DELETE FROM POLICY",
            "SELECT NPOLICY INTO :result FROM POLICY",
            "SELECT NPOLICY FROM POLICY FOR UPDATE",
            "SELECT DBMS_LOCK.SLEEP(10) FROM dual",
            "WITH x AS (SELECT 1 FROM dual) SELECT * FROM x",
            "SELECT NPOLICY FROM POLICY /* UPDATE */ WHERE NPOLICY=1; DROP TABLE POLICY",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                _validate_select(sql)

    def test_data_query_plan_uses_only_catalog_identifiers_and_binds(self):
        schema = {"relevant_tables": [{"owner": "INSUDB", "table": "POLICY", "columns": [
            {"name": "NPOLICY", "type": "NUMBER"}, {"name": "SSTATUS_POL", "type": "VARCHAR2"},
        ]}]}
        sql, binds = _compile_data_query({"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY",
                                          "filters": [{"column": "SSTATUS_POL", "operator": "=", "bind": "estado"}]}, schema)
        self.assertIn("SELECT DISTINCT t.NPOLICY FROM INSUDB.POLICY t", sql)
        self.assertIn("t.SSTATUS_POL = :estado", sql)
        self.assertEqual(binds, ["estado"])
        for plan in (
            {"owner": "INSUDB", "table": "NOT_REAL", "column": "NPOLICY"},
            {"owner": "INSUDB", "table": "POLICY", "column": "FAKE"},
            {"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "filters": [{"column": "FAKE", "operator": "="}]},
            {"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "filters": [{"column": "NPOLICY", "operator": "=", "value": "123"}]},
        ):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                _compile_data_query(plan, schema)

    def test_catalog_cannot_be_changed_through_public_upload_route(self):
        routes = {(route.path, tuple(route.methods or [])) for route in router.routes}
        self.assertFalse(any(path.endswith("/schema") and "POST" in methods for path, methods in routes))

    def test_one_persistent_shared_conversation_is_available(self):
        paths = {route.path for route in router.routes}
        self.assertIn("/api/sql-assistant/conversation", paths)
        self.assertIn("/api/sql-assistant/conversation/messages", paths)

    def test_prompt_keeps_prior_sql_with_bounded_history(self):
        history = [
            {"role": "user", "content": "Consultar pólizas"},
            {"role": "assistant", "content": "Consulta lista", "sql": "SELECT p.NPOLICY FROM INSUDB.POLICY p"},
        ]
        prompt = _prompt_history(history)
        self.assertIn("SQL anterior:\nSELECT", prompt[-1]["content"])
        self.assertEqual([item["role"] for item in prompt], ["user", "assistant"])


class AsyncCursor:
    def __init__(self, rows):
        self.rows = rows

    def limit(self, _count):
        return self

    async def to_list(self, length=None):
        return self.rows[:length]


class FakeCollection:
    def __init__(self, one=None, rows=None):
        self.one = one
        self.rows = rows or []
        self.updates = []
        self.find_calls = 0

    async def find_one(self, _query):
        return self.one

    def find(self, _query, _projection=None):
        self.find_calls += 1
        return AsyncCursor(self.rows)

    async def update_one(self, query, update, upsert=False):
        self.updates.append((query, update, upsert))
        if self.one is None and upsert:
            self.one = {"_id": query["_id"], **update.get("$setOnInsert", {})}
        if self.one is not None:
            self.one.update(update.get("$set", {}))
            push = update.get("$push", {}).get("messages")
            if push:
                self.one["messages"] = (self.one.get("messages", []) + push["$each"])[push["$slice"]:]


class FakeDatabase:
    def __init__(self, collections):
        self.collections = collections

    def __getitem__(self, name):
        return self.collections[name]


class SqlAssistantAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_catalog_reference_retried_once_and_never_returned_unchecked(self):
        schema = {"relevant_tables": [{"owner": "QA", "table": "POLICY", "columns": [{"name": "NPOLICY"}]}]}
        def completion(sql):
            content = json.dumps({"status": "ready", "queries": [{"title": "Pólizas", "sql": sql}]})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        bad = completion("SELECT fake FROM QA.POLICY")
        good = completion("SELECT NPOLICY FROM QA.POLICY")
        with patch("services.sql_assistant.chat_completion_async", side_effect=[bad, good]) as ai:
            result = await _chat_answer([], schema)
            self.assertEqual(ai.await_count, 2)
            self.assertEqual(result["queries"][0]["sql"], "SELECT NPOLICY FROM QA.POLICY")
            self.assertFalse(ai.await_args_list[0].kwargs["complex_request"])
            self.assertTrue(ai.await_args_list[1].kwargs["complex_request"])
        with patch("services.sql_assistant.chat_completion_async", return_value=bad) as ai:
            with self.assertRaises(HTTPException) as raised:
                await _chat_answer([], schema)
            self.assertEqual(raised.exception.status_code, 502)
            self.assertEqual(ai.await_count, 2)

    async def test_partial_chat_delivers_multiple_queries_and_reuses_followup(self):
        db = FakeDatabase({
            THREADS: FakeCollection(), SCHEMA_META: FakeCollection(one={"catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "QA", "table": "PREMIUM", "column": "NRECEIPT"}]),
            SCHEMA_RELATIONS: FakeCollection(rows=[{"owner": "QA", "table": "PREMIUM", "column": "NBULLETINS",
                                                  "ref_owner": "QA", "ref_table": "BULLETINS", "ref_column": "NBULLETINS"}]),
            KNOWLEDGE: FakeCollection(),
        })
        payload = {"status": "partial", "reply": "Falta la regla de saldo.",
                   "queries": [{"title": "Recibos", "sql": "SELECT NRECEIPT FROM QA.PREMIUM"},
                               {"title": "Boletines", "sql": "SELECT NBULLETINS FROM QA.BULLETINS"}]}
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        with patch("services.sql_assistant._db", return_value=db), patch("services.sql_assistant._schema_cache", None), \
                patch("services.sql_assistant.chat_completion_async", return_value=response) as ai:
            result = await send_message(MessageIn(message="Recibos, boletines y saldos"), {})
            self.assertEqual(result["thread"]["messages"][-1]["queries"], payload["queries"])
            self.assertTrue(ai.call_args.kwargs["complex_request"])
            await send_message(MessageIn(message="Solo cinco de cada uno"), {})
            self.assertIn("QA.PREMIUM", ai.call_args.args[0][-1]["content"])
            self.assertIn("QA.BULLETINS", ai.call_args.args[0][-1]["content"])
            self.assertEqual(ai.await_count, 2)
            self.assertEqual(db[KNOWLEDGE].updates, [])

    async def test_direct_data_queries_use_catalog_and_exclude_credentials(self):
        collections = {
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(), KNOWLEDGE: FakeCollection(),
        }
        completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"queries": [
            {"id": 0, "status": "ready", "owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "filters": [], "note": "Candidato"},
        ]})))])
        missing = [{"key": "policyNumber", "reason": "Parámetro de ruta", "context": "", "queryable": True},
                   {"key": "password", "reason": "Credencial", "context": "", "queryable": False}]
        with patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock(return_value=completion)) as ai:
            queries = await _draft_data_queries(FakeDatabase(collections), missing)
        self.assertEqual(len(queries), 1)
        self.assertEqual(queries[0]["status"], "ready")
        self.assertIn("INSUDB.POLICY", queries[0]["sql"])
        self.assertNotIn("password", str(ai.call_args))
        self.assertEqual(ai.call_args.args[0][0], {"role": "system", "content": load_skill("sql-datos")})

    async def test_direct_data_queries_never_show_ungrounded_sql(self):
        collections = {
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(), KNOWLEDGE: FakeCollection(),
        }
        completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"queries": [
            {"id": 0, "status": "ready", "owner": "INSUDB", "table": "INVENTED", "column": "NPOLICY", "filters": []},
        ]})))])
        with patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock(return_value=completion)):
            queries = await _draft_data_queries(FakeDatabase(collections), [{"key": "policyNumber", "queryable": True}])
        self.assertEqual(queries[0]["status"], "unavailable")
        self.assertFalse(queries[0]["sql"])

    async def test_direct_query_waits_for_missing_business_definition(self):
        collections = {
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(), KNOWLEDGE: FakeCollection(),
        }
        missing = [{"key": "policyNumber", "reason": "Parámetro de ruta", "context": "Póliza vigente", "queryable": True}]
        with patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock()) as ai:
            queries = await _draft_data_queries(FakeDatabase(collections), missing)
        self.assertEqual(queries[0]["status"], "question")
        self.assertIn("Conocimiento", queries[0]["note"])
        ai.assert_not_called()

    async def test_unrelated_policy_knowledge_does_not_define_vigencia(self):
        collections = {
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(),
            KNOWLEDGE: FakeCollection(rows=[{"term": "Póliza", "definition": "La póliza tiene un número identificador."}]),
        }
        missing = [{"key": "policyNumber", "reason": "Parámetro de ruta", "context": "Póliza vigente", "queryable": True}]
        with patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock()) as ai:
            queries = await _draft_data_queries(FakeDatabase(collections), missing)
        self.assertEqual(queries[0]["status"], "question")
        ai.assert_not_called()

    async def test_model_failure_does_not_fail_the_data_check(self):
        collections = {
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(), KNOWLEDGE: FakeCollection(),
        }
        with patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock(side_effect=RuntimeError("quota"))):
            with patch("services.sql_assistant.logger.exception"):
                queries = await _draft_data_queries(FakeDatabase(collections), [{"key": "policyNumber", "queryable": True}])
        self.assertEqual(queries[0]["status"], "unavailable")
        self.assertFalse(queries[0]["sql"])

    async def test_direct_data_query_checks_draft_ownership(self):
        from bson import ObjectId
        draft_id = str(ObjectId())
        db = FakeDatabase({"PostmanGenerationDrafts": FakeCollection(one={"_id": ObjectId(draft_id), "created_by": "otra", "model": {"readiness": {"missing_data": []}}})})
        with patch("services.sql_assistant._db", return_value=db), patch("services.sql_assistant._draft_data_queries", new=AsyncMock()) as build:
            with self.assertRaises(HTTPException) as raised:
                await draft_data_queries("postman", draft_id, {"role": "qa", "username": "actual", "shared": False})
        self.assertEqual(raised.exception.status_code, 403)
        build.assert_not_called()

    async def test_karate_query_route_uses_its_saved_missing_data(self):
        from bson import ObjectId
        draft_id = str(ObjectId())
        missing = [{"key": "policyNumber", "queryable": True}]
        db = FakeDatabase({"KarateGenerationDrafts": FakeCollection(one={
            "_id": ObjectId(draft_id), "created_by": "shared", "model": {"readiness": {"missing_data": missing}},
        })})
        with patch("services.sql_assistant._db", return_value=db), patch("services.sql_assistant._draft_data_queries", new=AsyncMock(return_value=[{"key": "policyNumber", "status": "question"}])) as build:
            response = await draft_data_queries("karate", draft_id, {"role": "qa", "username": "shared", "shared": True})
        self.assertEqual(response["queries"][0]["key"], "policyNumber")
        build.assert_awaited_once_with(db, missing)

    async def test_catalog_rows_are_reused_until_version_changes(self):
        columns = FakeCollection(rows=[{"column": "NPOLICY"}])
        relations = FakeCollection(rows=[{"column": "NCLIENT"}])
        db = FakeDatabase({SCHEMA_COLUMNS: columns, SCHEMA_RELATIONS: relations})
        with patch("services.sql_assistant._schema_cache", None):
            await _catalog_rows(db, "v1")
            await _catalog_rows(db, "v1")
            await _catalog_rows(db, "v2")
        self.assertEqual(columns.find_calls, 2)
        self.assertEqual(relations.find_calls, 2)

    async def test_normal_chat_does_not_save_definition_to_knowledge(self):
        collections = {
            THREADS: FakeCollection(one={"_id": "shared", "title": "Chat SQL del equipo", "messages": []}),
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(),
            KNOWLEDGE: FakeCollection(),
        }
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"question","reply":"¿Qué significa vigente?","sql":"","assumptions":[],"knowledge":{"term":"póliza vigente","definition":"Estado activo"}}'))])
        with patch("services.sql_assistant._db", return_value=FakeDatabase(collections)), patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", new=AsyncMock(return_value=response)) as ai:
            result = await send_message(MessageIn(message="Vigente significa estado activo"), {"username": "shared"})
        self.assertEqual(result["message"]["status"], "question")
        self.assertEqual(ai.call_args.args[0][0], {"role": "system", "content": load_skill("sql-chat")})
        self.assertEqual(collections[KNOWLEDGE].updates, [])
        self.assertTrue(any("messages" in update.get("$push", {}) for _, update, _ in collections[THREADS].updates))

    async def test_simultaneous_messages_are_both_preserved(self):
        collections = {
            THREADS: FakeCollection(one={"_id": "shared", "title": "Chat SQL del equipo", "messages": []}),
            SCHEMA_META: FakeCollection(one={"_id": "current", "catalog_version": "v1"}),
            SCHEMA_COLUMNS: FakeCollection(rows=[{"owner": "INSUDB", "table": "POLICY", "column": "NPOLICY", "type": "NUMBER"}]),
            SCHEMA_RELATIONS: FakeCollection(),
            KNOWLEDGE: FakeCollection(),
        }
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"question","reply":"¿Qué estado?","sql":"","assumptions":[]}'))])

        async def complete(*_args, **_kwargs):
            await asyncio.sleep(0)
            return response

        with patch("services.sql_assistant._db", return_value=FakeDatabase(collections)), patch("services.sql_assistant._schema_cache", None), patch("services.sql_assistant.chat_completion_async", side_effect=complete):
            await asyncio.gather(
                send_message(MessageIn(message="Primera consulta"), {"username": "shared"}),
                send_message(MessageIn(message="Segunda consulta"), {"username": "shared"}),
            )
        messages = collections[THREADS].one["messages"]
        self.assertEqual(len(messages), 4)
        self.assertEqual({item["content"] for item in messages if item["role"] == "user"}, {"Primera consulta", "Segunda consulta"})


if __name__ == "__main__":
    unittest.main()
