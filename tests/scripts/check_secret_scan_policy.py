#!/usr/bin/env python3
"""Check reviewed scanner exceptions without printing scanned contents."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gitleaks", default="gitleaks")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    binary = shutil.which(args.gitleaks)
    if binary is None:
        print("secret policy: scanner unavailable")
        return 2
    root = Path(__file__).resolve().parents[2]
    config = (args.config or root / ".gitleaks.toml").resolve()
    # These are public configuration identifiers and documentation placeholders.
    # Keep fixtures independent of the allowlist expressions.
    benign = {
        "veadk/cloud/harness_app/env_mapping.py": (
            '        "api_key": "TOOL_MCP_ROUTER_API_KEY",\n'
        ),
        "frontend/src/automations/githubFields.ts": (
            '      accessKey: "BYTEPLUS_ACCESS_KEY",\n'
        ),
        "docs/content/docs/framework/tools/builtin-mcp.mdx": (
            '    api_key="your-api-key-here",\n'
        ),
    }
    synthetic = "ONLY_TEST_SENTINEL_8mA4xQ2vR6kP9zW3"
    scenarios = [
        ("reviewed_symbols", benign, False),
        (
            "multiline_symbols",
            {
                name: "# Header\n" + content + "# Footer\n"
                for name, content in benign.items()
            },
            False,
        ),
    ]
    for name, content in benign.items():
        scenarios.append(
            (
                "changed_value:" + name,
                {name: content.rsplit('"', 2)[0] + '"' + synthetic + '",\n'},
                True,
            )
        )
        scenarios.append(
            (
                "same_line_secret:" + name,
                {name: content.rstrip() + ' password="' + synthetic + '"\n'},
                True,
            )
        )
        scenarios.append(
            (
                "next_line_secret:" + name,
                {name: "# Header\n" + content + 'password="' + synthetic + '"\n'},
                True,
            )
        )
    scenarios.append(
        ("unreviewed_path", {"sample.py": next(iter(benign.values()))}, True)
    )
    results = []
    with tempfile.TemporaryDirectory(prefix="veadk-secret-policy-") as temp:
        base = Path(temp)
        for index, (name, files, expect_detection) in enumerate(scenarios):
            folder = base / str(index)
            folder.mkdir()
            for relative, content in files.items():
                path = folder / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            for command in (["git", "init", "-q"], ["git", "add", "--all"]):
                subprocess.run(
                    command, cwd=folder, capture_output=True, timeout=15, check=True
                )
            for mode, arguments in (
                ("directory", ["dir", "."]),
                ("staged", ["git", "--pre-commit", "--staged"]),
            ):
                report = base / f"report-{index}-{mode}.json"
                process = subprocess.run(
                    [
                        binary,
                        *arguments,
                        "--config",
                        str(config),
                        "--redact",
                        "--no-banner",
                        "--report-format=json",
                        "--report-path=" + str(report),
                    ],
                    capture_output=True,
                    cwd=folder,
                    timeout=15,
                    env={k: v for k, v in os.environ.items() if k in {"PATH", "HOME"}},
                )
                findings = json.loads(report.read_text()) if report.is_file() else None
                detected = bool(findings)
                passed = (
                    process.returncode == (1 if expect_detection else 0)
                    and findings is not None
                    and detected == expect_detection
                )
                results.append({"case": name, "mode": mode, "passed": passed})
    print(json.dumps({"cases": results, "passed": all(r["passed"] for r in results)}))
    return 0 if all(row["passed"] for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
