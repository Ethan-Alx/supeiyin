from supeiyin.usage.billing import (
    clean_redundant_whitespace,
    estimate_billable_characters,
)


def test_estimated_billable_characters_keeps_whitespace_billable() -> None:
    assert estimate_billable_characters("A B\n") == 4


def test_estimated_billable_characters_counts_cjk_ideographs_twice() -> None:
    assert estimate_billable_characters("中文A字かな한글") == 11


def test_clean_redundant_whitespace_preserves_language_boundaries() -> None:
    text = "  Hello     world\tagain  \r\n\r\n\r\n中文　　段落  "

    cleaned = clean_redundant_whitespace(text)

    assert cleaned == "Hello world again\n\n中文段落"


def test_clean_redundant_whitespace_removes_cjk_spacing_without_joining_latin() -> None:
    text = (
        "\u4ed6 \u8d70 \u8fdb Azure Speech \u63a7\u5236\u53f0\u3002\n"
        "\u5979 \u8bf4 Hello   world\uff0c\u518d\u770b 2026 \u5e74 \u8ba1\u5212\u3002"
    )

    cleaned = clean_redundant_whitespace(text)

    assert cleaned == (
        "\u4ed6\u8d70\u8fdb Azure Speech \u63a7\u5236\u53f0\u3002\n"
        "\u5979\u8bf4 Hello world\uff0c\u518d\u770b 2026 \u5e74\u8ba1\u5212\u3002"
    )


def test_clean_redundant_whitespace_preserves_korean_word_spacing() -> None:
    text = (
        "  박씨   집안의\t시아버지는 여러 해 동안 시어머니를 때리고 욕했다.  \n"
        "\n\n"
        "그는   Azure Speech 테스트를 다시 확인했다.  "
    )

    cleaned = clean_redundant_whitespace(text)

    assert cleaned == (
        "박씨 집안의 시아버지는 여러 해 동안 시어머니를 때리고 욕했다.\n\n"
        "그는 Azure Speech 테스트를 다시 확인했다."
    )
    assert "박씨집안의" not in cleaned
    assert "여러해" not in cleaned
