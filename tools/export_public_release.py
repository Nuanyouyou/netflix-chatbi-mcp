"""Whitelisted public-release exporter and 7-gate compliance scanner.

Exports strictly vetted production code, semantic catalogs, evaluation artifacts,
bilingual documentation, container configuration, screenshots, and clean-clone tests
to an isolated output directory, then verifies all 7 release security and cleanliness
gates. Never invokes `git push`.

Usage:
    python -m tools.export_public_release --output-dir <target_dir> [--require-screenshots]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Final

from src.warehouse_schema import PROJECT_ROOT

MAX_FILE_SIZE_BYTES: Final[int] = 5 * 1024 * 1024  # 5 MB

REQUIRED_SCREENSHOTS: Final[tuple[str, ...]] = (
    "assets/screenshots/chatbi_workbench/01_chatbi_query.png",
    "assets/screenshots/chatbi_workbench/02_bi_overview.png",
    "assets/screenshots/chatbi_workbench/03_sql_sandbox_safe.png",
    "assets/screenshots/chatbi_workbench/04_sql_sandbox_blocked.png",
    "assets/screenshots/chatbi_workbench/05_eval_trace_mcp.png",
)

WHITELIST_PYTHON_DIRS: Final[tuple[str, ...]] = (
    "api",
    "app",
    "mcp_server",
    "src",
)

WHITELIST_EXACT_FILES: Final[tuple[str, ...]] = (
    "tools/__init__.py",
    "tools/evaluate_chatbi_e2e.py",
    "tools/export_public_release.py",
    "data/semantic/business_metrics_catalog.json",
    "data/eval/chatbi_e2e_scenarios.json",
    "docs/MCP_INTEGRATION_GUIDE.md",
    "reports/warehouse_modeling_report_zh.md",
    "reports/chatbi_e2e_eval_results.json",
    "reports/chatbi_e2e_eval_report_zh.md",
    "tests/__init__.py",
    "tests/test_phase1_warehouse.py",
    "tests/test_phase2_chatbi_and_guard.py",
    "tests/test_phase3_mcp_and_e2e.py",
    "tests/test_phase4_api_and_workbench.py",
    "Dockerfile",
    "docker-compose.yml",
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "requirements.txt",
    "run_chatbi_stack.bat",
    "LICENSE",
    "CHANGELOG.md",
    "README.md",
    "README_ZH.md",
)

FORBIDDEN_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        "original_materials",
        ".venv",
        "venv",
        "logs",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

FORBIDDEN_REL_PATHS: Final[frozenset[str]] = frozenset(
    {
        "AGENTS.md",
        "DELIVERY_REPORT.md",
        "docs/PHASE_0_BASELINE_AUDIT.md",
        "docs/original_materials_sha256.json",
        "tests/test_phase0_environment.py",
        ".env",
    }
)

FORBIDDEN_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".log"}
)

TEXT_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".py",
        ".md",
        ".json",
        ".yml",
        ".yaml",
        ".txt",
        ".bat",
        ".sh",
        ".toml",
        ".ini",
        ".cfg",
        ".example",
        ".gitignore",
        ".dockerignore",
    }
)

TEXT_EXACT_NAMES: Final[frozenset[str]] = frozenset(
    {"Dockerfile", "LICENSE", ".gitignore", ".dockerignore", ".env.example"}
)

DRIVE_PATH_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:sk-[A-Za-z0-9\-_]{16,}|AIza[0-9A-Za-z\-_]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})"
)
STUDENT_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Fa-f0-9.\-_])\d{8,9}(?![A-Fa-f0-9.\-_])"
)
INTERNAL_CODE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:WO_\d+|Phase\s*\d+(?:\.\d+)?|V\d+\.\d+)\b"
)
MD_LINK_RE: Final[re.Pattern[str]] = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _is_text_file(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS or path.name in TEXT_EXACT_NAMES


def _clean_output_dir(output_dir: Path) -> None:
    """Clear existing non-.git entries in output_dir before fresh whitelisted export."""
    output_dir.mkdir(parents=True, exist_ok=True)
    for child in list(output_dir.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def _collect_whitelisted_files(source_root: Path) -> list[Path]:
    """Resolve all whitelisted files relative to source_root."""
    selected: list[Path] = []
    seen: set[Path] = set()

    for dir_rel in WHITELIST_PYTHON_DIRS:
        base = source_root / dir_rel
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            if py_file not in seen:
                seen.add(py_file)
                selected.append(py_file)

    for rel_str in WHITELIST_EXACT_FILES:
        candidate = source_root / rel_str
        if candidate.is_file() and candidate not in seen:
            seen.add(candidate)
            selected.append(candidate)

    screenshots_dir = source_root / "assets" / "screenshots" / "chatbi_workbench"
    if screenshots_dir.is_dir():
        for png_file in sorted(screenshots_dir.glob("*.png")):
            if png_file.is_file() and png_file not in seen:
                seen.add(png_file)
                selected.append(png_file)

    return selected


def scan_public_release(
    target_dir: Path | str,
    require_screenshots: bool = False,
) -> dict[str, Any]:
    """Run all 7 hard release gates over an exported public repository directory."""
    root = Path(target_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Public release directory not found: {root.name}")

    forbidden_hits: list[str] = []
    oversized_hits: list[dict[str, Any]] = []
    drive_path_hits: list[str] = []
    secret_hits: list[str] = []
    pii_hits: list[dict[str, Any]] = []
    internal_code_hits: list[dict[str, Any]] = []
    broken_links: list[dict[str, str]] = []
    pending_screenshots: list[str] = []

    exported_files: list[Path] = []
    for entry in sorted(root.rglob("*")):
        rel_parts = entry.relative_to(root).parts
        if ".git" in rel_parts:
            continue
        rel_posix = entry.relative_to(root).as_posix()

        # Gate 1: Forbidden files / directories
        if any(part in FORBIDDEN_DIR_NAMES for part in rel_parts):
            forbidden_hits.append(rel_posix)
            continue
        if rel_posix in FORBIDDEN_REL_PATHS:
            forbidden_hits.append(rel_posix)
            continue
        if entry.is_file() and entry.name.startswith(".env") and entry.name != ".env.example":
            forbidden_hits.append(rel_posix)
            continue
        if entry.is_file() and entry.suffix.lower() in FORBIDDEN_EXTENSIONS:
            forbidden_hits.append(rel_posix)
            continue

        if entry.is_file():
            exported_files.append(entry)

    required_screenshot_set = set(REQUIRED_SCREENSHOTS)

    for file_path in exported_files:
        rel_posix = file_path.relative_to(root).as_posix()
        size_bytes = file_path.stat().st_size

        # Gate 2: File size limit (<= 5 MB)
        if size_bytes > MAX_FILE_SIZE_BYTES:
            oversized_hits.append({"path": rel_posix, "size_bytes": size_bytes})

        if not _is_text_file(file_path):
            continue

        text = file_path.read_text(encoding="utf-8", errors="strict")

        # Gate 3: Host drive absolute paths
        if DRIVE_PATH_RE.search(text):
            drive_path_hits.append(rel_posix)

        # Gate 4: Hardcoded secrets
        if SECRET_RE.search(text):
            secret_hits.append(rel_posix)

        # Gate 5: Academic PII (8-9 digit student IDs)
        id_matches = STUDENT_ID_RE.findall(text)
        if id_matches:
            pii_hits.append({"path": rel_posix, "matches": id_matches[:5]})

        # Gate 6: Internal dev codes across all non-test exported files
        is_test_file = rel_posix.startswith("tests/")
        if not is_test_file:
            code_matches = sorted(set(INTERNAL_CODE_RE.findall(text)))
            if code_matches:
                internal_code_hits.append({"path": rel_posix, "matches": code_matches})

        # Gate 7: Broken local Markdown links & screenshot links
        if file_path.suffix.lower() == ".md":
            for raw_target in MD_LINK_RE.findall(text):
                target = raw_target.strip().strip("<>").split()[0]
                if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                clean_target = target.split("#", 1)[0].split("?", 1)[0]
                if not clean_target:
                    continue
                resolved_target = (file_path.parent / clean_target).resolve()
                try:
                    target_rel = resolved_target.relative_to(root).as_posix()
                except ValueError:
                    broken_links.append({"source": rel_posix, "target": target})
                    continue

                if not resolved_target.is_file() or resolved_target.stat().st_size == 0:
                    if target_rel in required_screenshot_set and not require_screenshots:
                        if target_rel not in pending_screenshots:
                            pending_screenshots.append(target_rel)
                    else:
                        broken_links.append({"source": rel_posix, "target": target})

    # If screenshots are required, explicitly verify all 5 locked screenshots exist and are non-empty.
    if require_screenshots:
        for shot_rel in REQUIRED_SCREENSHOTS:
            shot_path = root / shot_rel
            if not shot_path.is_file() or shot_path.stat().st_size == 0:
                entry_missing = {"source": "required_screenshots", "target": shot_rel}
                if entry_missing not in broken_links:
                    broken_links.append(entry_missing)

    gates = {
        "gate_1_zero_forbidden_files": {
            "passed": len(forbidden_hits) == 0,
            "count": len(forbidden_hits),
            "violations": forbidden_hits,
        },
        "gate_2_zero_oversized_files": {
            "passed": len(oversized_hits) == 0,
            "count": len(oversized_hits),
            "violations": oversized_hits,
        },
        "gate_3_zero_host_drive_paths": {
            "passed": len(drive_path_hits) == 0,
            "count": len(drive_path_hits),
            "violations": drive_path_hits,
        },
        "gate_4_zero_hardcoded_secrets": {
            "passed": len(secret_hits) == 0,
            "count": len(secret_hits),
            "violations": secret_hits,
        },
        "gate_5_zero_academic_pii": {
            "passed": len(pii_hits) == 0,
            "count": len(pii_hits),
            "violations": pii_hits,
        },
        "gate_6_zero_internal_dev_codes": {
            "passed": len(internal_code_hits) == 0,
            "count": len(internal_code_hits),
            "violations": internal_code_hits,
        },
        "gate_7_zero_broken_markdown_links": {
            "passed": len(broken_links) == 0,
            "count": len(broken_links),
            "violations": broken_links,
            "require_screenshots": bool(require_screenshots),
            "pending_screenshots": sorted(pending_screenshots),
        },
    }

    all_passed = all(g["passed"] for g in gates.values())
    return {
        "status": "PASS" if all_passed else "FAIL",
        "all_gates_passed": all_passed,
        "exported_file_count": len(exported_files),
        "require_screenshots": bool(require_screenshots),
        "gates": gates,
    }


def export_public_release(
    output_dir: Path | str,
    source_root: Path | str = PROJECT_ROOT,
    require_screenshots: bool = False,
) -> dict[str, Any]:
    """Export whitelisted production files to `output_dir` and run all 7 release gates."""
    src = Path(source_root).resolve()
    dst = Path(output_dir).resolve()

    if dst == src or (src / "original_materials") in dst.parents or dst == (src / "original_materials"):
        raise ValueError("Refusing to export into the source repository root or original_materials/.")

    _clean_output_dir(dst)

    whitelisted_files = _collect_whitelisted_files(src)
    copied_rel_paths: list[str] = []
    for src_file in whitelisted_files:
        rel = src_file.relative_to(src)
        target_file = dst / rel
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, target_file)
        copied_rel_paths.append(rel.as_posix())

    # Ensure screenshots directory exists cleanly even when screenshots are pending.
    shots_dir = dst / "assets" / "screenshots" / "chatbi_workbench"
    shots_dir.mkdir(parents=True, exist_ok=True)

    gate_report = scan_public_release(dst, require_screenshots=require_screenshots)
    gate_report["copied_files"] = sorted(copied_rel_paths)
    return gate_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export a clean, whitelisted public release and verify all 7 release gates."
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        required=True,
        help="Destination directory for the isolated public repository export.",
    )
    parser.add_argument(
        "--require-screenshots",
        action="store_true",
        help="Fail Gate 7 if any of the 5 workbench PNG screenshots are missing or empty.",
    )
    args = parser.parse_args(argv)

    report = export_public_release(
        output_dir=args.output_dir,
        source_root=PROJECT_ROOT,
        require_screenshots=bool(args.require_screenshots),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["all_gates_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
