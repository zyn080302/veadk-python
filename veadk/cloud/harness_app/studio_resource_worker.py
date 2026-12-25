"""Isolated resource download helper; never runs Skill scripts."""

import contextlib
import json
import logging
import os
import sys
from pathlib import Path


def main():
    logging.disable(logging.CRITICAL)
    try:
        from google.adk.skills import load_skill_from_dir
        from veadk.cloud.harness_app.studio_resources import RemoteSkill
        from veadk.skills.materializer import materialize_remote_skill
        from veadk.skills.skill import Skill

        data = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("Resource request exceeds limit")
        rows = json.loads(data)
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError("Invalid resources")
        results = []
        baseline = dict(os.environ)
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            for index, row in enumerate(rows):
                resource = RemoteSkill.model_validate(row)
                environment = {
                    k: v.get_secret_value() for k, v in resource.environment.items()
                }
                os.environ.clear()
                os.environ.update(baseline)
                os.environ.update(environment)
                skill = Skill(
                    name=resource.name or resource.slug.rsplit("/", 1)[-1],
                    description=resource.description,
                    path=resource.path or resource.slug,
                    skill_space_id=resource.space_id or None,
                    id=resource.skill_id or None,
                    slug=resource.slug or None,
                    source_type="findskill"
                    if resource.source == "find_skill"
                    else "skillspace",
                    bucket_name=resource.bucket_name or None,
                    version_id=resource.version or None,
                )
                credentials = tuple(
                    environment.get(k, "")
                    for k in (
                        "VOLCENGINE_ACCESS_KEY",
                        "VOLCENGINE_SECRET_KEY",
                        "VOLCENGINE_SESSION_TOKEN",
                    )
                )
                directory = materialize_remote_skill(
                    skill,
                    cache_dir=Path.cwd() / str(index),
                    credentials=credentials
                    if resource.source == "skill_space"
                    else None,
                    region=environment.get("AGENTKIT_TOOL_REGION"),
                )
                results.append(load_skill_from_dir(directory).model_dump(mode="json"))
        output = json.dumps(results)
        if len(output.encode()) > 8 * 1024 * 1024:
            raise ValueError("Resource output exceeds limit")
        sys.stdout.write(output)
    except Exception:
        # Fail closed without returning provider exceptions, URLs or credentials.
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
