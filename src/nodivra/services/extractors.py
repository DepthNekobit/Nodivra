"""ファイル内容のテキスト抽出。

標準ライブラリだけで txt系 / docx / xlsx / pptx に対応する。
pdf は任意依存 pypdf があれば対応（pip install nodivra[pdf]）。

このモジュールは ProcessPoolExecutor の子プロセスからも呼ばれるため、
Qt など重い依存を import しないこと（extract_batch が子プロセスの入口）。
"""

from __future__ import annotations

import codecs
import io
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass

from nodivra.core.models import PLAIN_TEXT_CONTENT_EXTENSIONS

try:
    from pypdf import PdfReader

    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

STATUS_OK = "OK"
STATUS_TRUNCATED = "TRUNCATED"
STATUS_SKIPPED = "SKIPPED"
STATUS_FAILED = "FAILED"

# Prevent a small compressed office document or a log file from expanding into
# an unbounded SQLite/FTS payload.  The prefix is sufficient for search while
# keeping index growth predictable (roughly 256 Ki characters per file max).
MAX_INDEXED_TEXT_CHARS = 262_144

# Office 文書は ZIP なので、圧縮後のファイルサイズだけでは必要資源を見積もれない。
# 通常の文書を許容しつつ、極端な ZIP bomb を抽出前に拒否する。
MAX_ARCHIVE_MEMBER_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = 1_000
MAX_SHARED_STRING_CHARS = MAX_INDEXED_TEXT_CHARS * 4
MAX_SHARED_STRING_COUNT = 50_000
MAX_PDF_PAGES = 10_000

TEXT_EXTENSIONS = frozenset(PLAIN_TEXT_CONTENT_EXTENSIONS)

# utf-8-sig を utf-8 より先に試す。BOM 付きファイルを utf-8 で読むと
# 先頭に U+FEFF が残ってしまう（BOM なしの utf-8 は utf-8-sig でも同一に読める）
_MAX_BYTES_PER_TEXT_CHAR = 4
_ENCODING_DECLARATION_RE = re.compile(
    rb"""(?ix)
    (?:coding|charset)\s*[:=]\s*["']?\s*
    (?P<encoding>
      utf-?8
      | cp932
      | windows-?31j
      | shift[_-]?jis
      | sjis
    )
    """
)


@dataclass(slots=True)
class ExtractResult:
    text: str | None
    status: str
    error: str | None = None


class ExtractionLimitError(ValueError):
    """抽出時の資源上限を超えた。"""


class _ExtractionCompleteError(Exception):
    """必要な文字数を収集したため、現在の抽出処理を正常終了する。"""


class _TextCollector:
    """上限を超えて文字列を保持しない逐次テキスト収集器。"""

    def __init__(self, limit: int) -> None:
        self._remaining = limit
        self._out = io.StringIO()
        self._has_text = False
        self.truncated = False

    @property
    def full(self) -> bool:
        return self._remaining <= 0

    def add(self, text: str, *, separate: bool = True) -> bool:
        """テキストを追加し、まだ予算が残る場合に True を返す。"""
        if not text:
            return True
        if self.full:
            self.truncated = True
            return False
        separator = " " if self._has_text and separate else ""
        piece = separator + text
        accepted = piece[: self._remaining]
        self._out.write(accepted)
        self._has_text = True
        self._remaining -= len(accepted)
        if len(accepted) < len(piece):
            self.truncated = True
            return False
        # ちょうど上限に達しただけでは、未収集本文があるとは限らない。
        # 次の非空断片を一つ確認して初めて truncated とする。
        return True

    def value(self) -> str:
        return self._out.getvalue()


def extract(path: str, ext: str, max_bytes: int) -> ExtractResult:
    """拡張子に応じてテキストを抽出する。呼び出し側は例外を気にしなくてよい。"""
    try:
        file_size = os.path.getsize(path)
        if file_size > max_bytes:
            raise ExtractionLimitError(f"ファイルサイズが上限を超えています: {max_bytes} bytes")
        if ext in TEXT_EXTENSIONS:
            return _text_result(*_extract_plain_text(path, max_bytes, file_size))
        if ext == "docx":
            return _text_result(*_extract_docx(path))
        if ext == "xlsx":
            return _text_result(*_extract_xlsx(path))
        if ext == "pptx":
            return _text_result(*_extract_pptx(path))
        if ext == "pdf":
            if not HAS_PYPDF:
                return ExtractResult(None, STATUS_SKIPPED, "pypdf 未導入 (pip install nodivra[pdf])")
            return _text_result(*_extract_pdf(path))
        return ExtractResult(None, STATUS_SKIPPED, f"未対応の拡張子: {ext}")
    except ExtractionLimitError as exc:
        return ExtractResult(None, STATUS_SKIPPED, str(exc))
    except Exception as exc:  # noqa: BLE001 - 個々のファイルの失敗で索引全体を止めない
        return ExtractResult(None, STATUS_FAILED, _format_extract_error(exc))


