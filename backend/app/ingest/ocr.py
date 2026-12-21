"""OCR сканов через Tesseract (Apache-2.0), языки rus+eng.

Tesseract — отдельная программа, установленная в образ backend (см. Dockerfile).
Запускаем её на изображение страницы и просим вывод в TSV: в нём каждое слово со
своей уверенностью (0–100). По средней уверенности предупреждаем о плохом скане.
"""

import io
import math
import re
import shutil
import subprocess  # noqa: S404 — запускаем только tesseract с фиксированными аргументами
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from statistics import median

from PIL import Image, ImageChops, ImageFilter, ImageOps

from app.ingest.errors import ParseError
from app.ingest.text_blocks import point_of

# Ниже этого — «скан низкого качества» в предупреждениях документа.
LOW_CONFIDENCE = 60.0


@dataclass
class OcrResult:
    paragraphs: list[str]
    confidence: float  # средняя уверенность по словам, 0–100

    @property
    def text(self) -> str:
        return "\n\n".join(self.paragraphs)


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _prefer_retry(baseline: OcrResult, sample: OcrResult) -> bool:
    # Средняя уверенность растёт и при потере целых строк таблицы.
    if sample.confidence <= baseline.confidence or len(sample.text) < max(5, len(baseline.text)):
        return False

    def numbers(text):
        return Counter(re.findall(r"\d+(?:[.,]\d+)*", text.replace(",", ".")))

    return numbers(baseline.text) <= numbers(sample.text)


def ocr_image(
    image: Image.Image, languages: str, dpi: int, timeout: int, *, retry_invoice_row: bool = False
) -> OcrResult:
    exe = shutil.which("tesseract")
    if exe is None:
        raise ParseError("OCR недоступен: в образе не установлен tesseract", stage="ocr")
    deadline = time.monotonic() + timeout
    original = _recognize(exe, image, languages, dpi, timeout)
    baseline = parse_tsv(original)
    if baseline.confidence < LOW_CONFIDENCE or len(baseline.text) < 20:
        try:
            candidate = _enhance(image, original, exe, dpi, deadline)
            remaining = deadline - time.monotonic()
            if remaining > 1:
                retry = _recognize(exe, candidate, languages, dpi, remaining)
                sample = parse_tsv(retry)
                if _prefer_retry(baseline, sample):
                    original, image = retry, candidate
        except (ParseError, ValueError, OSError, subprocess.TimeoutExpired):
            pass
    if retry_invoice_row:
        try:
            return _retry_invoice_row(exe, image, languages, dpi, deadline, original)
        except (ParseError, ValueError, OSError):
            # Повторный проход — дополнение к уже распознанной странице.
            pass
    return parse_tsv(original)


