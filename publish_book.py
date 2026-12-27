#!/usr/bin/env python3
import base64
import json
import os
import subprocess
import sys
from pathlib import Path


def gh(args, payload=None):
    return subprocess.run(
        ["gh", "api", *args],
        input=payload,
        text=True,
        capture_output=True,
        env=os.environ,
    )


def main():
    source = Path(sys.argv[1])
    target = sys.argv[2]
    repo = os.environ["GITHUB_REPOSITORY"]
    endpoint = f"repos/{repo}/contents/{target}"

    payload = {
        "message": "Publish EPUB download file",
        "content": base64.b64encode(source.read_bytes()).decode("ascii"),
        "branch": "main",
    }
    existing = gh([f"{endpoint}?ref=main", "--jq", ".sha"])
    if existing.returncode == 0 and existing.stdout.strip():
        payload["sha"] = existing.stdout.strip()

    result = gh(
        ["--method", "PUT", endpoint, "--input", "-"],
        json.dumps(payload),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "无法发布 EPUB 文件")


if __name__ == "__main__":
    main()
