from supeiyin.engine.rest_recovery import split_for_rest_recovery


def test_split_recovery_preserves_original_text_hash() -> None:
    text = "First sentence. " * 260

    parts = split_for_rest_recovery(text, max_chars=1_500)

    assert "".join(parts) == text
    assert all(len(part) <= 1_500 or " " not in part for part in parts)


def test_split_recovery_keeps_single_long_token_whole() -> None:
    text = "prefix " + ("x" * 1_700) + " suffix"

    parts = split_for_rest_recovery(text, max_chars=1_500)

    assert "".join(parts) == text
    assert any(len(part) > 1_500 and " " not in part.strip() for part in parts)


def test_split_recovery_handles_chinese_without_spaces() -> None:
    text = "这是第一句。这是第二句？这是第三句！" * 300

    parts = split_for_rest_recovery(text, max_chars=1_500)

    assert "".join(parts) == text
    assert len(parts) > 1
    assert all(len(part) <= 1_500 for part in parts)
    assert all(part[-1] in "。？！" for part in parts[:-1])


def test_split_recovery_handles_japanese_without_spaces() -> None:
    text = "これは最初の文です。次の文も続きます。最後まで読みます！" * 260

    parts = split_for_rest_recovery(text, max_chars=1_500)

    assert "".join(parts) == text
    assert len(parts) > 1
    assert all(len(part) <= 1_500 for part in parts)
