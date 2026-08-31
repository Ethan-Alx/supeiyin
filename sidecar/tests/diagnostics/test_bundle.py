import json
import zipfile
from pathlib import Path

from supeiyin.diagnostics.bundle import create_diagnostic_bundle
from supeiyin.persistence.repository import Repository


def test_diagnostic_zip_contains_no_secret(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    log_path = tmp_path / "sidecar.log"
    log_path.write_text(
        "Ocp-Apim-Subscription-Key: log-secret\n"
        "https://blob.example/result.zip?sig=sas-secret\n",
        encoding="utf-8",
    )
    output_path = tmp_path / "diagnostics.zip"

    create_diagnostic_bundle(
        output_path,
        repository=repository,
        log_paths=[log_path],
        safe_settings={"api_key": "settings-secret", "global_jobs": 5},
    )

    with zipfile.ZipFile(output_path) as archive:
        contents = "\n".join(
            archive.read(name).decode("utf-8") for name in archive.namelist()
        )
    assert "log-secret" not in contents
    assert "sas-secret" not in contents
    assert "settings-secret" not in contents
    assert "[REDACTED]" in contents
    assert json.loads(zipfile.ZipFile(output_path).read("summary.json"))["version"]
    publications = repository.list_artifact_publications(None)
    assert len(publications) == 1
    assert publications[0]["artifact_kind"] == "diagnostic_bundle"
    assert publications[0]["state"] == "completed"
