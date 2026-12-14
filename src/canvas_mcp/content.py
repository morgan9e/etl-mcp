import asyncio
import base64
import html
import io
import ipaddress
import re
import socket
import zipfile
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify

from .canvas import ORIGIN, CanvasError, http, origin_of

MAX_BYTES = 50 * 1024 * 1024
MAX_IMAGE = 4 * 1024 * 1024
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
TEXT_EXT = re.compile(r"\.(txt|md|markdown|csv|tsv|json|xml|ya?ml|tex|py|js|ts|java|c|cc|cpp|h|hpp|cs|go|rs|rb|php|sql|sh|r|m|ipynb|srt|vtt|log|ini|toml)$", re.I)

Image = tuple[str, str, str]
Extracted = tuple[str, list[Image]]


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def html_to_markdown(source: str) -> str:
    soup = BeautifulSoup(source, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "svg", "form", "nav", "footer"]):
        tag.decompose()
    return re.sub(r"\n{3,}", "\n\n", markdownify(str(soup), heading_style="ATX", bullets="*")).strip()


async def check_public(url: str) -> None:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(urlsplit(url).hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        raise CanvasError("Host not found")
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise CanvasError("Host not allowed")


@asynccontextmanager
async def open_url(url: str, auth: dict[str, str] | None = None, accept: str = "*/*") -> AsyncIterator[tuple[httpx.Response, str]]:
    for _ in range(7):
        if urlsplit(url).scheme not in ("http", "https"):
            raise CanvasError("URL not allowed")
        trusted = auth is not None and origin_of(url) == ORIGIN
        if not trusted:
            await check_public(url)
        try:
            res = await http.send(http.build_request("GET", url, headers={"Accept": accept, **(auth if trusted else {})}, timeout=60), stream=True)
        except httpx.HTTPError:
            raise CanvasError("Connection error")
        if res.is_redirect and "location" in res.headers:
            await res.aclose()
            url = urljoin(url, res.headers["location"])
            continue
        try:
            yield res, url
        finally:
            await res.aclose()
        return
    raise CanvasError("Too many redirects")


async def read_all(res: httpx.Response, limit: int = MAX_BYTES) -> bytes:
    buf = bytearray()
    async for chunk in res.aiter_bytes():
        buf += chunk
        if len(buf) > limit:
            raise CanvasError("File too large")
    return bytes(buf)


def filename(res: httpx.Response, url: str) -> str:
    m = re.search(r'filename\*?\s*=\s*(?:UTF-8\'\')?"?([^";]+)', res.headers.get("content-disposition", ""), re.I)
    return unquote(m[1] if m else urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])


def page_range(spec: str | None, total: int) -> tuple[int, int]:
    if not spec:
        return 1, total
    m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)?)?\s*", spec)
    if not m:
        raise CanvasError("Invalid page range")
    a = max(1, int(m[1]))
    b = int(m[2]) if m[2] else (total if "-" in spec else a)
    return min(a, total), min(max(a, b), total)


def xml_text(xml: str, para: str, run: str) -> str:
    pattern = re.compile(rf"<{run}(?:\s[^>]*)?>([\s\S]*?)</{run}>|<(?:\w+:)?tab/>|<(?:\w+:)?br/>")
    out = []
    for p in xml.split(f"</{para}>"):
        t = "".join(html.unescape(m[1]) if m[1] is not None else ("\t" if "tab" in m[0] else "\n") for m in pattern.finditer(p))
        if t.strip():
            out.append(t)
    return "\n".join(out)


def numbered(names: list[str], pattern: str) -> list[str]:
    return sorted((n for n in names if re.fullmatch(pattern, n)), key=lambda n: int(re.search(r"(\d+)\.xml$", n)[1]))


_pdf_lock = asyncio.Lock()


def _pdf(buf: bytes, pages: str | None, as_images: bool) -> Extracted:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(buf)
    try:
        total = len(pdf)
        if not total:
            return "Empty PDF", []
        a, b = page_range(pages, total)
        texts = [pdf[i].get_textpage().get_text_range().replace("\r\n", "\n") for i in range(a - 1, b)]
        scanned = len(re.sub(r"\s", "", "".join(texts))) < 5 * len(texts)
        if not (as_images or scanned):
            return f"Pages {a}-{b} of {total}\n\n" + "\n\n".join(f"--- Page {a + i} ---\n{t.strip()}" for i, t in enumerate(texts)), []

        images: list[Image] = []
        used = 0
        for n in range(a, min(b, a + (10 if pages else 5) - 1) + 1):
            page = pdf[n - 1]
            out = io.BytesIO()
            page.render(scale=1568 / max(page.get_size())).to_pil().convert("RGB").save(out, "JPEG", quality=80)
            if images and used + len(out.getvalue()) > MAX_IMAGE:
                break
            used += len(out.getvalue())
            images.append((f"Page {n}", "image/jpeg", b64(out.getvalue())))
        last = a + len(images) - 1
        note = f"Pages {a}-{last} of {total}."
        if scanned:
            note += " This PDF is scanned (no text layer), so pages are shown as images."
        if last < total:
            note += f' Call again with pages: "{last + 1}-{min(total, last + 5)}" for the next pages (up to 10 per call).'
        return note, images
    finally:
        pdf.close()


