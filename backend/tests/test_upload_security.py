import json
import os
import struct
import subprocess
import sys
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject

from main import app
from profile_fixture import profile_client
from services.document_checks import Rejection
from services.playwright_builder import _ffmpeg_path, _video_frames
from services.qa_audit import AUDIT
from services.upload_security import FORMATS, _inspect
from utils.excel import SOURCE_HEADERS, _write_simple


# Inert signature and metadata fixtures, without runnable code or external targets.
PROGRAM_HEADER = b"\x7fELF" + bytes(60)


def office(parts=None, xml="<document/>"):
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        for name, value in {"[Content_Types].xml": "<Types/>", "word/document.xml": xml, **(parts or {})}.items():
            archive.writestr(name, value)
    return out.getvalue()


def pdf(launch=False):
    out = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=120, height=100)
    writer.add_metadata({"/Title": "/Launch, /JavaScript, eval(responseBody)"})
    if launch:
        writer.root_object[NameObject("/OpenAction")] = DictionaryObject({NameObject("/S"): NameObject("/Launch")})
    writer.write(out)
    return out.getvalue()


class UploadSecurityTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, QA_CLAMD_SOCKET="")
        env.start()
        self.addCleanup(env.stop)

    def test_every_mounted_upload_field_is_checked_before_any_processing(self):
        routes = [(r, f) for r in app.routes
                  for f in getattr(getattr(r, "dependant", None), "body_params", [])
                  if "UploadFile" in str(f.type_)]
        self.assertEqual({r.name for r, f in routes}, set(FORMATS))
        with profile_client(app) as client, patch("main.save_upload") as save, \
                patch("services.ai.client.chat.completions.create") as ai:
            audit = client.profile_db[AUDIT]
            for route, field in routes:
                url = route.path.format(session_id="demo", case_key="demo")
                with self.subTest(endpoint=url, field=field.name):
                    response = client.post(url, files={field.name: ("private-name.docx", PROGRAM_HEADER, "text/plain")})
                    self.assertEqual(response.status_code, 422)
                    self.assertIn("Bloqueo de seguridad", response.json()["detail"])
                    event = audit[-1]
                    self.assertEqual(event["action"], route.name)
                    self.assertEqual(event["status"], "blocked")
                    self.assertEqual(event["total_tokens"], 0)
                    self.assertEqual(event["model_calls"], [])
                    self.assertEqual(event["upload_rejections"][0]["code"], "executable")
                    self.assertNotIn("private-name", str(event))
            save.assert_not_called()
            ai.assert_not_called()

    def test_mixed_batch_reports_each_bad_file_without_saving_inputs(self):
        with profile_client(app) as client:
            response = client.post("/api/postman/analyze", files=[
                ("files", ("api.json", b'{"info":{"name":"secret-value"},"item":[]}')),
                ("files", ("one.docx", b"broken")),
                ("test_cases_file", ("two.xlsx", PROGRAM_HEADER)),
            ])
            self.assertEqual(response.status_code, 422)
            self.assertIn("archivo 3 de 3", response.json()["detail"])
            event = client.profile_db[AUDIT][-1]
            self.assertEqual([(r["position"], r["code"]) for r in event["upload_rejections"]],
                             [(2, "format"), (3, "executable")])
            self.assertNotIn("secret-value", str(event))

    def test_unreadable_and_oversize_are_not_threats(self):
        with profile_client(app) as client:
            for files, expected in [([("file", ("broken.docx", b"broken"))], 400),
                                    ([("file", ("empty.docx", b""))], 400),
                                    ([("file", ("one.docx", b"x"))] * 2, 413)]:
                response = client.post("/api/testcases", files=files)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(client.profile_db[AUDIT][-1]["status"], "rejected")

    def test_normal_office_files_and_technical_examples(self):
        doc = Document()
        doc.add_paragraph("Caso de QA: DDEAUTO, VBA, SQL, =SUM(1,2), JavaScript, eval(responseBody)")
        word = BytesIO()
        doc.save(word)
        _inspect(word, ".docx", "testcases")
        book = Workbook()
        book.active.append(["=SUM(1,2)", "cmd.exe", "DDEAUTO", "xl/vbaProject.bin"])
        excel = BytesIO()
        book.save(excel)
        _inspect(excel, ".xlsx", "create_session")
        _inspect(BytesIO(b"MZ: SELECT * FROM tabla;"), ".md", "generate_karate")
        _inspect(BytesIO(b"id,caso\n1,validar A|B\n2,=SUM(A1:A2)"), ".csv", "generate_project")
        rel = '<Relationship Type="attachedTemplate" TargetMode="External" Target="https://example.org/x.dotx"/>'
        _inspect(BytesIO(office({"word/_rels/settings.xml.rels": rel})), ".docx", "explain")

    def test_office_checks_active_structures_only(self):
        types = ('<Types><Override PartName="/word/vbaProject.bin" '
                 'ContentType="application/vnd.ms-office.vbaProject"/></Types>')
        for payload, code in [
            (office({"[Content_Types].xml": types, "word/vbaProject.bin": b"inert"}), "office_macro"),
            (office({"word/embeddings/object.bin": PROGRAM_HEADER}), "embedded_program"),
            (office({"word/activeX/activeX1.bin": b"inert"}), "active_control"),
            (office({"../entry": b"inert"}), "unsafe_path"),
            (office(xml="<p><instrText>DDE</instrText><instrText>AUTO test</instrText></p>"), "external_command"),
            (office(xml='<!DOCTYPE p [<!ENTITY x "test">]><p>&x;</p>'), "xml_entity"),
        ]:
            with self.subTest(code=code), self.assertRaises(Rejection) as error:
                _inspect(BytesIO(payload), ".docx", "testcases")
            self.assertEqual(error.exception.code, code)
        biff = struct.pack("<HHHH", 0x809, 0, 0x85, 6) + bytes(5) + b"\x01"
        with self.assertRaises(Rejection) as error:
            _inspect(BytesIO(biff), ".xls", "create_session")
        self.assertEqual(error.exception.code, "office_macro")

    def test_pdf_actions_not_documentation(self):
        _inspect(BytesIO(pdf()), ".pdf", "generate_project")
        with self.assertRaises(Rejection) as error:
            _inspect(BytesIO(pdf(launch=True)), ".pdf", "generate_karate")
        self.assertEqual(error.exception.code, "pdf_launch")

    def test_postman_events_not_bodies(self):
        event = {"listen": "test", "script": {"exec": ["pm.test('ok', () => pm.response.to.have.status(200));"]}}
        request = {"request": {"body": {"raw": "eval(responseBody)"}}, "event": [event]}
        data = {"item": [{"item": [request]}]}
        _inspect(BytesIO(json.dumps(data).encode()), ".json", "analyze_postman_sources")
        event["script"]["exec"] = ["eval(responseBody)"]
        with self.assertRaises(Rejection) as error:
            _inspect(BytesIO(json.dumps(data).encode()), ".json", "analyze_postman_sources")
        self.assertEqual(error.exception.code, "remote_code")

    def test_clipboard_image_and_invalid_media(self):
        image = BytesIO()
        Image.new("RGB", (2, 2)).save(image, format="PNG")
        _inspect(image, "", "upload_evidence_image")
        for suffix, route in [(".png", "upload_evidence_image"), (".mp4", "generate_project")]:
            with self.assertRaises(Rejection) as error:
                _inspect(BytesIO(b"not media"), suffix, route)
            self.assertEqual(error.exception.code, "format")

    def test_short_browser_recordings_without_duration(self):
        binary = _ffmpeg_path()
        if not binary:
            self.skipTest("FFmpeg unavailable")
        for ext, options in [("webm", []), ("mp4", ["-movflags", "frag_keyframe+empty_moov"])]:
            with self.subTest(ext=ext):
                video = subprocess.check_output(
                    [binary, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                     "color=s=160x90:d=2:r=4", *options, "-f", ext, "pipe:1"], timeout=20)
                _inspect(BytesIO(video), "." + ext, "generate_project")
                frames = _video_frames(video, "demo." + ext)
                self.assertTrue(frames and all(f.startswith(b"\xff\xd8") for f in frames))

    def test_exported_case_stays_literal(self):
        content = _write_simple([{SOURCE_HEADERS[0]: "=1+2"}])
        cell = load_workbook(BytesIO(content)).active["A2"]
        self.assertEqual((cell.value, cell.data_type), ("=1+2", "s"))

    def test_configured_local_scanner_failure_is_not_a_positive(self):
        with patch.dict(os.environ, QA_CLAMD_SOCKET="/test"), \
                patch("services.upload_security.socket.AF_UNIX", 1, create=True), \
                patch("services.upload_security.socket.socket") as sock:
            recv = sock.return_value.__enter__.return_value.recv
            recv.return_value = b"stream: OK\0"
            _inspect(BytesIO(b"test"), ".txt", "generate_karate")
            for reply, code, status in [(b"stream: fixture FOUND\0", "antivirus", 422),
                                        (b"stream: incomplete ERROR\0", "scanner_unavailable", 503)]:
                recv.return_value = reply
                with self.assertRaises(Rejection) as error:
                    _inspect(BytesIO(b"test"), ".txt", "generate_karate")
                self.assertEqual((error.exception.code, error.exception.status), (code, status))
