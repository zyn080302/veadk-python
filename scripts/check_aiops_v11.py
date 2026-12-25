"""Mandatory V11 integration gate using the installed, frozen candidate wheels.

Run this file with the candidate environment's Python. No dependency resolution,
cloud calls or legacy SDK qualification suites are performed here.
"""

import importlib.metadata as metadata
import json
import os
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


TESTS = (
    "tests/cloud/test_studio_spawn_budget.py",
    "tests/cloud/test_studio_mr1654_compat.py",
    "tests/cloud/test_studio_codex_contract.py",
    "tests/runtime/codex/test_codex_provider_extension.py",
    "tests/runtime/codex/test_studio_readonly_resources.py",
    "tests/runtime/codex/test_codex_v11_composition.py",
    "tests/runtime/codex/test_codex_aiops_incident_report.py",
    "tests/runtime/codex/test_codex_aiops_delivery_policy.py",
    "tests/runtime/codex/test_codex_aiops_delivery_network.py",
    "tests/runtime/codex/test_codex_aiops_delivery_history.py",
    "tests/runtime/codex/test_codex_aiops_delivery.py",
    "tests/runtime/codex/test_codex_studio_harness_smoke.py",
    "tests/runtime/codex/test_codex_studio_tools.py",
    "tests/runtime/codex/test_codex_studio_tools_smoke.py",
)


def main():
    import veadk
    import agentkit_aiops
    import pytest

    root = Path(__file__).resolve().parents[1]
    expected = {
        "veadk-python": "1.1.31+aiops.20261225.2",
        "agentkit-aiops-agent": "0.1.51+v11.20261225.2",
        "openai-codex": "0.172.0",
    }
    for name, version in expected.items():
        if metadata.version(name) != version:
            raise SystemExit("Candidate distribution version mismatch: " + name)
    for module in (veadk, agentkit_aiops):
        if (
            not Path(module.__file__)
            .resolve()
            .is_relative_to(Path(sys.prefix).resolve())
        ):
            raise SystemExit("Gate requires installed candidate packages")
    if any(
        os.getenv(name)
        for name in (
            "VOLCENGINE_ACCESS_KEY",
            "VOLCENGINE_SECRET_KEY",
            "VOLCENGINE_SESSION_TOKEN",
            "MODEL_AGENT_API_KEY",
            "ARK_API_KEY",
            "OPENAI_API_KEY",
        )
    ):
        raise SystemExit("Use an isolated test environment without live credentials")
    os.environ.update(
        CODEX_RUN_SMOKE="1",
        OTEL_SDK_DISABLED="true",
        PYTHON_DOTENV_DISABLED="1",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
    )
    # Product imports above are installed wheels. Only application examples and
    # regression code are loaded from this exact source checkout.
    sys.path.insert(0, str(root))
    report = Path.cwd() / "aiops-v11-gate.xml"
    rc = pytest.main(
        [
            "-o",
            "addopts=",
            "-o",
            "pythonpath=",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "-q",
            *[str(root / path) for path in TESTS],
            "--junitxml=" + str(report),
        ]
    )
    if not report.is_file():
        raise SystemExit("V11 gate produced no result")
    cases = list(ET.parse(report).iter("testcase"))
    counts = {
        kind: sum(case.find(kind) is not None for case in cases)
        for kind in ("failure", "error", "skipped")
    }
    counts["pass"] = len(cases) - sum(counts.values())
    print(
        json.dumps(
            {
                "versions": expected,
                "counts": counts,
                "environment": "installed wheels and loopback fixtures",
            }
        )
    )
    raise SystemExit(
        rc or int(not cases or any(counts[k] for k in ("failure", "error", "skipped")))
    )


if __name__ == "__main__":
    main()
