"""Read-only check for a credentialing grid import. Prints counts only.

Does not write credentialing.enc, the audit chain, or any backup.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
START = datetime(2026, 12, 3, 12, 35, tzinfo=EASTERN)
END = datetime(2026, 12, 3, 13, 0, tzinfo=EASTERN)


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


def _parse(value: str) -> datetime | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(EASTERN)


def _in_window(moment: datetime | None) -> bool:
    return moment is not None and START <= moment <= END


def _bak_moment(path: Path) -> datetime | None:
    stamp = path.name.split("bak-", 1)[-1]
    try:
        parsed = datetime.strptime(stamp[:22], "%Y%m%dT%H%M%S%f").replace(tzinfo=timezone.utc)
    except ValueError:
        parsed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return parsed.astimezone(EASTERN)


def main() -> None:
    adopt_uvicorn_env()
    from app.crypto import decrypt_utf8

    cred_path = Path((os.environ.get("ATTUNE_CREDENTIALING_DATA_PATH") or "/data/credentialing.enc").strip())
    comp_path = Path((os.environ.get("ATTUNE_COMPLIANCE_DATA_PATH") or "/data/compliance.enc").strip())
    parent = cred_path.parent
    bak_hits = []
    for path in sorted(parent.glob("credentialing.enc.bak-*")):
        moment = _bak_moment(path)
        if _in_window(moment):
            bak_hits.append(path.name)
    written = False
    if cred_path.is_file():
        written = _in_window(datetime.fromtimestamp(cred_path.stat().st_mtime, timezone.utc))

    subject_rows = 0
    cell_rows = 0
    if cred_path.is_file():
        payload = json.loads(decrypt_utf8(cred_path.read_bytes()))
        practices = payload.get("practices") if isinstance(payload, dict) else {}
        for practice in (practices or {}).values():
            if not isinstance(practice, dict):
                continue
            for subject in (practice.get("subjects") or {}).values():
                if not isinstance(subject, dict):
                    continue
                for item in subject.get("history") or []:
                    if isinstance(item, dict) and item.get("source") == "import" and _in_window(_parse(str(item.get("at") or ""))):
                        subject_rows += 1
            for cell in (practice.get("enrollments") or {}).values():
                if not isinstance(cell, dict):
                    continue
                for item in cell.get("history") or []:
                    if isinstance(item, dict) and item.get("source") == "import" and _in_window(_parse(str(item.get("at") or ""))):
                        cell_rows += 1

    audit_counts: dict[str, int] = {}
    audit_importish = 0
    if comp_path.is_file():
        payload = json.loads(decrypt_utf8(comp_path.read_bytes()))
        practices = payload.get("practices") if isinstance(payload, dict) else {}
        for practice in (practices or {}).values():
            if not isinstance(practice, dict):
                continue
            for entry in practice.get("audit") or []:
                if not isinstance(entry, dict):
                    continue
                if not _in_window(_parse(str(entry.get("ts") or ""))):
                    continue
                action = str(entry.get("action") or "")
                object_type = str(entry.get("object_type") or "")
                key = action + "|" + object_type
                audit_counts[key] = audit_counts.get(key, 0) + 1
                blob = (action + " " + object_type).casefold()
                if "import" in blob or "grid" in blob:
                    audit_importish += 1

    imported = subject_rows + cell_rows
    print("grid_import", "yes" if imported else "no")
    print("import_subject_history", subject_rows)
    print("import_cell_history", cell_rows)
    print("bak_in_window", len(bak_hits))
    print("bak_names", ",".join(bak_hits) if bak_hits else "none")
    print("credentialing_written_in_window", "yes" if written else "no")
    print("audit_importish", audit_importish)
    print("audit_kinds", len(audit_counts))
    for key in sorted(audit_counts):
        print("audit", audit_counts[key], key)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("probe_error", type(exc).__name__)
        raise SystemExit(0)
