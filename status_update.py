#!/usr/bin/env python3
import base64
import json
import os
import re
import subprocess
import sys
import time


def run_gh(args, payload=None):
    return subprocess.run(
        ["gh", "api", *args],
        input=payload,
        text=True,
        capture_output=True,
        env=os.environ,
    )


def main():
    token, status, percent, stage, message = sys.argv[1:6]
    if not re.fullmatch(r"FLOWER-[A-Za-z0-9-]+", token):
        raise ValueError("任务编号格式不正确")
    repo = os.environ["GITHUB_REPOSITORY"]
    path = f"status/{token}.json"
    endpoint = f"repos/{repo}/contents/{path}"

    state = {
        "token": token,
        "status": status,
        "failed": status == "failed",
        "done": status == "done",
        "percent": int(percent),
        "stage": stage,
        "message": message,
        "updatedAt": int(time.time() * 1000),
    }
    for env_name, key in (("EPUB_TITLE", "title"), ("EPUB_URL", "url"), ("EPUB_SIZE", "size")):
        if os.environ.get(env_name):
            state[key] = int(os.environ[env_name]) if key == "size" else os.environ[env_name]

    sha_result = run_gh([f"{endpoint}?ref=downloads", "--jq", ".sha"])
    sha = sha_result.stdout.strip() if sha_result.returncode == 0 else ""
    encoded = base64.b64encode(
        (json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    ).decode("ascii")

    last_error = ""
    for attempt in range(3):
        body = {
            "message": f"Update progress for {token}",
            "content": encoded,
            "branch": "downloads",
        }
        if sha:
            body["sha"] = sha
        result = run_gh(
            ["--method", "PUT", endpoint, "--input", "-"],
            json.dumps(body),
        )
        if result.returncode == 0:
            return
        last_error = result.stderr.strip()
        time.sleep(1 + attempt)
        sha_result = run_gh([f"{endpoint}?ref=downloads", "--jq", ".sha"])
        sha = sha_result.stdout.strip() if sha_result.returncode == 0 else ""
    raise RuntimeError(f"无法更新任务进度：{last_error}")


if __name__ == "__main__":
    main()
