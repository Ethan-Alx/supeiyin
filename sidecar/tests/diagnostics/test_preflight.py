from pathlib import Path

from supeiyin.diagnostics.preflight import PreflightDiagnostics, PreflightRequest
from supeiyin.domain.models import OutputFormat, TtsMode
from supeiyin.persistence.repository import Repository


def test_preflight_diagnostics_inspects_text_output_voice_and_transport(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    diagnostics = PreflightDiagnostics(repository=repository)

    result = diagnostics.inspect(
        PreflightRequest(
            language="en-US",
            input_text="A short manuscript.",
            output_dir=tmp_path / "output",
            task_name="preflight",
            voice_short_name="en-US-JennyNeural",
            output_format=OutputFormat.MP3_24K_160K,
            mode=TtsMode.REST,
            subtitle_requested=False,
        )
    )

    assert result["ready"] is True
    assert result["raw_text_characters"] == len("A short manuscript.")
    assert result["checks"]["output"]["status"] == "ok"
    assert result["checks"]["voice_mode"]["status"] == "ok"
    assert result["checks"]["transport"]["status"] == "ok"
    assert result["checks"]["subtitle_runtime"]["ready"] is None
