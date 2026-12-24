from nodivra.services.extractors import (
    MAX_INDEXED_TEXT_CHARS,
    STATUS_TRUNCATED,
    extract,
)


def test_content_extraction_is_bounded_before_fts_storage(tmp_path) -> None:
    source = tmp_path / "large.txt"
    source.write_text("x" * (MAX_INDEXED_TEXT_CHARS + 100), encoding="utf-8")

    result = extract(str(source), "txt", MAX_INDEXED_TEXT_CHARS + 100)

    assert result.status == STATUS_TRUNCATED
    assert result.text is not None
    assert len(result.text) == MAX_INDEXED_TEXT_CHARS
