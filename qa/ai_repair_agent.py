"""Phase 8 & 10 Autonomous AI Repair Agent (runs in GitHub Actions on qa branch only)."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import py_compile
import re
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "bot.py"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)

sys.path.insert(0, str(REPO_ROOT / "qa"))
from check_approval_policy import verify_against_baseline  # noqa: E402

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
MAX_ATTEMPTS = 3


def _run_pytest() -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-v", "--tb=short"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr)[-8000:]


def _extract_relevant_snippets(pytest_log: str) -> str:
    line_nums = [int(m) for m in re.findall(r"bot\.py:(\d+)", pytest_log)]
    lines = BOT_PY.read_text(encoding="utf-8").splitlines()
    if not line_nums:
        return "\n".join(f"{i+1}: {l}" for i, l in enumerate(lines[:120]))
    chunks = []
    for ln in line_nums[:4]:
        start = max(0, ln - 40)
        end = min(len(lines), ln + 40)
        chunks.append(f"--- bot.py lines {start+1}-{end} ---\n" + "\n".join(f"{i+1}: {lines[i]}" for i in range(start, end)))
    return "\n\n".join(chunks)


def main() -> int:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        msg = "GEMINI_API_KEY secret is not configured in GitHub Actions Secrets."
        (REPORT_DIR / "repair_report.md").write_text(f"# AI Repair Report\n\n- **Status:** skipped\n- **Reason:** {msg}\n", encoding="utf-8")
        print(msg)
        return 1

    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=GEMINI_BASE_URL)
    original_bot = BOT_PY.read_text(encoding="utf-8")
    tried_hashes: set[str] = set()
    attempts_log: list[dict] = []

    for attempt in range(1, MAX_ATTEMPTS + 1):
        rc, log_tail = _run_pytest()
        if rc == 0:
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Report\n\n- **Status:** repaired\n- **Attempts:** {attempt - 1}\n- **Approval Policy:** PASSED\n",
                encoding="utf-8",
            )
            return 0

        snippets = _extract_relevant_snippets(log_tail)
        prompt = (
            "You are Nebula Manager's strict QA repair agent.\n"
            "Analyze the pytest failure and propose a minimal bug fix in bot.py.\n"
            "STRICT RULES:\n"
            "1. NEVER add, remove, rename commands, aliases, parameters, or change permissions/schemas.\n"
            "2. If fixing requires changing intended behavior or is unclear, return status='needs_approval' or 'unclear'.\n"
            "3. Return ONLY valid JSON with keys: status ('fix'|'needs_approval'|'unclear'), reason, target, replacement.\n\n"
            f"PYTEST OUTPUT:\n{log_tail[-4000:]}\n\n"
            f"RELEVANT CODE:\n{snippets}\n"
        )
        resp = client.chat.completions.create(
            model=os.getenv("AI_REPAIR_MODEL", "gemini-2.5-flash"),
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=1500,
        )
        raw = (resp.choices[0].message.content or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S)
        try:
            proposal = json.loads(raw)
        except json.JSONDecodeError as exc:
            attempts_log.append({"attempt": attempt, "outcome": f"invalid_json: {exc}"})
            continue

        status = proposal.get("status", "unclear")
        if status != "fix":
            BOT_PY.write_text(original_bot, encoding="utf-8")
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Stopped\n\n- **Status:** {status}\n- **Reason:** {proposal.get('reason', '')}\n",
                encoding="utf-8",
            )
            return 1

        target = proposal.get("target", "")
        replacement = proposal.get("replacement", "")
        patch_hash = hashlib.sha256(f"{target}\n=>\n{replacement}".encode("utf-8")).hexdigest()
        if not target or target not in original_bot or patch_hash in tried_hashes:
            attempts_log.append({"attempt": attempt, "outcome": "target_not_found_or_duplicate_patch"})
            continue
        tried_hashes.add(patch_hash)

        patched = original_bot.replace(target, replacement, 1)
        BOT_PY.write_text(patched, encoding="utf-8")

        try:
            py_compile.compile(str(BOT_PY), doraise=True)
        except py_compile.PyCompileError as exc:
            BOT_PY.write_text(original_bot, encoding="utf-8")
            attempts_log.append({"attempt": attempt, "outcome": f"syntax_error: {exc}"})
            continue

        violations = verify_against_baseline()
        if violations:
            BOT_PY.write_text(original_bot, encoding="utf-8")
            (REPORT_DIR / "repair_report.md").write_text(
                "# AI Repair Blocked by Approval Policy\n\n" + "\n".join(f"- {v}" for v in violations),
                encoding="utf-8",
            )
            return 1

        rc_after, _ = _run_pytest()
        if rc_after == 0:
            (REPORT_DIR / "repair_report.md").write_text(
                f"# AI Repair Succeeded\n\n- **Attempt:** {attempt}\n- **Reason:** {proposal.get('reason', '')}\n- **Approval Policy:** PASSED\n",
                encoding="utf-8",
            )
            return 0

        BOT_PY.write_text(original_bot, encoding="utf-8")
        attempts_log.append({"attempt": attempt, "outcome": "pytest_still_failing"})

    BOT_PY.write_text(original_bot, encoding="utf-8")
    (REPORT_DIR / "repair_report.md").write_text(
        f"# AI Repair Failed After {MAX_ATTEMPTS} Attempts\n\n```json\n{json.dumps(attempts_log, indent=2)}\n```\n",
        encoding="utf-8",
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
