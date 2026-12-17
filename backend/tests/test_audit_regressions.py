import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from profile_fixture import profile_client
from openpyxl import Workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from main import app, get_db, get_recent_feedback_snippets
from models import Feedback
from services.ai import AIResponseError
from services.generator import _safe_json_loads
from services.playwright_builder import _parse_result, _source_context, _safe_text, _spec, _xlsx_text
from services.skills import skill_messages
from services.sql_assistant import _data_query_request
from services.sql_validation import validate_catalog_select
from utils.excel import to_excel_bytes


class ContextIsolationTests(unittest.TestCase):
    def test_feedback_upload_stores_multipart_notes_and_document_name(self):
        engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Feedback.__table__.create(engine)
        db = sessionmaker(bind=engine)()
        original_overrides = app.dependency_overrides.copy()
        app.dependency_overrides[get_db] = lambda: db
        try:
            with tempfile.TemporaryDirectory() as folder, patch('main.DATA_DIR', Path(folder)), profile_client(app) as client:
                sheet = BytesIO()
                Workbook().save(sheet)
                response = client.post('/api/feedback', files={'file': ('ajustes.xlsx', sheet.getvalue())},
                                       data={'source_doc_name': 'Reserva.docx', 'notes': 'Mostrar identificador'})
            self.assertEqual(response.status_code, 200, response.text)
            saved = db.query(Feedback).one()
            self.assertEqual(saved.source_doc_name, 'Reserva.docx')
            self.assertEqual(saved.notes, 'Mostrar identificador')
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(original_overrides)
            db.close()
            engine.dispose()

    def test_feedback_is_scoped_to_its_source_document(self):
        engine = create_engine("sqlite://")
        Feedback.__table__.create(engine)
        db = sessionmaker(bind=engine)()
        try:
            db.add_all([
                Feedback(filename="a.xlsx", source_doc_name="A.docx", notes="Regla de A", stored_path="a"),
                Feedback(filename="b.xlsx", source_doc_name="B.docx", notes="Regla de B", stored_path="b"),
            ])
            db.commit()
            self.assertEqual(get_recent_feedback_snippets(db), [])
            self.assertEqual(get_recent_feedback_snippets(db, source_doc_name="A.docx"), ["Ajustes previos (a.xlsx): Regla de A"])
        finally:
            db.close()
            engine.dispose()

    def test_identical_feedback_is_sent_only_once(self):
        messages = skill_messages("casos-prueba", "Documento", ["Ajuste", " Ajuste ", ""])
        self.assertEqual(messages[1]["content"].count("Ajuste"), 1)

    def test_sql_batch_shares_metadata_without_losing_per_case_context(self):
        schema = {"relevant_tables": [{"owner": "QA", "table": "RESERVA", "columns": [
            {"name": "ID", "type": "NUMBER"}, {"name": "ESTADO", "type": "VARCHAR2"},
        ]}]}
        definitions = [{"term": "Confirmada", "definition": "ESTADO = C"}]
        batch = [({"key": f"reservaId{i}", "reason": "Identificador"}, schema, definitions, False) for i in range(8)]
        compact = _data_query_request(batch)
        self.assertEqual(len(compact["contextos"]), 1)
        for item in compact["solicitudes"]:
            context = compact["contextos"][item["contexto"]]
            self.assertEqual(context, {"catalogo": schema, "definiciones": definitions})
        legacy = [{"id": i, "dato": item["key"], "catalogo": s, "definiciones": d} for i, (item, s, d, _) in enumerate(batch)]
        self.assertLess(len(json.dumps(compact)), len(json.dumps(legacy)))


