from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VoiceCapabilities:
    supports_batch: bool
    recommended_mode: str
    voice_family: str
    batch_state: str = "static_supported"
    batch_warning: str = ""


def voice_capabilities(short_name: str) -> VoiceCapabilities:
    compact = short_name.replace("-", "").replace("_", "").lower()
    if "dragonhd" in compact:
        if "omni" in compact:
            family = "DragonHD Omni"
        elif "flash" in compact:
            family = "DragonHD Flash"
        else:
            family = "DragonHD"
        return VoiceCapabilities(
            False,
            "rest",
            family,
            "unsupported",
            "DragonHD voices are limited to real-time synthesis.",
        )
    if "mai-voice-2" in short_name.lower():
        return VoiceCapabilities(
            True,
            "rest",
            "MAI-Voice-2",
            "experimental",
            (
                "MAI Batch support depends on the current region and voice; "
                "subtitles may require local alignment."
            ),
        )
    if "mai-voice-1" in short_name.lower():
        return VoiceCapabilities(
            True,
            "rest",
            "MAI-Voice-1",
            "experimental",
            (
                "MAI Batch support depends on the current region and voice; "
                "subtitles may require local alignment."
            ),
        )
    if "multilingual" in compact:
        return VoiceCapabilities(True, "batch", "Multilingual")
    return VoiceCapabilities(True, "batch", "Neural")
