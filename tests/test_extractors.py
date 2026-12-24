import io
import zipfile

import pytest

from nodivra.services import extractors
from nodivra.services.extractors import (
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_TRUNCATED,
    extract,
)

MAX = 10 * 1024 * 1024


def test_plain_text_utf8(tmp_path) -> None:
    p = tmp_path / "memo.txt"
    p.write_text("こんにちは world", encoding="utf-8")
    result = extract(str(p), "txt", MAX)
    assert result.status == STATUS_OK
    assert "こんにちは" in result.text


def test_sql_is_extracted_as_plain_text(tmp_path) -> None:
    p = tmp_path / "schema.sql"
    p.write_text("CREATE TABLE users (id INTEGER PRIMARY KEY);", encoding="utf-8")

    result = extract(str(p), "sql", MAX)

    assert result.status == STATUS_OK
    assert result.text == "CREATE TABLE users (id INTEGER PRIMARY KEY);"


def test_sql_utf16_bom_is_decoded_before_cp932(tmp_path) -> None:
    p = tmp_path / "unicode-schema.sql"
    p.write_text("CREATE TABLE 監査ログ (識別子 INTEGER);", encoding="utf-16")

    result = extract(str(p), "sql", MAX)

    assert result.status == STATUS_OK
    assert result.text == "CREATE TABLE 監査ログ (識別子 INTEGER);"
    assert "\x00" not in result.text


def test_large_sql_read_is_bounded_by_text_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extractors, "MAX_INDEXED_TEXT_CHARS", 20)
    p = tmp_path / "large.sql"
    p.write_text("SELECT '検索対象';\n" * 1_000, encoding="utf-8")
    requested_sizes: list[int] = []
    real_open = open

    class RecordingReader:
        def __init__(self, file_obj) -> None:
            self._file_obj = file_obj

        def __enter__(self):
            self._file_obj.__enter__()
            return self

        def __exit__(self, *args):
            return self._file_obj.__exit__(*args)

        def read(self, size: int = -1):
            requested_sizes.append(size)
            return self._file_obj.read(size)

    def recording_open(path, mode="r", *args, **kwargs):
        file_obj = real_open(path, mode, *args, **kwargs)
        return RecordingReader(file_obj) if path == str(p) and mode == "rb" else file_obj

    monkeypatch.setattr("builtins.open", recording_open)

    result = extract(str(p), "sql", MAX)

    assert result.status == STATUS_TRUNCATED
    assert len(result.text) == 20
    assert requested_sizes == [84]


def test_plain_text_cp932(tmp_path) -> None:
    p = tmp_path / "sjis.txt"
    p.write_bytes("日本語テキスト".encode("cp932"))
    result = extract(str(p), "txt", MAX)
    assert result.status == STATUS_OK
    assert "日本語テキスト" in result.text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"# coding: utf-8\nabc\xe3", "# coding: utf-8\nabc"),
        (b"\xff\xfeA\x00B", "A"),
    ],
)
def test_complete_plain_text_with_incomplete_character_tail_is_explicitly_truncated(
    tmp_path, raw: bytes, expected: str
) -> None:
    p = tmp_path / "incomplete.txt"
    p.write_bytes(raw)

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_TRUNCATED
    assert result.text == expected
    assert result.error is not None
    assert "末尾" in result.error


def test_prefix_decode_defers_an_incomplete_multibyte_tail_until_final_flush() -> None:
    raw_prefix = "abc😀".encode()[:-1]

    assert extractors._decode_prefix(raw_prefix, "utf-8", final=False) == "abc"
    with pytest.raises(UnicodeDecodeError):
        extractors._decode_prefix(raw_prefix, "utf-8", final=True)


def test_docx(tmp_path) -> None:
    p = tmp_path / "doc.docx"
    xml = (
        '<?xml version="1.0"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>議事録の本文</w:t></w:r>"
        "<w:r><w:t>続きのテキスト</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", xml)
    result = extract(str(p), "docx", MAX)
    assert result.status == STATUS_OK
    assert "議事録の本文" in result.text
    assert "続きのテキスト" in result.text


