"""Phase 13 Structured QA Report Generator (reads baseline_inventory.json & qa_reports/junit.xml)."""

from __future__ import annotations

import json
import os
import pathlib
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
QA_DIR = REPO_ROOT / "qa"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def main() -> None:
    inv = json.loads((QA_DIR / "baseline_inventory.json").read_text(encoding="utf-8"))
    junit_path = REPORT_DIR / "junit.xml"
    total = passed = failed = skipped = 0
    if junit_path.is_file():
        root = ET.parse(junit_path).getroot()
        for ts in root.iter("testsuite"):
            t = int(ts.attrib.get("tests", 0))
            f = int(ts.attrib.get("failures", 0)) + int(ts.attrib.get("errors", 0))
            s = int(ts.attrib.get("skipped", 0))
            total += t
            failed += f
            skipped += s
        passed = max(0, total - failed - skipped)

    matrix_path = REPORT_DIR / "command_test_matrix.json"
    matrix_counts = {"tested_commands": 0, "unit_and_mocked_discord": 0, "unit_and_tree_inspection": 0, "live_discord_tested": 0}
    if matrix_path.is_file():
        mat = json.loads(matrix_path.read_text(encoding="utf-8"))
        matrix_counts["tested_commands"] = int(mat.get("tested_commands", 0))
        for r in mat.get("results", {}).values():
            layer = r.get("test_layer", "")
            if layer in matrix_counts:
                matrix_counts[layer] += 1
            if r.get("live_discord_tested"):
                matrix_counts["live_discord_tested"] += 1

    sha = os.getenv("GITHUB_SHA", "local")
    repo = os.getenv("GITHUB_REPOSITORY", "PixelDr1ft/Nebula-Manager-test")
    commit_url = f"https://github.com/{repo}/commit/{sha}" if sha != "local" else "local-run"

    summary = {
        "total_commands_discovered": inv["counts"]["total_commands"],
        "commands_tested": matrix_counts["tested_commands"],
        "unit_and_mocked_discord": matrix_counts["unit_and_mocked_discord"],
        "unit_and_tree_inspection": matrix_counts["unit_and_tree_inspection"],
        "live_discord_tested": matrix_counts["live_discord_tested"],
        "tests_total": total,
        "tests_passed": passed,
        "tests_failed": failed,
        "tests_skipped": skipped,
        "commit_url": commit_url,
    }
    (REPORT_DIR / "qa_report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    md = [
        "# Nebula Manager — QA Verification Report",
        "",
        f"- **Total Commands Discovered:** {summary['total_commands_discovered']}",
        f"- **Individual Commands Tested:** {summary['commands_tested']} ({summary['unit_and_mocked_discord']} unit/mocked Discord, {summary['unit_and_tree_inspection']} slash/tree inspection, {summary['live_discord_tested']} live Discord server)",
        f"- **Pytest Cases:** {total} total | {passed} passed | {failed} failed | {skipped} skipped",
        f"- **Commit:** {commit_url}",
        "",
    ]
    (REPORT_DIR / "qa_report.md").write_text("\n".join(md), encoding="utf-8")
    print("QA_REPORT_GENERATED:", json.dumps(summary))


if __name__ == "__main__":
    main()
