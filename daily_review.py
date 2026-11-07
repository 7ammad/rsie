"""Run the capped daily Codex review and apply separately reviewed instruction trials."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from instruction_fix import reconcile
from feedback_review import run_feedback
from ledger_intake import atomic_write
from review_index import run
from trial_worker import step


def main():
    config = json.loads(Path(__file__).with_name("review-config.json").read_text(encoding="utf-8-sig"))
    state = Path(config["state"])
    state.mkdir(parents=True, exist_ok=True)
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        os.environ.pop(name, None)
    status = {"at": datetime.now(timezone.utc).isoformat()}
    home = Path.home()
    try:
        status["instruction_fixes"] = reconcile(home / ".rsie" / "instruction-fixes",
                                                 home / ".codex" / "AGENTS.md")
        executable = Path(config["codex"])
        # Alternate UTC calendar days so fresh trials and discovery share a single call per day.
        day = datetime.now(timezone.utc).date().toordinal()
        if day % 2 == 0:
            status["trial"] = step(state, state / "trials", home / ".rsie" / "instruction-fixes" /
                                   "independently-reviewed", executable)
        if isinstance(status.get("trial"), dict):
            status["result"] = "Trial advanced"
            if status["trial"]["stage"] == "earned":
                status["instruction_fixes"] = reconcile(home / ".rsie" / "instruction-fixes",
                                                         home / ".codex" / "AGENTS.md")
        elif day % 4 == 1 or status.get("trial") == "No eligible trial":
            status["feedback"] = run_feedback(Path(config["index"]), state, executable)
            status["result"] = status["feedback"]
            if status["feedback"] == "No eligible feedback":
                status["result"] = run(Path(config["index"]), state, 1, "gpt-6.1-sol", executable=executable)
        else:
            status["result"] = run(Path(config["index"]), state, 1, "gpt-6.1-sol", executable=executable)
        return int(any("error" in row or row.get("status") == "instruction-missing"
                       for row in status["instruction_fixes"]))
    except Exception as exc:
        status["error"] = str(exc)
        raise
    finally:
        atomic_write(state / "last-attempt.json", json.dumps(status, indent=2).encode())


if __name__ == "__main__":
    raise SystemExit(main())