def test_xlsx(tmp_path) -> None:
    p = tmp_path / "book.xlsx"
    xml = (
        '<?xml version="1.0"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>売上データ</t></si><si><t>合計</t></si></sst>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", xml)
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c t="s"><v>0</v></c><c><v>1250</v></c></row></sheetData>'
            "</worksheet>",
        )
    result = extract(str(p), "xlsx", MAX)
    assert result.status == STATUS_OK
    assert "売上データ" in result.text
    assert "1250" in result.text


def test_xlsx_inline_string(tmp_path) -> None:
    p = tmp_path / "inline.xlsx"
    xml = (
        '<?xml version="1.0"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row><c t="inlineStr"><is><t>進捗確認</t></is></c></row></sheetData>'
        "</worksheet>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", xml)
    result = extract(str(p), "xlsx", MAX)
    assert result.status == STATUS_OK
    assert "進捗確認" in result.text


def test_pptx(tmp_path) -> None:
    p = tmp_path / "slides.pptx"
    xml = (
        '<?xml version="1.0"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<a:t>スライドタイトル</a:t></p:sld>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", xml)
    result = extract(str(p), "pptx", MAX)
    assert result.status == STATUS_OK
    assert "スライドタイトル" in result.text


def test_unsupported_extension(tmp_path) -> None:
    p = tmp_path / "app.exe"
    p.write_bytes(b"MZ")
    result = extract(str(p), "exe", MAX)
    assert result.status == STATUS_SKIPPED


def test_broken_file_reports_failed(tmp_path) -> None:
    p = tmp_path / "broken.docx"
    p.write_bytes(b"this is not a zip")
    result = extract(str(p), "docx", MAX)
    assert result.status == "FAILED"
    assert result.error
    # ログだけで原因が分かるよう、例外種別を残す。
    assert "BadZipFile" in result.error


def test_failed_extraction_error_includes_errno_when_available(tmp_path) -> None:
    missing = tmp_path / "does_not_exist.txt"

    result = extract(str(missing), "txt", MAX)

    assert result.status == "FAILED"
    assert "FileNotFoundError" in result.error
    assert "errno=2" in result.error


def test_failed_extraction_error_collapses_embedded_line_breaks() -> None:
    from nodivra.services.extractors import _format_extract_error

    message = _format_extract_error(ValueError("first line\r\nsecond line\nthird line"))

    assert "\n" not in message
    assert "\r" not in message
    assert "first line second line third line" in message


def test_plain_text_utf8_bom_is_stripped(tmp_path) -> None:
    p = tmp_path / "bom.txt"
    p.write_bytes(b"\xef\xbb\xbf" + "BOM付きテキスト".encode())
    result = extract(str(p), "txt", MAX)
    assert result.status == STATUS_OK
    assert result.text == "BOM付きテキスト"  # 先頭に U+FEFF を残さない


def test_extract_batch_collects_results(tmp_path) -> None:
    from nodivra.services.extractors import extract_batch

    a = tmp_path / "a.txt"
    a.write_text("アルファ", encoding="utf-8")
    b = tmp_path / "b.bin"
    b.write_bytes(b"\x00\x01")
    items = [(1, str(a), "txt", 10.0), (2, str(b), "bin", 20.0)]

    results = extract_batch(items, MAX)

    assert results[0] == (1, 10.0, STATUS_OK, "アルファ", None)
    assert results[1][0] == 2
    assert results[1][2] == STATUS_SKIPPED
    assert "未対応の拡張子" in results[1][4]


def test_xlsx_shared_string_with_runs(tmp_path) -> None:
    import zipfile as _zipfile

    p = tmp_path / "runs.xlsx"
    sst = (
        '<?xml version="1.0"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><r><t>前半</t></r><r><t>後半</t></r></si></sst>"
    )
    sheet = (
        '<?xml version="1.0"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row><c t="s"><v>0</v></c></row></sheetData></worksheet>'
    )
    with _zipfile.ZipFile(p, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", sst)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    result = extract(str(p), "xlsx", MAX)
    assert result.status == STATUS_OK
    assert "前半後半" in result.text


def test_office_extraction_stops_at_text_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extractors, "MAX_INDEXED_TEXT_CHARS", 20)
    p = tmp_path / "large.docx"
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{'x' * 100}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", xml)

    result = extract(str(p), "docx", MAX)

    assert result.status == STATUS_TRUNCATED
    assert result.text == "x" * 20


def test_single_large_office_paragraph_stops_parsing_after_budget() -> None:
    xml = b"<p>" + b"<r><t>x</t></r>" * 100_000 + b"</p>"
    source = io.BytesIO(xml)
    collector = extractors._TextCollector(20)

    extractors._collect_xml_paragraphs(source, collector)

    assert collector.value() == "x" * 20
    assert collector.truncated is True
    assert source.tell() < len(xml)


def test_office_archive_with_large_member_is_skipped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extractors, "MAX_ARCHIVE_MEMBER_BYTES", 10)
    p = tmp_path / "oversized.docx"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", "x" * 11)

    result = extract(str(p), "docx", MAX)

    assert result.status == STATUS_SKIPPED
    assert "展開後サイズ" in result.error


