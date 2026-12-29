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
    for env_name, key in (
        ("EPUB_TITLE", "title"),
        ("EPUB_URL", "url"),
        ("EPUB_FILENAME", "filename"),
        ("EPUB_SIZE", "size"),
    ):
        if os.environ.get(env_name):
            state[key] = int(os.environ[env_name]) if key == "size" else os.environ[env_name]

    last_error = ""
    for attempt in range(3):
        directory = run_gh([f"repos/{repo}/contents/web/status/{token}?ref=main"])
        sequence = 1
        if directory.returncode == 0:
            try:
                files = json.loads(directory.stdout)
                numbers = [
                    int(item["name"][:3])
                    for item in files
                    if re.fullmatch(r"\d{3}\.json", item.get("name", ""))
                ]
                sequence = max(numbers, default=0) + 1
            except Exception:
                sequence = 1
        state["seq"] = sequence
        path = f"web/status/{token}/{sequence:03d}.json"
        endpoint = f"repos/{repo}/contents/{path}"
        encoded = base64.b64encode(
            (json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        ).decode("ascii")
        body = {
            "message": f"Update progress for {token}",
            "content": encoded,
            "branch": "main",
        }
        result = run_gh(
            ["--method", "PUT", endpoint, "--input", "-"],
            json.dumps(body),
        )
        if result.returncode == 0:
            # GitHub Pages is deployed once by the workflow after the EPUB and
            # download list are ready.  Deploying for every progress file made
            # the page runs cancel each other and could leave the page at 10%.
            return
        last_error = result.stderr.strip()
        time.sleep(1 + attempt)
    raise RuntimeError(f"无法更新任务进度：{last_error}")


if __name__ == "__main__":
    main()
