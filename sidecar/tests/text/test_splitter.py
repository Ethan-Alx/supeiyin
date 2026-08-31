from supeiyin.text.language_service import default_language_service
from supeiyin.text.splitter import SplitProfile, split_text


def test_zh_batch_respects_10000_and_preserves_every_character() -> None:
    paragraph = "第一段包含标点、空格 和换行。这里继续讲述故事！\n"
    source = paragraph * 500

    chunks = split_text(source, SplitProfile.ZH_BATCH)

    assert len(chunks) >= 2
    assert all(len(chunk.text) <= 10_000 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == source
    assert [chunk.sequence for chunk in chunks] == list(range(1, len(chunks) + 1))


def test_english_does_not_leave_common_abbreviation_at_chunk_end() -> None:
    source = "Mr. Cross waited for the next train. " * 300

    chunks = split_text(
        source,
        SplitProfile.EN_REST,
        boundary_graph=default_language_service.analyze(source, "en-US"),
    )

    assert len(chunks) >= 2
    assert all(not chunk.text.rstrip().endswith("Mr.") for chunk in chunks[:-1])
    assert "".join(chunk.text for chunk in chunks) == source


def test_splitter_does_not_cut_a_protected_long_token() -> None:
    protected = "https://example.com/" + ("verylongsegment" * 320)
    source = "Opening text. " + protected + " Closing text. " * 4

    chunks = split_text(
        source,
        SplitProfile.EN_REST,
        boundary_graph=default_language_service.analyze(source, "en-US"),
    )

    assert "".join(chunk.text for chunk in chunks) == source
    assert any(protected in chunk.text for chunk in chunks)


def test_english_batch_uses_large_inputs_to_reduce_azure_queue_overhead() -> None:
    source = ("The industrial floor buffer hummed with a low vibration. " * 2000)[:46_156]

    chunks = split_text(source, SplitProfile.EN_BATCH)

    assert 5 <= len(chunks) <= 6
    assert all(len(chunk.text) <= 10_000 for chunk in chunks)
    assert all(len(chunk.text) >= 5_200 for chunk in chunks[:-1])
    assert "".join(chunk.text for chunk in chunks) == source


def test_dragon_hd_rest_uses_shorter_chunks_than_standard_rest() -> None:
    source = ("The industrial floor buffer hummed with a low vibration. " * 1000)[:20_000]

    chunks = split_text(source, SplitProfile.EN_DRAGON_HD_REST)

    assert len(chunks) >= 7
    assert all(len(chunk.text) <= 2_800 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == source


def test_mai_rest_uses_stable_mid_sized_chunks_to_reduce_long_tail_retries() -> None:
    source = ("The industrial floor buffer hummed with a low vibration. " * 1000)[:20_000]

    chunks = split_text(source, SplitProfile.EN_MAI_REST)

    assert len(chunks) >= 7
    assert all(len(chunk.text) <= 3_200 for chunk in chunks)
    assert all(len(chunk.text) >= 1_800 for chunk in chunks[:-1])
    assert "".join(chunk.text for chunk in chunks) == source


def test_mai_batch_uses_smaller_inputs_than_standard_batch_for_experimental_voices() -> None:
    source = ("The industrial floor buffer hummed with a low vibration. " * 2000)[:46_156]

    chunks = split_text(source, SplitProfile.EN_MAI_BATCH)

    assert 6 <= len(chunks) <= 8
    assert all(len(chunk.text) <= 8_000 for chunk in chunks)
    assert all(len(chunk.text) >= 4_200 for chunk in chunks[:-1])
    assert "".join(chunk.text for chunk in chunks) == source


def test_japanese_korean_batch_uses_large_inputs_without_losing_text() -> None:
    source = ("静かな夜だった。그날 밤은 아주 조용했다。\n" * 2_000)[:31_500]

    chunks = split_text(source, SplitProfile.JA_KO_BATCH)

    assert 3 <= len(chunks) <= 4
    assert all(len(chunk.text) <= 10_000 for chunk in chunks)
    assert all(len(chunk.text) >= 5_800 for chunk in chunks[:-1])
    assert "".join(chunk.text for chunk in chunks) == source


def test_japanese_korean_rest_uses_stable_compact_chunks() -> None:
    source = ("彼は駅へ向かった。그는 역으로 향했다。" * 1_000)[:12_000]

    chunks = split_text(source, SplitProfile.JA_KO_REST)

    assert len(chunks) >= 4
    assert all(len(chunk.text) <= 3_200 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == source
