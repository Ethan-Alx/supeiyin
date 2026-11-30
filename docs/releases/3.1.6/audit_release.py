"""Verify final evidence and byte identities before marking 3.1.6 complete."""
import hashlib
import json
from pathlib import Path

ROOT = Path.cwd()
EVIDENCE = Path(__file__).parent


def read(name):
    return json.loads((EVIDENCE / name).read_text(encoding="utf-8-sig"))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    provenance = read("provenance.json")
    build = provenance["build_identity"]
    assert build["product_version"] == "3.1.6"
    artifacts = provenance["release_artifacts"]["artifacts"]
    required_artifacts = {"installer", "sidecar", "application", "guardian"}
    assert required_artifacts <= {a["label"] for a in artifacts if a["exists"]}
    for artifact in artifacts:
        if artifact["exists"]:
            assert sha(artifact["path"]) == artifact["sha256"], artifact["label"]
    assert sha(ROOT / "packaging/sidecar/supeiyin-sidecar.exe") == next(
        a["sha256"] for a in artifacts if a["label"] == "sidecar")
    for name, digest in read("source-at-build.json").items():
        assert sha(ROOT / name) == digest, f"production source changed after build: {name}"
    cases = read("frozen-four-cases.json")
    assert {c["case"] for c in cases} == {"divorced", "night22", "results1", "results34"}
    for case in cases + read("frozen-subtitles.json"):
        assert case["build_identity"]["build_id"] == build["build_id"]
        assert case["status"] == "completed" and case["pipeline"] == "3.6.0"
        q = case["quality"]
        assert q["source_coverage"] == 1 and q["hard_issue_count"] == 0
        assert q["publication_passed"] is True
    for case in cases:
        assert Path(case["srt_path"]).is_file()
        if case["case"] in {"divorced", "results1"}:
            assert case["quality"]["alignment_runtime"]["inference_executed"] is False
    restart = read("frozen-restart.json")
    assert restart["build_identity"]["build_id"] == build["build_id"]
    assert len(restart["after_restart"]) == 3
    assert all(j["status"] == "completed" and j["srt_exists"] and j["source_coverage"] == 1
               for j in restart["after_restart"])
    gates = {
        "backend-final-tests.log": "930 passed, 2 skipped",
        "frontend-tests.log": "pass 74",
        "browser-tests.log": "33 passed",
        "rust-tests.log": "24 passed",
        "frozen-smoke.log": "2 passed",
        "manager-recovery-tests.log": "143 passed",
        "frozen-runtime.log": "FROZEN_BATCH_RESTART_PASSED",
        "release-check.log": "RELEASE_ARTIFACTS_OK version=3.1.6",
        "provenance.log": "RELEASE_PROVENANCE_WRITTEN",
    }
    for name, marker in gates.items():
        assert marker in (EVIDENCE / name).read_text(encoding="utf-8-sig"), name
    release_log = (EVIDENCE / "release-check.log").read_text(encoding="utf-8-sig")
    for marker in ["RELEASE_CONSISTENCY_OK", "AUDIT_OK npm", "AUDIT_OK python", "AUDIT_OK rust", '"generation": 2']:
        assert marker in release_log, marker
    for path, digest in {
        "tools/subtitle_rescue.py":"d17487ed56aafe5c6a7d1c53b4b86618bdbdf9fb260ce649ef7c18853de7257f",
        "sidecar/tests/tools/test_subtitle_rescue.py":"2fc895e6e59af8cc5038fa14ab36372ddaa1f628c580edd136a9e40da64025b7",
    }.items():
        assert sha(ROOT / path) == digest
    items = [
        {"requirement":"1. Chinese/Latin boundaries and unchanged manuscript", "evidence":["frozen-four-cases.json","backend-final-tests.log"]},
        {"requirement":"2. Imported timing anomalies, retained zero-event evidence and local recovery", "evidence":["frozen-four-cases.json","backend-final-tests.log"]},
        {"requirement":"3. Low-coverage local windows and preserved timing", "evidence":["night22-current.json","frozen-four-cases.json","manager-recovery-tests.log"]},
        {"requirement":"4. Executed boundary recovery and repair-button evidence flow", "evidence":["backend-final-tests.log","rejected-candidate/reason.json","manager-recovery-tests.log","frozen-four-cases.json"]},
        {"requirement":"5. Collapsed anchors rejected before flash-cue layout; publication gates retained", "evidence":["backend-final-tests.log","frozen-four-cases.json"]},
        {"requirement":"6. Safe resource-stage diagnostics and interrupted operation recovery", "evidence":["backend-final-tests.log","frozen-restart.json"]},
        {"requirement":"7. Shared language regressions, normal ZIP, independent audio, frozen artifacts and release gates", "evidence":list(gates)+["frozen-subtitles.json","provenance.json"]},
    ]
    installer = next(a for a in artifacts if a["label"] == "installer")
    report = {"completed":True,"build_identity":build,"installer":installer,
        "requirements":[{**item,"status":"verified"} for item in items],
        "evidence_sha256":{p.name:sha(p) for p in EVIDENCE.iterdir()
                           if p.suffix in {".log",".json"} and p.name!="completion-check.json"},
        "limitations":["Internal unsigned build; not signed public stable qualification.",
                       "Real acoustic validation on RTX 4060 with prepared resources, not every colleague machine.",
                       "Subtitle success is not guaranteed for arbitrary mismatched or corrupt inputs."]}
    (EVIDENCE/"completion-check.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"completed":True,"build_id":build["build_id"],"installer_sha256":installer["sha256"]}))


if __name__ == "__main__":
    main()
