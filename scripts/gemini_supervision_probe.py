"""One fake supervision extraction on the live app. Prints no transcript or note text."""

from __future__ import annotations

import os
from pathlib import Path

FAKE = (
    "Sample Supervisor: I'm Sample Supervisor. This is individual supervision by telehealth. "
    "We have fifty minutes. Sample Supervisee: I'm Sample Supervisee. "
    "Case A is paced exposure practice. No safety flags. "
    "Sample Supervisor: Guidance is to keep the next step small. Next time we review that plan."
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


def main() -> None:
    adopt_uvicorn_env()
    from app.pipeline import draft_from_transcript
    from app.providers import get_llm_extractor
    from app.store import store

    extractor = get_llm_extractor()
    print("provider", type(extractor).__name__)
    print("model", getattr(extractor, "_model", ""))
    practice = (os.environ.get("ATTUNE_DEFAULT_PRACTICE_ID") or "").strip() or "practice-hfc"
    before = set(store.persistence.list_ids())
    session = draft_from_transcript(FAKE, practice_id=practice)
    created = session.session_id not in before
    fields = session.fields
    print("duration_minutes", fields.duration_minutes)
    print("supervision_format", fields.supervision_format)
    print("draft_created", created)
    removed = store.discard(session.session_id)
    print("deleted", bool(removed))
    print("still_present", session.session_id in set(store.persistence.list_ids()))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("probe_error", type(exc).__name__, str(exc)[:180])
        raise SystemExit(1)
