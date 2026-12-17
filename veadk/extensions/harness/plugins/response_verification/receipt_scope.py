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

"""Conservative, deterministic reuse of explicitly identified historical artifacts.

This is a receipt scope check, not a general natural-language fact checker.
Unrecognized operations or ambiguous references retain current-run verification.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from veadk.extensions.harness.schemas import HarnessInvocationRef, ToolReceipt

# Bind operations to tool names, never to a model's claim of execution.
_OPERATIONS = {
    "write": {"save", "write", "create", "generate"},
    "upload": {"upload"},
    "deploy": {"deploy"},
    "verify": {"verify", "validate"},
}
_CLAIMS = {
    "write": re.compile(r"\b(?:saved|created|written|generated)\b|保存|生成", re.I),
    "upload": re.compile(r"\buploaded\b|上传", re.I),
    "deploy": re.compile(r"\bdeployed\b|部署", re.I),
    "verify": re.compile(r"\b(?:verified|validated)\b|验证", re.I),
}
_TARGET_KEYS = frozenset(
    {
        "filename",
        "file_name",
        "path",
        "file_path",
        "output_path",
        "artifact_id",
        "deployment_id",
    }
)
_RECALL = re.compile(
    r"\b(?:previous(?:ly)?|earlier|saved|last (?:result|file)|repeat|recall)\b"
    r"|\bwhat\b.*\bdid you\b|之前|此前|上次|上一轮|已保存|回顾|复述",
    re.I,
)
_NEW_REQUEST = re.compile(
    r"\b(?:save|write|create|generate|upload|deploy|verify|validate)\b"
    r"|重新|再次|再保存|另存|新建|请.{0,8}(?:保存|生成|上传|部署|验证)",
    re.I,
)
_FRESH_CLAIM = re.compile(
    r"\b(?:again|just now|this (?:turn|time)|newly|now|another)\b"
    r"|刚刚|本轮|重新|再次|新建",
    re.I,
)
# File names are compared exactly, including directories; a basename is not a path.
_FILE = re.compile(
    r"(?<![\w/.-])(?:[\w-]+://)?[\w./-]+\.[A-Za-z][\w-]*(?![\w/-]|\.[\w/.-])"
)


def receipt_metadata(name: str, args: Mapping, result: Mapping) -> dict:
    words = set(
        re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower())
    )
    operations = [op for op, names in _OPERATIONS.items() if names & words]
    targets = set()
    # Only explicit structured target fields; free-form summaries are not authority.
    for data in (result, args):
        for key in _TARGET_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip() and len(value) <= 1024:
                targets.add(value.strip())
        if targets:
            break
    return {
        "operation": operations[0] if len(operations) == 1 else "",
        "targets": sorted(targets),
    }


def belongs_to(receipt: ToolReceipt, context: HarnessInvocationRef) -> bool:
    return bool(
        context.app_name
        and context.user_id
        and context.session_id
        and receipt.metadata.get("app_name") == context.app_name
        and receipt.metadata.get("user_id") == context.user_id
        and receipt.session_id == context.session_id
    )


def historical_receipts(
    text: str,
    goal: str,
    receipts: list[ToolReceipt],
    *,
    run_id: str,
) -> list[ToolReceipt]:
    """Return evidence only for explicit retrospective, operation/target-bound claims.

    The latest attempt wins even when it failed or its outcome is unknown. Callers
    must supply receipts from one complete app/user/session identity in append order.
    """
    if not goal or not _RECALL.search(goal) or _FRESH_CLAIM.search(text):
        return []
    # Past-tense questions such as "what file did you save?" are retrospective.
    request = re.sub(
        r"\bdid you (?:save|write|create|upload|deploy|verify)\b", "", goal, flags=re.I
    )
    if _NEW_REQUEST.search(request):
        return []
    operations = {op for op, pattern in _CLAIMS.items() if pattern.search(text)}
    if not operations:
        return []
    # Unknown completion verbs cannot borrow a successful write receipt.
    if re.search(r"\b(?:completed|done)\b|完成", text, re.I):
        return []
    latest = {}
    for receipt in receipts:
        op = receipt.metadata.get("operation")
        targets = receipt.metadata.get("targets", [])
        if receipt.status != "success" and not targets:
            for key, previous in list(latest.items()):
                if previous.name == receipt.name:
                    latest[key] = receipt
        if isinstance(op, str) and isinstance(targets, list):
            for target in targets:
                if isinstance(target, str):
                    latest[(op, target)] = receipt
    mentioned = set(_FILE.findall(text))
    # Also support explicit non-file identifiers without guessing generic "it".
    for _, target in latest:
        if re.search(
            r"(?<![\w/.-])" + re.escape(target) + r"(?![\w/-]|\.[\w/.-])", text
        ):
            mentioned.add(target)
    if not mentioned:
        return []
    selected = []
    for op in operations:
        for target in mentioned:
            receipt = latest.get((op, target))
            if (
                receipt is None
                or receipt.status != "success"
                or receipt.run_id == run_id
            ):
                return []
            if receipt not in selected:
                selected.append(receipt)
    return selected


def latest_attempts(receipts: list[ToolReceipt]) -> list[ToolReceipt]:
    """Do not let an earlier success mask a later failure of the same operation."""
    seen = set()
    selected = []
    unresolved_failures = set()
    for receipt in reversed(receipts):
        targets = receipt.metadata.get("targets", [])
        op = receipt.metadata.get("operation", "")
        keys = (
            {(op, t) for t in targets if isinstance(t, str)}
            if isinstance(targets, list)
            else set()
        )
        if not keys:
            keys = {(receipt.name, "")}
            if receipt.status != "success":
                unresolved_failures.add(receipt.name)
        if not keys & seen and receipt.name not in unresolved_failures:
            selected.append(receipt)
        seen.update(keys)
    return list(reversed(selected))