def test_office_archive_with_extreme_compression_ratio_is_skipped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extractors, "MAX_ARCHIVE_COMPRESSION_RATIO", 2)
    p = tmp_path / "compressed.docx"
    with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "x" * 1_000)

    result = extract(str(p), "docx", MAX)

    assert result.status == STATUS_SKIPPED
    assert "圧縮率" in result.error


def test_pdf_extraction_stops_at_text_budget(tmp_path, monkeypatch) -> None:
    class Page:
        def extract_text(self, *, visitor_text) -> None:
            visitor_text("x" * 100, None, None, None, None)

    class Reader:
        def __init__(self, _path: str) -> None:
            self.pages = [Page(), Page()]

    monkeypatch.setattr(extractors, "HAS_PYPDF", True)
    monkeypatch.setattr(extractors, "PdfReader", Reader, raising=False)
    monkeypatch.setattr(extractors, "MAX_INDEXED_TEXT_CHARS", 20)
    p = tmp_path / "large.pdf"
    p.write_bytes(b"%PDF")

    result = extract(str(p), "pdf", MAX)

    assert result.status == STATUS_TRUNCATED
    assert result.text == "x" * 20


def test_office_ignores_large_unused_archive_members(tmp_path, monkeypatch) -> None:
    p = tmp_path / "with-media.docx"
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>検索できる本文</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", xml)
        zf.writestr("word/media/unused.bin", b"x" * (len(xml.encode("utf-8")) + 100))

    # 実際に読む document.xml の上限だけは、本文を収められる値にする。
    monkeypatch.setattr(extractors, "MAX_ARCHIVE_MEMBER_BYTES", len(xml.encode("utf-8")) + 1)
    result = extract(str(p), "docx", MAX)

    assert result.status == STATUS_OK
    assert "検索できる本文" in result.text


def test_text_collector_matches_join_prefix_at_separator_boundary() -> None:
    collector = extractors._TextCollector(2)

    assert collector.add("x")
    assert not collector.add("y")
    assert collector.value() == "x "


def test_pdf_page_limit_is_checked_before_extraction(tmp_path, monkeypatch) -> None:
    class Page:
        def extract_text(self, *, visitor_text) -> None:
            raise AssertionError("ページ上限超過時は抽出してはならない")

    class Reader:
        def __init__(self, _path: str) -> None:
            self.pages = [Page(), Page()]

    monkeypatch.setattr(extractors, "HAS_PYPDF", True)
    monkeypatch.setattr(extractors, "PdfReader", Reader, raising=False)
    monkeypatch.setattr(extractors, "MAX_PDF_PAGES", 1)
    p = tmp_path / "too-many-pages.pdf"
    p.write_bytes(b"%PDF")

    result = extract(str(p), "pdf", MAX)

    assert result.status == STATUS_SKIPPED
    assert "ページ数" in result.error


