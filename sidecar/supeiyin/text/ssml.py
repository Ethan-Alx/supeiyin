from __future__ import annotations

from xml.etree import ElementTree

from supeiyin.domain.models import VoiceSettings

SSML_NAMESPACE = "http://www.w3.org/2001/10/synthesis"
MSTTS_NAMESPACE = "https://www.w3.org/2001/mstts"
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"

ElementTree.register_namespace("", SSML_NAMESPACE)
ElementTree.register_namespace("mstts", MSTTS_NAMESPACE)


def _percent(value: float) -> str:
    return f"{round((value - 1.0) * 100):+d}%"


def build_ssml(text: str, *, language: str, settings: VoiceSettings) -> str:
    speak = ElementTree.Element(
        f"{{{SSML_NAMESPACE}}}speak",
        {"version": "1.0", f"{{{XML_NAMESPACE}}}lang": language},
    )
    voice = ElementTree.SubElement(
        speak,
        f"{{{SSML_NAMESPACE}}}voice",
        {"name": settings.short_name},
    )
    parent = voice
    if settings.style and settings.style != "default":
        parent = ElementTree.SubElement(
            voice,
            f"{{{MSTTS_NAMESPACE}}}express-as",
            {
                "style": settings.style,
                "styledegree": f"{settings.style_degree:g}",
            },
        )
    prosody = ElementTree.SubElement(
        parent,
        f"{{{SSML_NAMESPACE}}}prosody",
        {
            "rate": _percent(settings.rate),
            "pitch": f"{settings.pitch_hz:+d}Hz",
            "volume": _percent(settings.volume),
        },
    )
    prosody.text = text
    return ElementTree.tostring(speak, encoding="unicode", short_empty_elements=False)