def _format_extract_error(exc: Exception) -> str:
    """例外種別・errno・メッセージを1行にまとめる。

    ここで作った文字列だけが呼び出し側（別プロセスのことがある）へ戻るため、
    ログを見ればファイルごとの失敗原因がその場で分かるよう情報を落とさない。
    """
    errno = getattr(exc, "errno", None)
    prefix = type(exc).__name__
    if errno is not None:
        prefix = f"{prefix} errno={errno}"
    # 例外メッセージに改行を含むことがあるため、1行の診断を壊さないよう畳む。
    message = " ".join(str(exc).split())
    return f"{prefix}: {message}"


def _limit_text(text: str) -> str:
    return text[:MAX_INDEXED_TEXT_CHARS]


def _text_result(
    text: str, truncated: bool, truncation_error: str | None = None
) -> ExtractResult:
    if truncated:
        return ExtractResult(
            _limit_text(text),
            STATUS_TRUNCATED,
            truncation_error
            or f"本文を先頭 {MAX_INDEXED_TEXT_CHARS:,} 文字まで索引しました",
        )
    return ExtractResult(text, STATUS_OK)


def _validate_archive(zf: zipfile.ZipFile, member_names: Iterable[str]) -> None:
    """実際に抽出する ZIP メンバーだけを展開前に検査する。"""
    total = 0
    for name in member_names:
        try:
            info = zf.getinfo(name)
        except KeyError:
            continue
        if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
            raise ExtractionLimitError(f"展開後サイズが上限を超えています: {info.filename}")
        total += info.file_size
        if total > MAX_ARCHIVE_TOTAL_BYTES:
            raise ExtractionLimitError("アーカイブ全体の展開後サイズが上限を超えています")
        if info.file_size and (
            info.compress_size == 0
            or info.file_size / info.compress_size > MAX_ARCHIVE_COMPRESSION_RATIO
        ):
            raise ExtractionLimitError(f"圧縮率が上限を超えています: {info.filename}")


def extract_batch(
    items: list[tuple[int, str, str, float]], max_bytes: int
) -> list[tuple[int, float, str, str | None, str | None]]:
    """(file_id, path, ext, mtime) の一括抽出。プロセスプールのタスク単位。

    返り値は (file_id, mtime, status, text, error)。例外は内部で吸収し、
    親プロセスがログ出力し、診断用に長さ制限してDBへ保存する。
    """
    out: list[tuple[int, float, str, str | None, str | None]] = []
    for file_id, path, ext, mtime in items:
        result = extract(path, ext, max_bytes)
        out.append((file_id, mtime, result.status, result.text, result.error))
    return out


def _extract_plain_text(
    path: str, max_bytes: int, file_size: int | None = None
) -> tuple[str, bool, str | None]:
    # 格納する文字数以上を読み込まない。UTF-8/16/32の最大幅とBOM分を含めても
    # 約1MiBに収まり、512MB設定×多数workerでもメモリが設定上限比例で増えない。
    read_bytes = min(max_bytes, MAX_INDEXED_TEXT_CHARS * _MAX_BYTES_PER_TEXT_CHAR + 4)
    with open(path, "rb") as f:
        raw = f.read(read_bytes)
    if file_size is None:
        file_size = os.path.getsize(path)
    unread_bytes_remain = file_size > len(raw)
    complete_input = not unread_bytes_remain
    # SQL Server系の出力など、Windows上のテキストにはUTF-16が使われる。
    # CP932はNULを含むUTF-16バイト列もエラーなく誤復号できるため、BOMを先に判定する。
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text, incomplete_tail = _decode_with_tail_state(
            raw, "utf-32", complete_input=complete_input
        )
        return _plain_text_result(text, unread_bytes_remain, incomplete_tail)
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text, incomplete_tail = _decode_with_tail_state(
            raw, "utf-16", complete_input=complete_input
        )
        return _plain_text_result(text, unread_bytes_remain, incomplete_tail)

    declared = _declared_encoding(raw)
    if declared is not None:
        try:
            text, incomplete_tail = _decode_with_tail_state(
                raw, declared, complete_input=complete_input
            )
            return _plain_text_result(text, unread_bytes_remain, incomplete_tail)
        except UnicodeDecodeError:
            # 壊れた/偶然一致した宣言は通常の自動判定へ戻す。
            pass

    utf8_text = _try_decode_prefix(raw, "utf-8-sig", final=complete_input)
    cp932_text = _try_decode_prefix(raw, "cp932", final=complete_input)
    incomplete_tail = False
    if complete_input and utf8_text is None and cp932_text is None:
        # strict decode が final flush だけで失敗した場合は、読めた接頭辞を
        # 保持しつつ TRUNCATED として明示する。内部の不正列は従来どおり
        # replacement fallback に任せ、末尾欠損と混同しない。
        utf8_text = _try_decode_prefix(raw, "utf-8-sig", final=False)
        cp932_text = _try_decode_prefix(raw, "cp932", final=False)
        incomplete_tail = utf8_text is not None or cp932_text is not None
    if utf8_text is not None:
        if cp932_text is not None and _prefer_cp932_ambiguous(utf8_text, cp932_text):
            text = cp932_text
        else:
            text = utf8_text
    elif cp932_text is not None:
        text = cp932_text
    else:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        text = decoder.decode(raw, final=complete_input)
    return _plain_text_result(text, unread_bytes_remain, incomplete_tail)