class PlaywrightSourceRegressionTests(unittest.TestCase):
    def test_excel_generated_by_cases_screen_is_usable_as_source(self):
        raw = to_excel_bytes([
            {"Caso de Prueba": "1", "Objetivo": "Confirmar reserva", "Funcionalidad": "Reserva", "Resultado Esperado": "ID visible"},
            {"Caso de Prueba": "2", "Objetivo": "Rechazar exceso", "Funcionalidad": "Reserva", "Resultado Esperado": "Reserva rechazada"},
        ])
        _, cases = _xlsx_text(raw, "casos.xlsx")
        self.assertEqual(len(cases), 2)
        self.assertIn("Confirmar reserva", str(cases[0]))
        self.assertIn("Rechazar exceso", str(cases[1]))

    def test_blank_rows_and_zero_data_preserve_real_sheet_coordinates(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["ID", "Escenario", "Datos"])
        sheet.append([None, None, None])
        sheet.append(["CP-01", "Cantidad cero", 0])
        stream = BytesIO()
        workbook.save(stream)
        _, cases = _xlsx_text(stream.getvalue(), "casos.xlsx")
        self.assertEqual(cases[0]["row"], "3")
        self.assertEqual(cases[0]["Datos"], "0")
        self.assertEqual(_safe_text(False), "False")

    def test_duplicate_upload_does_not_repeat_source_or_cases(self):
        sources, cases, frames = _source_context([("casos.txt", b"Regla visible"), ("casos.txt", b"Regla visible")])
        self.assertEqual(len(sources), 1)

    def test_oversized_source_is_rejected_instead_of_silently_truncated(self):
        with self.assertRaises(HTTPException) as raised:
            _source_context([("largo.txt", b"regla " * 10000)])
        self.assertEqual(raised.exception.status_code, 413)

    def test_bad_json_root_returns_a_controlled_error(self):
        with self.assertRaises(HTTPException) as raised:
            _parse_result("[]")
        self.assertEqual(raised.exception.status_code, 502)

    def test_literal_assertion_is_not_replaced_with_visibility(self):
        result = _parse_result(json.dumps({"cases": [{"id": "CP-1", "steps": [{
            "name": "Confirmacion", "action_type": "assert", "target": "mensaje",
            "selector": "#mensaje", "expected": "Reserva confirmada", "assertion": "text",
        }]}]}), '#mensaje muestra "Reserva confirmada"')
        spec = _spec(result["cases"][0], result["selectors"], {}, "https://example.test", {})
        self.assertIn('.toHaveText("Reserva confirmada")', spec)
        self.assertNotIn(".toBeVisible()", spec)
        self.assertNotIn("test.fixme(true", spec)
        self.assertIn("process.env.BASE_URL || qaData.initialUrl", spec)

    def test_unconfirmed_assertion_and_codegen_locator_remain_pending(self):
        result = _parse_result(json.dumps({"cases": [{"steps": [{
            "action_type": "assert", "target": "mensaje", "selector": "page.getByText('Exito')",
            "expected": "Todo guardado", "assertion": "text",
        }]}]}), "page.getByText('Exito')")
        self.assertEqual(result["cases"][0]["steps"][0]["action_type"], "manual")
        self.assertTrue(result["selectors"]["mensaje"].startswith("TODO_SELECTOR:"))
        spec = _spec(result["cases"][0], result["selectors"], {}, "https://example.test", {})
        self.assertIn("test.fixme(true", spec)
        self.assertNotIn(".toBeVisible()", spec)

    def test_missing_navigation_value_is_not_replaced_with_expected_sentence(self):
        case = {"id": "CP-1", "title": "Navegar", "steps": [{
            "action_type": "navigate", "expected": "Reserva guardada",
        }]}
        spec = _spec(case, {}, {}, "https://example.test", {})
        self.assertNotIn('page.goto("Reserva guardada")', spec)
        self.assertIn("test.fixme(true", spec)

    def test_missing_keyboard_action_is_not_assumed_to_be_enter(self):
        case = {"id": "CP-1", "title": "Buscar", "steps": [{
            "action_type": "press", "selector_key": "buscador",
        }]}
        spec = _spec(case, {"buscador": "#buscador"}, {}, "https://example.test", {})
        self.assertNotIn('.press("Enter")', spec)
        self.assertIn("test.fixme(true", spec)

    def test_actions_without_a_result_check_are_visible_as_pending(self):
        result = _parse_result(json.dumps({"cases": [{"steps": [{
            "action_type": "click", "target": "guardar", "selector": "#guardar",
        }]}]}), "#guardar")
        self.assertTrue(any("comprobacion del resultado" in item for item in result["manual_checks"]))
        self.assertIn("test.fixme(true", _spec(result["cases"][0], result["selectors"], {}, "https://example.test", {}))


class StructuredOutputRegressionTests(unittest.TestCase):
    def test_invalid_functional_json_never_falls_back_to_a_fake_document(self):
        for candidate in ("[]", "{}", "No se pudo", '{"Titulo":"Incompleto"}'):
            with self.subTest(candidate=candidate), self.assertRaises(AIResponseError):
                _safe_json_loads(candidate)


class CatalogSqlRegressionTests(unittest.TestCase):
    schema = {"relevant_tables": [
        {"owner": "QA", "table": "RESERVA", "columns": [
            {"name": "ID", "type": "NUMBER"}, {"name": "SALA_ID", "type": "NUMBER"},
            {"name": "INICIO", "type": "DATE"},
        ]},
        {"owner": "QA", "table": "SALA", "columns": [{"name": "ID", "type": "NUMBER"}]},
    ]}

    def test_known_columns_functions_binds_and_nested_selects_are_supported(self):
        queries = [
            "SELECT r.ID FROM QA.RESERVA r WHERE r.ID=:id AND ROWNUM <= 20",
            "SELECT COUNT(*) FROM QA.RESERVA",
            "SELECT r.ID,s.ID FROM QA.RESERVA r JOIN QA.SALA s ON s.ID=r.SALA_ID",
            "SELECT TRUNC(r.INICIO) FROM QA.RESERVA r WHERE r.INICIO<SYSDATE",
            "SELECT q.ID FROM (SELECT r.ID FROM QA.RESERVA r) q",
            "WITH q AS (SELECT r.ID FROM QA.RESERVA r) SELECT q.ID FROM q",
        ]
        for query in queries:
            with self.subTest(query=query):
                self.assertEqual(validate_catalog_select(query, self.schema), query)

    def test_unknown_objects_columns_and_functions_are_not_shown_as_valid(self):
        for query in (
            "SELECT r.FABULADO FROM QA.RESERVA r",
            "SELECT ID FROM QA.TABLA_INVENTADA",
            "SELECT ejecutar_funcion(ID) FROM QA.RESERVA",
            "SELECT ID FROM OTRO.RESERVA",
        ):
            with self.subTest(query=query), self.assertRaises(ValueError):
                validate_catalog_select(query, self.schema)

    def test_missing_owner_is_added_to_avoid_using_another_default_schema(self):
        query = validate_catalog_select("SELECT r.ID FROM RESERVA r", self.schema)
        self.assertIn("QA.RESERVA", query)