def _zip(buf: bytes, ext: str, pages: str | None) -> str:
    with zipfile.ZipFile(io.BytesIO(buf)) as z:
        names = z.namelist()
        read = lambda n: z.read(n).decode("utf-8", "replace")  # noqa: E731
        if ext == "pptx":
            slides = numbered(names, r"ppt/slides/\w+\d+\.xml")
            a, b = page_range(pages, len(slides))
            out = [f"Slides {a}-{b} of {len(slides)}"]
            for i, name in enumerate(slides[a - 1 : b]):
                out.append(f"--- Slide {a + i} ---\n{xml_text(read(name), 'a:p', 'a:t')}")
                notes = "ppt/notesSlides/notesSlide" + re.search(r"(\d+)\.xml$", name)[1] + ".xml"
                if notes in names and (text := re.sub(r"^\d+$", "", xml_text(read(notes), "a:p", "a:t"), flags=re.M).strip()):
                    out[-1] += f"\n[Speaker notes]\n{text}"
            return "\n\n".join(out)
        if ext == "docx":
            return xml_text(read("word/document.xml"), "w:p", "w:t")
        if ext == "hwpx":
            return "\n\n".join(xml_text(read(s), "hp:p", "hp:t") for s in numbered(names, r"Contents/section\d+\.xml"))
        shared = []
        if "xl/sharedStrings.xml" in names:
            shared = ["".join(map(html.unescape, re.findall(r"<t[^>]*>([\s\S]*?)</t>", si))) for si in re.findall(r"<si>([\s\S]*?)</si>", read("xl/sharedStrings.xml"))]
        sheet_names = re.findall(r'<sheet [^>]*name="([^"]+)"', read("xl/workbook.xml")) if "xl/workbook.xml" in names else []
        out = []
        for i, name in enumerate(numbered(names, r"xl/worksheets/sheet\d+\.xml")):
            rows = []
            for row in re.findall(r"<row[^>]*>([\s\S]*?)</row>", read(name)):
                cells = []
                for attrs, inner in re.findall(r"<c ([^>]*?)(?:/>|>([\s\S]*?)</c>)", row):
                    v = re.search(r"<v>([\s\S]*?)</v>|<t[^>]*>([\s\S]*?)</t>", inner or "")
                    value = (v[1] or v[2] or "") if v else ""
                    cells.append(shared[int(value)] if 't="s"' in attrs and value.isdigit() and int(value) < len(shared) else html.unescape(value))
                if any(c.strip() for c in cells):
                    rows.append("\t".join(cells))
            label = html.unescape(sheet_names[i]) if i < len(sheet_names) else str(i + 1)
            out.append(f"--- Sheet: {label} ---\n" + "\n".join(rows))
        return "\n\n".join(out)


def decode(buf: bytes, charset: str | None) -> str:
    for enc in filter(None, (charset, "utf-8")):
        try:
            return buf.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    return buf.decode("cp949", "replace")


async def extract(buf: bytes, content_type: str, name: str, pages: str | None = None, as_images: bool = False) -> Extracted:
    ctype = content_type.split(";")[0].strip().lower()
    charset = m[1].strip() if (m := re.search(r"charset=([^;]+)", content_type, re.I)) else None
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""

    if ctype == "application/pdf" or ext == "pdf" or buf[:5] == b"%PDF-":
        async with _pdf_lock:
            try:
                return await asyncio.to_thread(_pdf, buf, pages, as_images)
            except CanvasError:
                raise
            except Exception:
                return "Invalid PDF", []
    kinds = {"pptx": "presentationml", "docx": "wordprocessingml", "xlsx": "spreadsheetml", "hwpx": "hwpx"}
    for kind, mime in kinds.items():
        if buf[:2] == b"PK" and (ext == kind or mime in ctype):
            try:
                return _zip(buf, kind, pages), []
            except (zipfile.BadZipFile, KeyError):
                return f"Invalid .{kind} file", []
    if ctype in IMAGE_TYPES:
        return ("Image too large", []) if len(buf) > MAX_IMAGE else ("", [("", ctype, b64(buf))])
    if ctype in ("text/html", "application/xhtml+xml") or ext in ("html", "htm"):
        soup = BeautifulSoup(decode(buf, charset), "html.parser")
        title = f"# {soup.title.get_text(strip=True)}\n\n" if soup.title else ""
        return title + html_to_markdown(str(soup.find("main") or soup.find("body") or soup)), []
    if ctype.startswith("text/") or re.search(r"json|xml|javascript|csv|x-sh|x-python|x-tex", ctype) or TEXT_EXT.search(name):
        return decode(buf, charset), []
    return "Unsupported file type", []
