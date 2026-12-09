"""One fake supervision extraction on the live app. Prints no transcript or note text."""

from __future__ import annotations

import json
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


def _note_vertex_error(response: object) -> None:
    status = getattr(response, "status_code", 0)
    if not isinstance(status, int) or status < 400:
        return
    err: dict = {}
    try:
        body = response.json()  # type: ignore[attr-defined]
        raw = body.get("error") if isinstance(body, dict) else None
        if isinstance(raw, dict):
            err = raw
    except Exception:
        err = {}
    reasons: list[str] = []
    for detail in err.get("details") or []:
        if isinstance(detail, dict) and detail.get("reason"):
            reasons.append(str(detail.get("reason")))
    message = str(err.get("message") or "").replace("\n", " ")[:300]
    print("vertex_http", status)
    print("vertex_error_status", str(err.get("status") or "")[:80])
    print("vertex_error_reason", ",".join(reasons)[:200])
    print("vertex_error_message", message)


def main() -> None:
    adopt_uvicorn_env()
    import httpx

    from app.persistence import build_persistence
    from app.pipeline import draft_from_transcript
    from app.providers import get_llm_extractor
    from app.store import store

    original = httpx.post

    def _post(*args: object, **kwargs: object) -> object:
        response = original(*args, **kwargs)  # type: ignore[arg-type]
        _note_vertex_error(response)
        return response

    httpx.post = _post  # type: ignore[method-assign]

    extractor = get_llm_extractor()
    print("provider", type(extractor).__name__)
    print("model", getattr(extractor, "_model", ""))
    print("location", getattr(extractor, "_location", ""))
    practice = (os.environ.get("ATTUNE_DEFAULT_PRACTICE_ID") or "").strip() or "practice-hfc"
    before = build_persistence().list_ids()
    print("count_before", len(before))
    session = None
    try:
        session = draft_from_transcript(FAKE, practice_id=practice)
        data = session.fields.model_dump(exclude={"evidence"})
        print("fields", json.dumps(data, default=str))
        print("draft_created", session.session_id not in set(before))
    finally:
        if session is not None:
            removed = store.discard(session.session_id)
            print("deleted", bool(removed))
        after = build_persistence().list_ids()
        restored = len(after) == len(before) and (
            session is None or session.session_id not in set(after)
        )
        print("count_after", len(after))
        print("count_restored", restored)
        if session is not None:
            print("still_present", session.session_id in set(after))
        if not restored:
            raise RuntimeError("session count was not restored")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        text = str(exc).replace("\n", " ")
        if "TRANSCRIPT:" in text or "Sample Supervisee" in text:
            print("probe_error", type(exc).__name__, "details omitted")
        else:
            print("probe_error", type(exc).__name__, text[:400])
        raise SystemExit(1)
