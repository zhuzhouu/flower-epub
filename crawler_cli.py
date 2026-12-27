#!/usr/bin/env python3
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import crawler_core as core


def main():
    raw = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BOOK_URL", "")
    if not raw:
        body = os.environ.get("ISSUE_BODY", "")
        m = re.search(r"https?://[^\s<>]+", body)
        raw = m.group(0) if m else ""
    book = core.parse_book_url(raw)
    job_id = uuid.uuid4().hex[:12]
    core.jobs[job_id] = {
        "id": job_id, "url": raw, "status": "queued", "message": "已排队",
        "done": 0, "total": 0, "failed": 0,
    }
    core.update(job_id, status="running")
    asyncio.run(core.crawl(book, job_id))
    job = core.snapshot(job_id)
    if job.get("status") != "done" or not job.get("file"):
        raise RuntimeError(job.get("error") or "EPUB 没有生成")
    source = core.BOOKS / job["file"]
    out_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "dist")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / source.name
    shutil.copy2(source, target)
    print(json.dumps(job, ensure_ascii=False, indent=2))
    print(f"EPUB={target}")


if __name__ == "__main__":
    main()
