from supeiyin.domain.voice_capabilities import voice_capabilities


def test_dragon_hd_variants_are_rest_only() -> None:
    for short_name in (
        "en-US-Jenny:DragonHDLatestNeural",
        "en-US-Jenny:DragonHDOmniLatestNeural",
        "en-US-Jenny:DragonHDFlashLatestNeural",
    ):
        capabilities = voice_capabilities(short_name)
        assert capabilities.supports_batch is False
        assert capabilities.recommended_mode == "rest"
        assert capabilities.voice_family.startswith("DragonHD")
        assert capabilities.batch_state == "unsupported"


def test_standard_neural_voice_remains_batch_compatible() -> None:
    capabilities = voice_capabilities("en-US-JennyNeural")

    assert capabilities.supports_batch is True
    assert capabilities.recommended_mode == "batch"
    assert capabilities.voice_family == "Neural"
    assert capabilities.batch_state == "static_supported"


def test_mai_voice_one_allows_experimental_batch_probe() -> None:
    capabilities = voice_capabilities("en-US-Iris:MAI-Voice-1")

    assert capabilities.batch_state == "experimental"
    assert capabilities.supports_batch is True
    assert capabilities.recommended_mode == "rest"
    assert capabilities.voice_family == "MAI-Voice-1"


def test_mai_voice_two_allows_experimental_batch_probe_for_longform() -> None:
    capabilities = voice_capabilities("en-US-Harper:MAI-Voice-2")

    assert capabilities.batch_state == "experimental"
    assert capabilities.supports_batch is True
    assert capabilities.recommended_mode == "rest"
    assert capabilities.voice_family == "MAI-Voice-2"
