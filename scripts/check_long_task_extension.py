#!/usr/bin/env python3
# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Require an exact installed core artifact and real optional-extension E2E."""

from __future__ import annotations

import argparse
from email.parser import BytesParser
import hashlib
from importlib import metadata
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile


def verify_core(wheel: Path, expected_sha: str) -> None:
    if not wheel.is_file() or len(expected_sha) != 64:
        raise SystemExit("A delivered wheel and its exact SHA256 are required")
    actual = (
        hashlib.file_digest(wheel.open("rb"), "sha256").hexdigest()
        if sys.version_info >= (3, 11)
        else hashlib.sha256(wheel.read_bytes()).hexdigest()
    )
    if actual != expected_sha.lower():
        raise SystemExit("Core wheel SHA256 mismatch")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        meta_names = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(meta_names) != 1:
            raise SystemExit("Core wheel must contain one distribution")
        declared = BytesParser().parsebytes(archive.read(meta_names[0]))
        if declared["Name"].replace("_", "-") != "veadk-long-task-core":
            raise SystemExit("Expected the standalone VeADK core distribution")
        try:
            installed = metadata.distribution("veadk-long-task-core")
        except metadata.PackageNotFoundError:
            raise SystemExit(
                "Install the exact delivered core wheel before running this gate"
            ) from None
        if installed.version != declared["Version"]:
            raise SystemExit("Installed core version differs from delivered wheel")
        sources = [
            name
            for name in names
            if name.startswith(("long_task_core/", "long_task_adapters/"))
            and not name.endswith("/")
        ]
        if not sources:
            raise SystemExit("Core wheel has no implementation files")
        for name in sources:
            path = Path(installed.locate_file(name))
            if (
                not path.is_file()
                or hashlib.sha256(path.read_bytes()).digest()
                != hashlib.sha256(archive.read(name)).digest()
            ):
                raise SystemExit("Installed core files differ from delivered wheel")
        import long_task_core
        import long_task_adapters.codex_responses

        expected_import = Path(
            installed.locate_file("long_task_core/__init__.py")
        ).resolve()
        if Path(long_task_core.__file__).resolve() != expected_import:
            raise SystemExit("Core import is shadowed by another source tree")
        expected_adapter = Path(
            installed.locate_file("long_task_adapters/codex_responses.py")
        ).resolve()
        if (
            Path(long_task_adapters.codex_responses.__file__).resolve()
            != expected_adapter
        ):
            raise SystemExit("Codex adapter import is shadowed by another source tree")
        installed_sources = {
            str(p)
            for p in (installed.files or ())
            if str(p).startswith(("long_task_core/", "long_task_adapters/"))
            and not str(p).endswith(".pyc")
        }
        if installed_sources != set(sources):
            raise SystemExit("Installed core contains unexpected or missing files")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-wheel", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument(
        "--report", type=Path, help="Retain the JUnit evidence at this path"
    )
    args = parser.parse_args()
    verify_core(args.core_wheel, args.sha256)
    if not os.environ.get("C1_E2E_POSTGRES_DSN"):
        raise SystemExit(
            "C1_E2E_POSTGRES_DSN is required; PostgreSQL cannot be skipped"
        )
    if not os.environ.get("VEADK_TEST_SIDECAR_COMMAND"):
        raise SystemExit(
            "VEADK_TEST_SIDECAR_COMMAND is required for installed process recovery"
        )
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="veadk-long-task-gate-") as directory:
        report = Path(directory) / "junit.xml"
        env = dict(os.environ, LITELLM_LOCAL_MODEL_COST_MAP="True", CODEX_RUN_SMOKE="1")
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/extensions/harness/test_long_task_e2e.py",
                    "tests/extensions/harness/test_codex_long_task_smoke.py",
                    "tests/runtime/codex/test_process_launcher.py",
                    "tests/extensions/harness/sidecar_runtime/test_process_supervisor_integration.py",
                    "-q",
                    "-p",
                    "no:xdist",
                    "--tb=short",
                    "--junitxml=" + str(report),
                ],
                cwd=root,
                env=env,
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SystemExit(
                "Long-task E2E exceeded the 300-second gate deadline"
            ) from None
        if args.report and report.is_file():
            args.report.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(report, args.report)
        if result.returncode != 0 or not report.is_file():
            raise SystemExit("Long-task E2E failed or produced no report")
        cases = list(ET.parse(report).getroot().iter("testcase"))
        if not cases or any(
            case.find(tag) is not None
            for case in cases
            for tag in ("skipped", "failure", "error")
        ):
            raise SystemExit(
                "Every long-task E2E case must execute and pass; skips are not acceptance"
            )
        print(
            f"Long-task extension gate: {len(cases)} cases passed; exact core artifact verified; PostgreSQL executed."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
