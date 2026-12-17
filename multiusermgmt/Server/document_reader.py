"""Bounded document preview worker. Input and output are pipes, never terminal text."""
import io
import json
import re
import sys
import zipfile

from defusedxml.ElementTree import fromstring
from PIL import Image
from pypdf import PdfReader


def office(data, ext):
    patterns = {"docx": r"word/document.xml", "pptx": r"ppt/slides/slide\d+\.xml",
                "xlsx": r"xl/worksheets/sheet\d+\.xml"}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) > 3000 or sum(f.file_size for f in files) > 80 * 1024**2:
            raise ValueError("oversize archive")
        if any(f.flag_bits & 1 or f.filename.lower().endswith(".bin") for f in files):
            raise ValueError("encrypted or embedded binary")
        if b"macroenabled" in archive.read("[Content_Types].xml").lower():
            raise ValueError("macros")
        names = [f.filename for f in files if re.fullmatch(patterns[ext], f.filename)]
        if not names:
            raise ValueError("invalid Office format")
        strings = []
        if ext == "xlsx" and "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(si.itertext()) for si in fromstring(archive.read("xl/sharedStrings.xml"))]
        for name in sorted(names, key=lambda n: int(re.search(r"\d+", n)[0]) if ext != "docx" else 0):
            root = fromstring(archive.read(name))
            if ext == "xlsx":
                for row in root.iterfind(".//{*}row"):
                    cells = []
                    for cell in row.findall("{*}c"):
                        value = cell.findtext("{*}v", "")
                        if cell.get("t") == "s":
                            value = strings[int(value)]
                        elif cell.get("t") == "inlineStr":
                            value = "".join(cell.itertext())
                        cells.append(value)
                    yield "\t".join(cells)
            else:
                for paragraph in root.iterfind(".//{*}p"):
                    yield "".join(t.text or "" for t in paragraph.iterfind(".//{*}t"))


def preview(data, ext):
    formats = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
    if ext in formats:
        with Image.open(io.BytesIO(data), formats=[formats[ext]]) as image:
            if image.width * image.height > 20_000_000 or getattr(image, "is_animated", False):
                raise ValueError("oversize or animated image")
            image.load()
        return ""
    if ext == "pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("invalid PDF")
        pdf = PdfReader(io.BytesIO(data))
        if pdf.is_encrypted:
            raise ValueError("encrypted PDF")
        lines = (page.extract_text() for page in pdf.pages)
    elif ext in ("docx", "pptx", "xlsx"):
        lines = office(data, ext)
    else:
        text = data.decode("utf-8-sig")
        if re.search(r"[\x00-\x08\x0b\x0e-\x1f]", text):
            raise ValueError("binary data")
        if ext == "json":
            json.loads(text)
        lines = [text]
    result = ""
    for line in lines:
        result += line + "\n"
        if len(result) > 12000:
            return result[:12000] + "\n[预览已截断，请按需读取原文件]"
    if not result.strip():
        raise ValueError("no readable text")
    return result


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    sys.stdout.buffer.write(preview(sys.stdin.buffer.read(), sys.argv[1]).encode("utf-8"))