def _recognize(
    exe: str,
    image: Image.Image,
    languages: str,
    dpi: int,
    timeout: float,
    *,
    psm: str = "3",
    digits_only: bool = False,
) -> str:
    buf = io.BytesIO()
    image.convert("L").save(buf, format="PNG")
    args = [exe, "stdin", "stdout", "-l", languages, "--dpi", str(dpi), "--psm", psm]
    if digits_only:
        args += ["-c", "tessedit_char_whitelist=0123456789,. "]
    try:
        proc = subprocess.run(  # noqa: S603 — аргументы фиксированы, без shell
            [*args, "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ParseError(f"OCR не уложился в {timeout} с на страницу", stage="ocr") from None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ParseError(f"OCR завершился с ошибкой: {err[-1] if err else proc.returncode}", "ocr")
    return proc.stdout.decode("utf-8", "replace")


def parse_tsv(tsv: str) -> OcrResult:
    """TSV Tesseract → абзацы. Строки абзаца склеиваем, перенос слова со «-» убираем."""
    paragraphs: dict[tuple[int, int], list[list[str]]] = {}
    confs: list[float] = []
    lines = tsv.splitlines()
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        word = cols[11].strip()
        if not word:
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            conf = -1
        if conf >= 0:
            confs.append(conf)
        block, par, line_no = int(cols[2]), int(cols[3]), int(cols[4])
        rows = paragraphs.setdefault((block, par), [])
        while len(rows) <= line_no:
            rows.append([])
        rows[line_no].append(word)

    out: list[str] = []
    for key in sorted(paragraphs):
        text = ""
        for words in paragraphs[key]:
            if not words:
                continue
            chunk = " ".join(words)
            if text and point_of(chunk) is not None:
                # Tesseract часто склеивает пункты «1. … 2. …» в один абзац — разделяем.
                out.append(text)
                text = ""
            if text.endswith("-") and len(text) > 1 and text[-2].isalpha():
                text = text[:-1] + chunk
            else:
                text = f"{text} {chunk}" if text else chunk
        if text:
            out.append(text)
    confidence = sum(confs) / len(confs) if confs else 0.0
    return OcrResult(paragraphs=out, confidence=confidence)


_INVOICE = re.compile(r"\bсч[её]т\s+(?:на\s+оплату\s+)?№", re.I)
_INVOICE_TABLE = re.compile(r"\bтовары\b.*\bкол(?:ичество|-?во)\b.*\bцен[аы]\b.*\bсумма\b", re.I)
_ARTICLE = re.compile(r"(?<!\d)\d{4}\s*[-–—]\s*\d{4}(?!\d)")
_MONEY = r"\d[\d ]*[,.]\d{2}"
_INVOICE_COLUMNS = re.compile(
    rf"\s+(\d+)[\] |]*\s*([a-zа-яё]{{1,4}})\s+(\d+[,.]\d{{2}})\s+({_MONEY})$",
    re.I,
)
_RETRY_AMOUNTS = re.compile(rf"(\d+)\s+(\d+(?:[,.]\d{{2}})?)\s+({_MONEY})")


@dataclass(frozen=True)
class _Word:
    text: str
    left: int
    top: int
    width: int
    height: int


def _ocr_lines(tsv: str) -> list[list[_Word]]:
    lines: dict[tuple[int, int, int], list[_Word]] = defaultdict(list)
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5" or not cols[11].strip():
            continue
        key = tuple(map(int, cols[2:5]))
        lines[key].append(_Word(cols[11].strip(), *map(int, cols[6:10])))
    return list(lines.values())


def _money(text: str) -> Decimal:
    return Decimal(text.replace(" ", "").replace(",", "."))


def _retry_invoice_row(
    exe: str, image: Image.Image, languages: str, dpi: int, deadline: float, tsv: str
) -> OcrResult:
    result = parse_tsv(tsv)
    if not _INVOICE.search(result.text):
        return result

    lines = _ocr_lines(tsv)
    line_texts = [" ".join(word.text for word in line) for line in lines]
    for index, header in enumerate(line_texts[:-1]):
        if not _INVOICE_TABLE.search(header):
            continue
        line, row = lines[index + 1], line_texts[index + 1]
        article = _ARTICLE.search(row)
        values = _INVOICE_COLUMNS.search(row)
        if not article or not values:
            continue
        qty, unit, price, total = values.groups()
        product = row[: values.start()].strip()
        if _money(qty) * _money(price) == _money(total):
            return result

        # Скос оцениваем по шапке; повторно читаем только строку счета, а не страницу.
        words = lines[index]
        first = next(
            (word for word in words if word.text.casefold().strip(":.(),") == "товары"), None
        )
        if first is None:
            continue
        last = words[-1]
        run = last.left - first.left
        slope = (last.top - first.top) / run if run else 0.0
        if not 0 <= abs(slope) <= 0.08:
            return result

        fragments = []
        offset = 0
        for word in line:
            fragments.append((offset, word))
            offset += len(word.text) + 1

        cells = [_span_words(fragments, values.span(i)) for i in (1, 3, 4)]
        if not all(cells) or index + 2 >= len(lines):
            return result
        subtotal = re.match(rf"итого\s*:\s*({_MONEY})", line_texts[index + 2], re.I)
        if not subtotal:
            return result
        numbers = _ocr_cells(image.convert("L"), cells, slope)
        refined = _RETRY_AMOUNTS.fullmatch(
            _read_crop(exe, numbers, languages, dpi, deadline, digits_only=True)
        )
        if not refined:
            return result
        qty, price, total = refined.groups()
        if price.isdigit() and len(price) >= 3:
            price = f"{price[:-2]}.{price[-2:]}"
        if _money(qty) * _money(price) != _money(total) or _money(subtotal[1]) != _money(total):
            return result

        updated = f"{product} {qty} {unit} {price} {total}"
        # TSV склеивает строки того же абзаца. Подменяем только однозначную строку товара.
        for i, paragraph in enumerate(result.paragraphs):
            if paragraph.count(row) == 1:
                result.paragraphs[i] = paragraph.replace(row, updated, 1)
                break
        return result

    return result


def _span_words(fragments: list[tuple[int, _Word]], span: tuple[int, int]) -> list[_Word]:
    lo, hi = span
    return [word for offset, word in fragments if lo < offset + len(word.text) and offset < hi]


def _ocr_cells(image: Image.Image, cells: list[list[_Word]], slope: float) -> Image.Image:
    height = round(median(max(word.height for word in cell) for cell in cells) * 0.86)
    strips: list[Image.Image] = []
    for cell in cells:
        left = cell[0].left
        width = cell[-1].left + cell[-1].width - left
        top = median(word.top + word.height / 2 for word in cell) - (height + width * slope) / 2
        if not 8 <= height <= 140 or not 8 <= width <= 2400:
            raise ValueError("Размер ячейки выходит за границы повторного OCR")
        strips.append(
            image.transform(
                (width, height),
                Image.Transform.AFFINE,
                (1, 0, left, slope, 1, top),
                resample=Image.Resampling.BICUBIC,
                fillcolor=255,
            )
        )
    joined = Image.new(
        "L", (sum(strip.width for strip in strips) + 40 * (len(strips) - 1), height), 255
    )
    offset = 0
    for strip in strips:
        joined.paste(strip, (offset, 0))
        offset += strip.width + 40
    padded = ImageOps.expand(joined, border=10, fill=255)
    return padded.resize((padded.width * 3, padded.height * 3), Image.Resampling.BICUBIC)


def _read_crop(
    exe: str,
    image: Image.Image,
    languages: str,
    dpi: int,
    deadline: float,
    *,
    digits_only: bool = False,
) -> str:
    remaining = min(3.0, deadline - time.monotonic())
    if remaining <= 0:
        return ""
    tsv = _recognize(exe, image, languages, dpi, remaining, psm="7", digits_only=digits_only)
    return " ".join(parse_tsv(tsv).paragraphs)


def _enhance(image, tsv, exe, dpi, deadline):
    """Повтор только на слабых страницах. Поворот OSD и медиана наклона строк."""
    gray = ImageOps.autocontrast(image.convert("L"))
    thumb = gray.copy()
    thumb.thumbnail((1500, 1500))
    buffer = io.BytesIO()
    thumb.save(buffer, format="PNG")
    remaining = deadline - time.monotonic()
    if remaining < 1:
        return gray
    proc = subprocess.run(  # noqa: S603
        [exe, "stdin", "stdout", "--psm", "0", "-l", "osd", "--dpi", str(dpi)],
        input=buffer.getvalue(),
        capture_output=True,
        timeout=min(5, remaining),
    )
    output = proc.stdout.decode("utf8", "replace")
    rotation = re.search(r"Rotate: (90|180|270)", output)
    confidence = re.search(r"Orientation confidence: ([0-9.]+)", output)
    if rotation and confidence and float(confidence[1]) >= 3:
        gray = gray.rotate(-int(rotation[1]), expand=True, fillcolor=255)
    else:
        slopes = []
        for line in _ocr_lines(tsv):
            a, b = line[0], line[-1]
            if len(line) >= 4 and b.left - a.left > gray.width / 4:
                slopes.append((b.top + b.height - a.top - a.height) / (b.left - a.left))
        if len(slopes) >= 3:
            angle = math.degrees(math.atan(median(slopes)))
            if 0.3 < abs(angle) < 7:
                gray = gray.rotate(angle, Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    gray = gray.filter(ImageFilter.MedianFilter(3))
    mean = gray.filter(ImageFilter.BoxBlur(max(8, dpi // 14)))
    return ImageChops.subtract(gray, mean, offset=128).point(
        lambda value: 255 if value >= 116 else 0
    )
