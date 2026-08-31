from xml.etree import ElementTree

from supeiyin.domain.models import OutputFormat, VoiceSettings
from supeiyin.text.ssml import build_ssml


def test_ssml_escapes_user_text_and_remains_valid_xml() -> None:
    settings = VoiceSettings(
        short_name="en-US-OnyxTurboMultilingualNeural",
        output_format=OutputFormat.MP3_24K_160K,
        rate=1.1,
        pitch_hz=-5,
        volume=0.9,
    )

    xml = build_ssml("A < B & C", language="en-US", settings=settings)

    root = ElementTree.fromstring(xml)
    assert root.tag.endswith("speak")
    assert "A &lt; B &amp; C" in xml
    assert 'name="en-US-OnyxTurboMultilingualNeural"' in xml