def test_ambiguous_cp932_gaiji_is_not_misdecoded_as_utf8(tmp_path) -> None:
    p = tmp_path / "gaiji.txt"
    # CP932: U+E04F（ユーザー定義外字）+ 半角句点2つ。
    # 同じ4バイトは UTF-8 の U+10861 としても strict decode できる。
    p.write_bytes(bytes.fromhex("f090a1a1"))

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == "\ue04f\uff61\uff61"


@pytest.mark.parametrize(
    ("raw_hex", "expected"),
    [
        ("f0908181", "\ue04f\uff1d"),
        ("f090829f", "\ue04f\u3041"),
    ],
)
def test_ambiguous_cp932_gaiji_with_non_halfwidth_companion(
    tmp_path, raw_hex: str, expected: str
) -> None:
    p = tmp_path / "gaiji-companion.txt"
    p.write_bytes(bytes.fromhex(raw_hex))

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == expected


def test_explicit_utf8_keeps_ambiguous_supplementary_character(tmp_path) -> None:
    p = tmp_path / "utf8.txt"
    text = "# coding: utf-8\n\U00010861"
    p.write_bytes(text.encode("utf-8"))

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == text


def test_utf8_emoji_is_not_misdecoded_as_cp932_gaiji(tmp_path) -> None:
    p = tmp_path / "emoji.txt"
    p.write_text("進捗 \U0001f9e0", encoding="utf-8")

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == "進捗 \U0001f9e0"


def test_utf8_supplementary_cjk_is_not_misdecoded_as_cp932_gaiji(tmp_path) -> None:
    p = tmp_path / "cjk-extension.txt"
    text = "\U00020861"
    p.write_bytes(text.encode("utf-8"))

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == text


def test_utf8_supplementary_math_is_not_misdecoded_as_cp932_gaiji(tmp_path) -> None:
    p = tmp_path / "math-symbol.txt"
    text = "\U0001d400"
    p.write_bytes(text.encode("utf-8"))

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == text


def test_docx_concatenates_runs_within_paragraph_and_separates_paragraphs(
    tmp_path,
) -> None:
    p = tmp_path / "runs.docx"
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:r><w:t>File</w:t></w:r><w:r><w:t>Searcher</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Next</w:t></w:r></w:p>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", xml)

    result = extract(str(p), "docx", MAX)

    assert result.status == STATUS_OK
    assert result.text == "FileSearcher Next"


def test_pptx_concatenates_runs_within_paragraph(tmp_path) -> None:
    p = tmp_path / "runs.pptx"
    xml = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<a:p><a:r><a:t>File</a:t></a:r><a:r><a:t>Searcher</a:t></a:r></a:p>"
        "</p:sld>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", xml)

    result = extract(str(p), "pptx", MAX)

    assert result.status == STATUS_OK
    assert result.text == "FileSearcher"


def test_exact_text_budget_is_not_reported_as_truncated(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extractors, "MAX_INDEXED_TEXT_CHARS", 20)
    p = tmp_path / "exact.txt"
    p.write_text("x" * 20, encoding="utf-8")

    result = extract(str(p), "txt", MAX)

    assert result.status == STATUS_OK
    assert result.text == "x" * 20


def test_extract_batch_propagates_truncated_status(tmp_path, monkeypatch) -> None:
    from nodivra.services.extractors import extract_batch

    monkeypatch.setattr(extractors, "MAX_INDEXED_TEXT_CHARS", 20)
    p = tmp_path / "large.txt"
    p.write_text("x" * 21, encoding="utf-8")

    results = extract_batch([(1, str(p), "txt", 10.0)], MAX)

    assert results[0][:4] == (1, 10.0, STATUS_TRUNCATED, "x" * 20)
    assert "先頭 20 文字" in results[0][4]