def _plain_text_result(
    text: str, unread_bytes_remain: bool, incomplete_tail: bool
) -> tuple[str, bool, str | None]:
    truncated = (
        unread_bytes_remain
        or incomplete_tail
        or len(text) > MAX_INDEXED_TEXT_CHARS
    )
    error = "本文末尾の不完全な文字列を除き、読み取れた部分を索引しました" if incomplete_tail else None
    return _limit_text(text), truncated, error


def _decode_with_tail_state(
    raw: bytes, encoding: str, *, complete_input: bool
) -> tuple[str, bool]:
    """既知encodingを復号し、完全入力の末尾欠損だけを明示して返す。"""
    try:
        return _decode_prefix(raw, encoding, final=complete_input), False
    except UnicodeDecodeError as final_error:
        if not complete_input:
            raise
        try:
            return _decode_prefix(raw, encoding, final=False), True
        except UnicodeDecodeError:
            raise final_error from None


def _decode_prefix(raw: bytes, encoding: str, *, final: bool) -> str:
    """末尾がマルチバイト文字の途中でも、読めた完全な文字までを返す。"""
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
    return decoder.decode(raw, final=final)


def _try_decode_prefix(raw: bytes, encoding: str, *, final: bool) -> str | None:
    try:
        return _decode_prefix(raw, encoding, final=final)
    except UnicodeDecodeError:
        return None


def _declared_encoding(raw: bytes) -> str | None:
    """先頭付近の coding/charset 宣言を、曖昧な BOM なし文書の明示規則にする。"""
    match = _ENCODING_DECLARATION_RE.search(raw[:4096])
    if match is None:
        return None
    compact = match.group("encoding").lower().replace(b"-", b"").replace(b"_", b"")
    if compact in {b"utf8"}:
        return "utf-8-sig"
    return "cp932"


def _prefer_cp932_ambiguous(utf8_text: str, cp932_text: str) -> bool:
    """両方で復号できる場合、明白な CP932 外字パターンだけを保守的に選ぶ。

    UTF-8 の絵文字・補助漢字・数学記号は優先して壊さない。通常の文章では
    どちらか一方の strict decode が失敗するため、この分岐自体がまれ。
    """
    has_gaiji = any(0xE000 <= ord(char) <= 0xF8FF for char in cp932_text)
    if not has_gaiji:
        return False
    unusual_supplementary = False
    for char in utf8_text:
        codepoint = ord(char)
        if codepoint <= 0xFFFF:
            continue
        if (
            0x1D000 <= codepoint <= 0x1D7FF
            or 0x1F000 <= codepoint <= 0x1FAFF
            or 0x20000 <= codepoint <= 0x323AF
            or 0xE0100 <= codepoint <= 0xE01EF
            or unicodedata.category(char).startswith("S")
        ):
            return False
        unusual_supplementary = True
    return unusual_supplementary


def _collect_xml_paragraphs(source, collector: _TextCollector) -> None:
    """DOCX/PPTX の run を段落境界を保ったまま予算へ直接流す。

    run 境界には表示上の空白がないため ``t`` は直結する。段落全体を
    ``list[str]`` に保持せず、各 run を collector へ渡すことで、単一段落が
    巨大でも文字数予算へ達した時点で XML の解析を止める。
    """
    paragraph_stack: list[bool] = []
    element_stack: list[ET.Element] = []
    separators = {"tab": "\t", "br": "\n", "cr": "\n"}
    for event, elem in ET.iterparse(source, events=("start", "end")):
        tag = _local_tag(elem)
        if event == "start":
            element_stack.append(elem)
            if tag == "p":
                paragraph_stack.append(False)
            continue

        text: str | None = None
        if tag == "t" and elem.text:
            text = elem.text
        elif paragraph_stack and tag in separators:
            text = separators[tag]

        keep_collecting = True
        if text:
            in_paragraph = bool(paragraph_stack)
            separate = not in_paragraph or not any(paragraph_stack)
            keep_collecting = collector.add(text, separate=separate)
            if in_paragraph:
                # XML では段落の入れ子は通常ないが、壊れかけの文書でも
                # 外側の段落と run を直結する従来動作を保つ。
                paragraph_stack[:] = [True] * len(paragraph_stack)

        if tag == "p" and paragraph_stack:
            paragraph_stack.pop()

        if len(element_stack) >= 2:
            element_stack[-2].remove(elem)
        element_stack.pop()
        elem.clear()
        if not keep_collecting:
            return


