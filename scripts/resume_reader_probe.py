"""One fake resume parse on the live app. Prints no resume text and saves nothing."""

from __future__ import annotations

import json
import os
from pathlib import Path

FAKE = (
    "Sample Applicant\n"
    "Full legal name: Sample Applicant\n"
    "First name: Sample\n"
    "Personal email: sample.applicant@example.com\n"
    "Phone: (555) 010-0199\n"
    "Credentials: MA\n"
    "Position: Sample Clinician\n"
)


def adopt_uvicorn_env() -> None:
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        if b"uvicorn" not in cmd:
            continue
        for item in raw.split(b"\0"):
            if b"=" not in item:
                continue
            key, value = item.split(b"=", 1)
            os.environ[key.decode()] = value.decode()
        return
    raise SystemExit("uvicorn process not found")


def _file_count(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for item in path.rglob("*") if item.is_file())


def _hiring_counts() -> dict[str, int]:
    from app.hiring.engine import hiring

    payload = hiring._read()
    totals = {"candidates": 0, "offers": 0, "hires": 0, "resumes": 0}
    practices = payload.get("practices") if isinstance(payload, dict) else None
    if not isinstance(practices, dict):
        return totals
    for row in practices.values():
        if not isinstance(row, dict):
            continue
        totals["candidates"] += len(row.get("candidates") or {})
        totals["offers"] += len(row.get("offers") or {})
        totals["hires"] += len(row.get("hires") or {})
        totals["resumes"] += len(row.get("resumes") or {})
    return totals


def _snapshot() -> tuple[bytes, int, dict[str, int]]:
    onboarding = Path(os.environ.get("ATTUNE_ONBOARDING_DATA_PATH") or "/data/onboarding.enc")
    files = Path(os.environ.get("ATTUNE_ONBOARDING_FILES_PATH") or "/data/onboarding_files")
    blob = onboarding.read_bytes() if onboarding.is_file() else b""
    return blob, _file_count(files), _hiring_counts()


def main() -> None:
    adopt_uvicorn_env()
    from app.hiring.resume import ResumeReadError, _account_identity, _fresh_cache, read_resume

    project, email = _account_identity()
    override = (os.environ.get("GEMINI_MODEL") or "").strip()
    print("identity", email)
    print("project", project)
    print("location", "global")
    print("gemini_model_override", override or "unset")
    print("auth", "service_account_key")
    before_blob, before_files, before_counts = _snapshot()
    print("count_before", json.dumps(before_counts))
    print("files_before", before_files)
    try:
        fields = read_resume(FAKE.encode(), "sample-applicant.txt")
    except ResumeReadError as exc:
        print("probe_error", exc.stage, exc.http_status, exc.google_status, exc.reason)
        print("error_model", exc.model)
        print("error_location", exc.location)
        raise
    cached = _fresh_cache()
    print("model", cached[0] if cached else "")
    print("used_location", cached[1] if cached else "")
    print("fields", json.dumps(fields))
    after_blob, after_files, after_counts = _snapshot()
    print("count_after", json.dumps(after_counts))
    print("files_after", after_files)
    print("onboarding_unchanged", before_blob == after_blob)
    print("counts_restored", before_counts == after_counts and before_files == after_files)
    if before_blob != after_blob or before_counts != after_counts or before_files != after_files:
        raise RuntimeError("hiring store changed")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        text = str(exc).replace("\n", " ")
        if "Sample Applicant" in text or "sample.applicant" in text or "private_key" in text:
            print("probe_error", type(exc).__name__, "details omitted")
        else:
            print("probe_error", type(exc).__name__, text[:300])
        raise SystemExit(1)
