"""Static file inspection. Do not execute scripts, resolve external links or extract files to disk."""
import csv
import io
import re
import struct
import zipfile
from pathlib import PurePosixPath

import olefile
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader


MB = 1024 * 1024
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class Rejection(Exception):
    def __init__(self, code, reason, status=422):
        super().__init__(reason)
        self.code, self.reason, self.status = code, reason, status


def invalid(reason):
    raise Rejection("format", reason, 400)


def too_large(reason):
    raise Rejection("size", reason, 413)


def executable(head):
    if head[:2] == b"MZ" and len(head) >= 64:
        offset = int.from_bytes(head[60:64], "little")
        return offset >= 64 and head[offset:offset + 4] == b"PE\0\0"
    return head.startswith((b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe"))


def _macro():
    raise Rejection("office_macro", "El archivo contiene macros de Office. Exportá una copia sin macros.")


def _ole(data, workbook=False):
    with olefile.OleFileIO(io.BytesIO(data)) as archive:
        entries = archive.listdir()
        for path in entries:
            lower = [part.lower() for part in path]
            if lower[-2:] == ["vba", "dir"] or lower[-1] == "_vba_project":
                _macro()
            if lower[-1] == "\x01ole10native":
                embedded = archive.openstream(path).read(128 * 1024)
                # An OLE package has a small metadata prefix before its payload.
                if any(executable(embedded[match.start():]) for match in re.finditer(b"MZ", embedded[:4096])):
                    raise Rejection("embedded_program", "Se encontró un programa ejecutable incrustado.")
        if not workbook:
            return
        stream = next((p for p in entries if len(p) == 1 and p[0].lower() in ("workbook", "book")), None)
        if not stream:
            invalid("El archivo no es una planilla XLS legible.")
        _biff(archive.openstream(stream).read())


def _biff(raw):
    # BOUNDSHEET8: byte 5 identifies Excel 4 macro sheets (1) and VBA modules (6).
    pos = 0
    while pos + 4 <= len(raw):
        record, size = struct.unpack_from("<HH", raw, pos)
        pos += 4
        if pos + size > len(raw):
            invalid("La planilla XLS está incompleta.")
        if record == 0x85 and size >= 6 and raw[pos + 5] in (1, 6):
            _macro()
        if record == 0x2F:
            invalid("La planilla está cifrada. Subí una copia sin contraseña.")
        if record == 0x0A:
            return
        pos += size
    invalid("La planilla XLS está incompleta.")


_DDE = re.compile(r"""(?ix)^\s*[=+@-]?\s*['"]?(?:cmd|powershell|pwsh|mshta|wscript|cscript)(?:\.exe)?['"]?\s*\|[^!]*!""")


def _formula(value):
    if _DDE.search(value):
        raise Rejection("external_command", "Una celda intenta iniciar un comando externo mediante DDE.")


def inspect_csv(data):
    text = data.decode("utf-8-sig", errors="replace")
    if "|" not in text:
        return
    try:
        delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = max(",;\t", key=text.partition("\n")[0].count)
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        for value in row:
            if value.lstrip().startswith(("=", "+", "-", "@")):
                _formula(value)


def _office_xml(part, name, names):
    fields = []
    for _, element in ElementTree.iterparse(part, events=("end",)):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "Override" and name == "[content_types].xml":
            if (element.get("ContentType", "").lower() == "application/vnd.ms-office.vbaproject"
                    and element.get("PartName", "").lower().lstrip("/") in names):
                _macro()
        elif tag == "Relationship" and name.endswith(".rels"):
            kind = element.get("Type", "").rsplit("/", 1)[-1].lower()
            target = element.get("Target", "")
            if (kind == "attachedtemplate" and element.get("TargetMode", "").lower() == "external"
                    and re.match(r"(?i)^(?:https?://|\\\\|//)", target)
                    and re.search(r"(?i)\.dotm(?:[?#]|$)", target)):
                raise Rejection("remote_template", "Word intenta cargar una plantilla remota habilitada para macros.")
        elif tag == "f" and name.startswith("xl/"):
            _formula(element.text or "")
        elif tag == "ddeLink" and name.startswith("xl/"):
            _formula(element.get("ddeService", "") + "|x!")
        elif tag in ("instrText", "fldSimple") and name.startswith("word/"):
            command = element.text if tag == "instrText" else next(
                (v for k, v in element.attrib.items() if k.endswith("}instr")), "")
            fields.append(command or "")
        elif tag == "fldChar" and any(v in ("begin", "end", "separate") for v in element.attrib.values()):
            _word_field(fields)
            fields.clear()
        element.clear()
    _word_field(fields)


def _word_field(fields):
    if fields and re.match(r"(?i)^\s*DDEAUTO\s+\S", "".join(fields)):
        raise Rejection("external_command", "Un campo de Word solicita ejecutar DDE automáticamente.")


def _office_zip(data, suffix):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 12000 or sum(e.file_size for e in entries) > 256 * MB:
            too_large("El documento supera el límite de procesamiento al descomprimirse.")
        names = {e.filename.replace("\\", "/").lower() for e in entries if e.file_size}
        for entry in entries:
            name = entry.filename.replace("\\", "/").lower()
            if ".." in PurePosixPath(name).parts or name.startswith("/") or re.match("^[a-z]:/", name):
                raise Rejection("unsafe_path", "El documento contiene una ruta que sale de su contenedor.")
            if entry.flag_bits & 1:
                invalid("No se puede revisar el documento cifrado. Subí una copia sin contraseña.")
            if entry.file_size > 96 * MB:
                too_large("Una parte del documento descomprimido supera los 96 MB.")
            if not entry.file_size:
                continue
            if name.startswith("xl/macrosheets/") and name.endswith(".xml"):
                _macro()
            if name.startswith(("xl/activex/", "word/activex/")) and name.endswith(".bin"):
                raise Rejection("active_control", "El documento contiene un control binario ActiveX.")
            with archive.open(entry) as part:
                if name.endswith((".xml", ".rels")):
                    if name.startswith(("word/", "xl/")) or name.endswith(".rels") or name == "[content_types].xml":
                        _office_xml(part, name, names)
                    continue
                head = part.read(128 * 1024)
                if executable(head):
                    raise Rejection("embedded_program", "El documento contiene un programa ejecutable.")
                if head.startswith(OLE):
                    if name.endswith("/vbaproject.bin"):
                        _macro()
                    _ole(head + part.read())
        required = "xl/workbook.xml" if suffix == ".xlsx" else "word/document.xml"
        if required not in names or "[content_types].xml" not in names:
            invalid("El contenido no corresponde al formato de Office indicado.")


def inspect_office(data, suffix):
    try:
        if data.startswith(OLE):
            _ole(data, workbook=suffix == ".xls")
            if suffix != ".xls":
                invalid("El documento está protegido o no corresponde al formato indicado.")
        elif suffix == ".xls":
            # xlrd also supports legacy BIFF streams without an OLE container.
            if data[:2] not in (b"\x09\x00", b"\x09\x02", b"\x09\x04", b"\x09\x08"):
                invalid("El archivo no corresponde al formato XLS.")
            _biff(data)
        else:
            _office_zip(data, suffix)
    except DefusedXmlException as exc:
        raise Rejection("xml_entity", "El documento define entidades XML no seguras.") from exc
    except Rejection:
        raise
    except Exception as exc:
        raise Rejection("format", "No se pudo leer el documento de Office. Revisá el formato o la contraseña.", 400) from exc


def inspect_pdf(data):
    if b"%PDF-" not in data[:1024]:
        invalid("El contenido no corresponde a un PDF.")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            invalid("El PDF requiere contraseña. Subí una copia sin protección.")
        # Follow action-bearing objects only, never search the visible page text.
        queue = [reader.trailer["/Root"]]
        seen = set()
        while queue:
            ref = queue.pop()
            obj = ref.get_object() if hasattr(ref, "get_object") else ref
            if not isinstance(obj, (dict, list)) or id(obj) in seen:
                continue
            seen.add(id(obj))
            if len(seen) > 100000:
                too_large("El PDF supera el límite de objetos que se pueden revisar.")
            if isinstance(obj, list):
                queue.extend(obj)
                continue
            action = obj.get("/S")
            if action == "/Launch":
                raise Rejection("pdf_launch", "El PDF incluye una acción para iniciar un programa o abrir un archivo externo.")
            if action == "/JavaScript" and "/JS" in obj:
                js = obj["/JS"]
                script = js.get_data().decode("latin1") if hasattr(js, "get_data") else str(js)
                if re.search(r"(?i)\b(?:launchURL|submitForm|exportDataObject|importDataObject|openDoc|eval)\s*\(", script):
                    raise Rejection("pdf_script", "El PDF contiene una acción JavaScript de ejecución o transferencia externa.")
            for key, child in obj.items():
                if key not in ("/Parent", "/Resources", "/Contents", "/Metadata", "/AP", "/Font"):
                    queue.append(child)
    except Rejection:
        raise
    except Exception as exc:
        raise Rejection("format", "No se pudo revisar el PDF. Verificá el formato y la contraseña.", 400) from exc