def _extract_docx(path: str) -> tuple[str, bool]:
    with zipfile.ZipFile(path) as zf:
        _validate_archive(zf, ("word/document.xml",))
        collector = _TextCollector(MAX_INDEXED_TEXT_CHARS)
        with zf.open("word/document.xml") as f:
            _collect_xml_paragraphs(f, collector)
        return collector.value(), collector.truncated


def _parse_shared_strings(source) -> list[str]:
    """xlsx の sharedStrings.xml をストリームで読み、共有文字列の一覧を返す。"""
    strings: list[str] = []
    buf: list[str] = []
    total_chars = 0
    for _event, elem in ET.iterparse(source, events=("end",)):
        tag = _local_tag(elem)
        if tag == "t" and elem.text:
            buf.append(elem.text)
        elif tag == "si":
            value = "".join(buf)
            total_chars += len(value)
            if len(strings) >= MAX_SHARED_STRING_COUNT or total_chars > MAX_SHARED_STRING_CHARS:
                raise ExtractionLimitError("XLSX の共有文字列が上限を超えています")
            strings.append(value)
            buf = []
            elem.clear()
    return strings


def _parse_sheet(source, shared_strings: list[str], collector: _TextCollector) -> None:
    """xlsx のシート XML をストリームで読み、セル文字列を parts へ追加する。"""
    for _event, elem in ET.iterparse(source, events=("end",)):
        tag = _local_tag(elem)
        if tag not in ("c", "row"):
            continue
        if tag == "c":
            cell_type = elem.attrib.get("t")
            if cell_type == "inlineStr":
                text = "".join(
                    node.text or "" for node in elem.iter() if _local_tag(node) == "t"
                )
                if text and not collector.add(text):
                    return
            else:
                value = next(
                    (node.text for node in elem if _local_tag(node) == "v" and node.text),
                    None,
                )
                if value is not None:
                    if cell_type == "s":
                        index = int(value)
                        if 0 <= index < len(shared_strings) and not collector.add(
                            shared_strings[index]
                        ):
                            return
                    else:
                        if not collector.add(value):
                            return
        elem.clear()


def _extract_xlsx(path: str) -> tuple[str, bool]:
    collector = _TextCollector(MAX_INDEXED_TEXT_CHARS)
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        sheets = sorted(
            name
            for name in names
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        shared_name = "xl/sharedStrings.xml"
        relevant_members = [*sheets]
        if shared_name in names:
            relevant_members.append(shared_name)
        _validate_archive(zf, relevant_members)

        shared_strings: list[str] = []
        if shared_name in names:
            with zf.open(shared_name) as f:
                shared_strings = _parse_shared_strings(f)

        for name in sheets:
            with zf.open(name) as f:
                _parse_sheet(f, shared_strings, collector)
            if collector.truncated:
                break

        # 最小構成の xlsx や壊れかけのファイルでも、共有文字列は検索可能にする。
        if not sheets:
            for value in shared_strings:
                if not collector.add(value):
                    break
    return collector.value(), collector.truncated


def _local_tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _extract_pptx(path: str) -> tuple[str, bool]:
    collector = _TextCollector(MAX_INDEXED_TEXT_CHARS)
    with zipfile.ZipFile(path) as zf:
        slides = sorted(
            n for n in zf.namelist()
            if n.startswith("ppt/slides/slide") and n.endswith(".xml")
        )
        _validate_archive(zf, slides)
        for name in slides:
            with zf.open(name) as f:
                _collect_xml_paragraphs(f, collector)
            if collector.truncated:
                break
    return collector.value(), collector.truncated


def _extract_pdf(path: str) -> tuple[str, bool]:
    reader = PdfReader(path)
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ExtractionLimitError("PDF のページ数が上限を超えています")
    collector = _TextCollector(MAX_INDEXED_TEXT_CHARS)

    def collect_text(text: str, *_args) -> None:
        # pypdf の返却文字列をページ全体分構築せず、断片ごとに予算へ収める。
        # PDF ストリームの展開自体は pypdf の責務であり、ここではファイルサイズと
        # ページ数も併用して極端な入力を抑制する。
        if text and not collector.add(text):
            raise _ExtractionCompleteError

    for page in reader.pages:
        try:
            page.extract_text(visitor_text=collect_text)
        except _ExtractionCompleteError:
            break
    return collector.value(), collector.truncated
