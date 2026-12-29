#!/usr/bin/env python3
import asyncio
import base64
import hashlib
import html
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.async_api import async_playwright


ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache"
BOOKS = ROOT / "books"
CACHE.mkdir(exist_ok=True)
BOOKS.mkdir(exist_ok=True)
PORT = 8765
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Mobile/15E148 Safari/604.1"
)
PLATFORM = 'Object.defineProperty(Navigator.prototype,"platform",{get:()=>"iPhone"});'
CATALOG_JS = """() => Array.from(document.querySelectorAll(
  'li.BCsectionTwo-top-chapter a')).map(a => ({
    text:(a.innerText||'').trim(),
    attrs:Object.fromEntries(Array.from(a.attributes).map(x=>[x.name,x.value])),
    parentAttrs:Object.fromEntries(Array.from((a.closest('li')||{attributes:[]}).attributes||[])
      .map(x=>[x.name,x.value]))
  }))"""
GENERIC_CATALOG_JS = """() => Array.from(document.querySelectorAll('a[href]')).map(
  a => ({href:a.href,text:(a.innerText||'').trim()})
)"""
NEXT_PAGE_JS = """() => {
  const a=Array.from(document.querySelectorAll('a[href]')).find(
    x=>/^(下一页|下一頁)$/.test((x.innerText||'').trim())
  );
  return a?a.href:'';
}"""
COVER_TITLE_JS = """() => {
  const sels=['h1.book label a.w','h1.book a','h1.book','.book-name','.book_name','.bookName'];
  for(const s of sels){
    const e=document.querySelector(s);
    const text=e?(e.innerText||e.textContent||'').trim():'';
    if(text)return text;
  }
  const meta=document.querySelector(
    'meta[property="og:novel:book_name"],meta[name="og:novel:book_name"],meta[property="og:title"]'
  );
  return meta?(meta.content||'').trim():'';
}"""
AUTHOR_JS = """() => {
  const metas=[
    'meta[property="og:novel:author"]','meta[name="og:novel:author"]',
    'meta[name="author"]','meta[property="book:author"]'
  ];
  for(const s of metas){
    const e=document.querySelector(s);
    const text=e?(e.content||'').trim():'';
    if(text)return text;
  }
  const sels=['.author a.b','.author a','.author','.book-author','.book_author','.bookAuthor','#author'];
  for(const s of sels){
    const e=document.querySelector(s);
    let text=e?(e.innerText||e.textContent||'').trim():'';
    text=text.replace(/^(?:作\\s*者|author)\\s*[:：]\\s*/i,'').trim();
    if(text)return text;
  }
  const body=document.body?(document.body.innerText||''):'';
  const m=body.match(/(?:作\\s*者|author)\\s*[:：]\\s*([^\\n\\r]+)/i);
  return m?m[1].trim():'';
}"""
CHAPTER_JS = """() => {
  const sels=['.RBGsectionThree-content','#chapterContent','#chaptercontent',
    '#content','.chapter-content','.chapter_content','.read-content','.content',
    '.novel-content','.novelcontent','#novelcontent','.article-content',
    '#BookText','#txtContent','article'];
  let box=null,used='';
  for(const s of sels){const e=document.querySelector(s);
    if(e){
      const length=(e.innerText||'').trim().length;
      if(!box||length>((box.innerText||'').trim().length)){box=e;used=s;}
      if(length>200)break;
    }}
  const target=box||document.body;
  const paragraphs=target?Array.from(target.querySelectorAll('p'))
    .map(p=>(p.innerText||'').trim()).filter(Boolean):[];
  const body=document.body?(document.body.innerText||''):'';
  return {title:document.title||'',url:location.href,selector:used,paragraphs,
    fallback:target?(target.innerText||''):'',
    headings:Array.from(document.querySelectorAll('h1,h2'))
      .map(h=>(h.innerText||'').trim()).filter(Boolean),
    busy:/正在解锁|请稍等\\s*\\d+\\s*秒|\\bUnlock\\b|正在加载|加载中|未加载完|Loading/i.test(body)};
}"""

jobs = {}
jobs_lock = threading.Lock()
work_queue = queue.Queue()


def update(job_id, **values):
    with jobs_lock:
        jobs[job_id].update(values)


def snapshot(job_id):
    with jobs_lock:
        job = dict(jobs[job_id])
    job.pop("path", None)
    return job


def parse_book_url(raw):
    value = raw.strip()
    if not re.match(r"(?i)^https?://", value):
        value = "https://" + value
    u = urlsplit(value)
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or "." not in host or host in ("localhost", "127.0.0.1"):
        raise ValueError("网址格式不对")
    segments = [unquote(x) for x in u.path.split("/") if x]
    for i in range(len(segments) - 1):
        if segments[i] == "book" and re.fullmatch(r"[A-Za-z0-9_-]+", segments[i + 1]):
            book_id = segments[i + 1]
            origin = f"{u.scheme}://{u.netloc}"
            base = f"{origin}/book/{book_id}/"
            return {"id": book_id, "origin": origin, "base": base, "catalog": base + "catalog/"}
    if len(segments) >= 2 and any(re.search(r"\d", part) for part in segments[-2:]):
        origin = f"{u.scheme}://{u.netloc}"
        path = u.path or "/"
        if not path.startswith("/"):
            path = "/" + path
        catalog = origin + path
        book_id = "-".join(segments[-2:])
        return {
            "id": book_id,
            "origin": origin,
            "base": catalog,
            "catalog": catalog,
            "generic": True,
        }
    raise ValueError("这个网址不是书籍页或目录页")


def route_id(url):
    m = re.search(r"/(\d+)\.html$", url)
    return int(m.group(1)) if m else 0


def decode_route(value, book_id, origin):
    value = value.strip()
    if len(value) < 12 or not re.fullmatch(r"[A-Za-z0-9+/=]+", value):
        return None
    try:
        decoded = base64.b64decode(value + "=" * ((4 - len(value) % 4) % 4)).decode("utf-8")
    except Exception:
        return None
    return origin + decoded if decoded.startswith(f"/book/{book_id}/") and decoded.endswith(".html") else None


async def goto(page, url, attempts=4):
    last = None
    for i in range(attempts):
        try:
            r = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if r and r.status >= 400:
                raise RuntimeError(f"HTTP {r.status}")
            return
        except Exception as e:
            last = e
            if i + 1 < attempts:
                await page.wait_for_timeout(1500 * (i + 1))
    raise RuntimeError(f"页面打不开：{url}（{last}）")


async def new_mobile_context(browser):
    c = await browser.new_context(
        user_agent=UA, viewport={"width": 390, "height": 844},
        is_mobile=True, has_touch=True, locale="zh-CN", timezone_id="Asia/Shanghai"
    )
    await c.add_init_script(PLATFORM)
    return c


def chapter_number_from_label(label):
    chapter_label = re.match(
        r"(?i)^chapter\s*(\d+)\b|^章节\s*(\d+)\b|^第\s*([0-9零〇一二三四五六七八九十百千万两]+)\s*[章节回卷]",
        label,
    )
    if chapter_label:
        return cn_number(chapter_label.group(1) or chapter_label.group(2) or chapter_label.group(3))
    plain_number = re.match(r"^(\d+)(?:\D|$)", label)
    return int(plain_number.group(1)) if plain_number else None


def items_to_chapters(items):
    if all(x["num"] is not None and x["num"] > 0 for x in items):
        groups = {}
        for item in items:
            groups.setdefault(item["num"], []).append(item)
        return [{"number": n, "candidates": groups[n]} for n in sorted(groups)]
    ordered = sorted(items, key=lambda x: x["id"])
    chapters, sequence = [], 1
    for item in ordered:
        if re.fullmatch(r"[-—–_=*·.．\s]+(?:上|中|下)?[-—–_=*·.．\s]*", item["label"]):
            sequence += 1
            continue
        chapters.append({"number": sequence, "candidates": [item]})
        sequence += 1
    return chapters


async def crawl_generic_catalog(browser, book, job_id):
    ctx = await new_mobile_context(browser)
    page = await ctx.new_page()
    try:
        await goto(page, book["catalog"])
        await page.wait_for_timeout(1800)
        cover_title = await page.evaluate(COVER_TITLE_JS)
        cover_author = await page.evaluate(AUTHOR_JS)
        title_raw = await page.title()
        rows = await page.evaluate(GENERIC_CATALOG_JS)
        base = urlsplit(book["catalog"])
        base_path = base.path.rstrip("/")
        pattern = re.compile(r"^" + re.escape(base_path) + r"/\d+\.html$")
        items, seen = [], set()
        for row in rows:
            href = row.get("href") or ""
            parsed = urlsplit(href)
            if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != base.netloc.lower():
                continue
            if not pattern.fullmatch(parsed.path):
                continue
            route = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            if route in seen:
                continue
            seen.add(route)
            label = re.sub(r"\s+", " ", row.get("text") or "").strip()
            items.append({
                "num": chapter_number_from_label(label),
                "id": route_id(route),
                "url": route,
                "label": label,
            })
        if not items:
            raise RuntimeError("目录页中没有找到章节链接")
        update(job_id, message=f"目录识别完成，共 {len(items)} 章")
        title = clean_book_title(cover_title) or clean_book_title(title_raw) or "未命名"
        author = clean_author_name(cover_author)
        return title, author, items_to_chapters(items)
    finally:
        await ctx.close()


async def crawl_catalog(browser, book, job_id):
    if book.get("generic"):
        return await crawl_generic_catalog(browser, book, job_id)
    ctx = await new_mobile_context(browser)
    page = await ctx.new_page()
    await goto(page, book["base"])
    await page.wait_for_timeout(1200)
    await page.evaluate("""() => {
      const b=document.getElementById('ageYesBtn');
      if(b)b.click();
      else { const a=Array.from(document.querySelectorAll('button,a'))
        .find(x=>(x.innerText||'').trim()==='同意'); if(a)a.click(); }
    }""")
    await page.wait_for_timeout(1200)
    cover_title = await page.evaluate(COVER_TITLE_JS)
    cover_author = await page.evaluate(AUTHOR_JS)
    await goto(page, book["catalog"])
    await page.wait_for_selector("li.BCsectionTwo-top-chapter a", timeout=25000)
    title_raw = await page.title()
    title = clean_book_title(cover_title) or clean_book_title(title_raw) or "未命名"
    hrefs = await page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a=>a.href)")
    pattern = re.compile(re.escape(book["catalog"]) + r"\d+\.html$")
    pages = [book["catalog"]] + sorted(set(x for x in hrefs if pattern.match(x)))
    items, seen = [], set()
    for pi, purl in enumerate(pages, 1):
        if pi > 1:
            await goto(page, purl)
            await page.wait_for_timeout(600)
        rows = await page.evaluate(CATALOG_JS)
        for row in rows:
            label = re.sub(r"\s+", " ", row.get("text") or "").strip()
            hidden_label = ""
            hidden_order = None
            for key, val in (row.get("parentAttrs") or {}).items():
                if key.startswith("data-") and re.fullmatch(r"\d+", (val or "").strip()):
                    hidden_order = int(val.strip())
            num, route = None, None
            chapter_label = re.match(
                r"(?i)^chapter\s*(\d+)\b|^章节\s*(\d+)\b|^第\s*([0-9零〇一二三四五六七八九十百千万两]+)\s*[章节回卷]",
                label,
            )
            if chapter_label:
                num = cn_number(chapter_label.group(1) or chapter_label.group(2) or chapter_label.group(3))
            else:
                plain_number = re.match(r"^(\d+)(?:\D|$)", label)
                if plain_number:
                    num = int(plain_number.group(1))
            for key, val in row["attrs"].items():
                if key == "href":
                    continue
                decoded = decode_route(val, book["id"], book["origin"])
                if decoded:
                    route = decoded
                    continue
                if key.startswith("data-"):
                    clean = val.strip()
                    m = re.match(r"^(\d+)(?:\s+[A-Za-z0-9 .]+)?$", val)
                    if num is None and m:
                        num = int(m.group(1))
                    elif clean and not label:
                        label = clean
                    elif (
                        clean
                        and not m
                        and not hidden_label
                        and len(clean) <= 100
                        and re.search(r"[\u4e00-\u9fff]{2}", clean)
                    ):
                        hidden_label = re.sub(r"\s+", " ", clean).strip()
            if hidden_label and not chapter_title_remainder(label):
                label = hidden_label
            if route and route not in seen:
                seen.add(route)
                items.append({
                    "num": num,
                    "hidden_order": hidden_order,
                    "id": route_id(route),
                    "url": route,
                    "label": label,
                })
        update(job_id, message=f"正在读取目录第 {pi}/{len(pages)} 页…")
    await ctx.close()
    if not items:
        raise RuntimeError("目录中没有解析到章节")
    hidden_orders = [x.get("hidden_order") for x in items]
    if len(hidden_orders) == len(items) and None not in hidden_orders:
        ordered_values = sorted(hidden_orders)
        if ordered_values == list(range(len(items))):
            for item in items:
                item["num"] = item["hidden_order"] + 1
        elif ordered_values == list(range(1, len(items) + 1)):
            for item in items:
                item["num"] = item["hidden_order"]
    if all(x["num"] is not None and x["num"] > 0 for x in items):
        groups = {}
        for x in items:
            groups.setdefault(x["num"], []).append(x)
        chapters = [{"number": n, "candidates": groups[n]} for n in sorted(groups)]
    else:
        ordered = sorted(items, key=lambda x: x["id"])
        chapters, sequence = [], 1
        for x in ordered:
            if re.fullmatch(r"[-—–_=*·.．\s]+(?:上|中|下)?[-—–_=*·.．\s]*", x["label"]):
                sequence += 1
                continue
            chapters.append({"number": sequence, "candidates": [x]})
            sequence += 1
    return title, clean_author_name(cover_author), chapters


def clean_book_title(raw):
    title = re.sub(r"\s+", " ", raw or "").strip()
    title = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", title)
    if re.fullmatch(
        r"(?:小说章节目录|小说在线阅读|小说作品)(?:\s*[-_]\s*.*)?",
        title,
    ):
        return ""
    title = re.split(
        r"\s*[-_]\s*(?:小说完整章节目录|小说章节目录|小说在线阅读|小说作品).*$",
        title,
        maxsplit=1,
    )[0].strip()
    if title in {"", "小说章节目录", "小说在线阅读", "小说作品", "小说"}:
        return ""
    return title


def clean_author_name(raw):
    author = re.sub(r"\s+", " ", raw or "").strip()
    author = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", author)
    author = re.sub(r"^(?:作\s*者|author)\s*[:：]\s*", "", author, flags=re.I).strip()
    if author in {"", "未知", "未知作者", "佚名", "anonymous", "unknown"}:
        return ""
    return author[:80]


def valid_title(ref, title, headings):
    number = ref.get("number", ref.get("num"))
    if re.match(r"^\d+(?:_|\s)", title) or title.startswith("小说章节在线阅读"):
        return True
    label = (ref.get("label") or "").strip()
    if label and title.startswith(label):
        return True
    if label and any(label in h or h in label for h in headings):
        return True
    return number is not None and any(h == str(number) for h in headings)


def extract_paragraphs(data):
    ignored = (
        "本章尚未读完", "请点击下一页", "正在解锁", "请稍等", "Loading",
        "未加载完", "尝试更换", "退出阅读模式", "关闭广告屏蔽", "移动流量", "多多收藏",
        "内容未完", "下一页继续阅读",
    )
    def clean(items):
        out = []
        for x in items:
            x = re.sub(r"\s+", " ", x).strip()
            if x and not any(k in x for k in ignored):
                out.append(x)
        return out
    paras = clean(data.get("paragraphs", []))
    if not paras or sum(map(len, paras)) < 200:
        fallback = clean(data.get("fallback", "").splitlines())
        if fallback and sum(map(len, fallback)) > sum(map(len, paras)):
            paras = fallback
    return paras


async def wait_page_paragraphs(page, ref):
    for attempt in range(25):
        await page.wait_for_timeout(1500 if attempt else 2000)
        data = await page.evaluate(CHAPTER_JS)
        raw = sum(len(x) for x in data.get("paragraphs", []))
        fallback = len((data.get("fallback") or "").strip())
        substantial = raw >= 900 or fallback >= 900
        settled = attempt >= 8 and max(raw, fallback) >= 150
        has_container = bool(data.get("selector"))
        short_ready = has_container and attempt >= 1
        if not data.get("busy") and (substantial or settled or short_ready):
            if not valid_title(ref, data.get("title", ""), data.get("headings", [])) and not has_container:
                raise RuntimeError("候选页标题不正确")
            paras = extract_paragraphs(data)
            text_length = sum(map(len, paras))
            if text_length >= 150 or (has_container and text_length >= 2):
                return paras
    raise RuntimeError("正文没有加载完整")


def continuation_key(url):
    parsed = urlsplit(url)
    path = parsed.path
    numbered = re.search(r"/(\d+)(?:_\d+)?\.html?$", path)
    if numbered:
        return f"{parsed.netloc}:{numbered.group(1)}"
    normalized = re.sub(
        r"(?:[_/-](?:page|p)?\d+)(\.(?:html?|php))$",
        r"\1",
        path,
        flags=re.I,
    )
    return f"{parsed.netloc}:{normalized}"


async def fetch_chapter(page, ref):
    collected = []
    visited = set()
    current = ref["url"]
    chapter_key = continuation_key(ref["url"])
    for _ in range(60):
        if not current or current in visited:
            break
        visited.add(current)
        await goto(page, current)
        collected.extend(await wait_page_paragraphs(page, ref))
        next_url = await page.evaluate(NEXT_PAGE_JS)
        if not next_url or next_url in visited or continuation_key(next_url) != chapter_key:
            break
        current = next_url
    if not collected:
        raise RuntimeError("正文没有加载完整")
    return collected


def cn_number(raw):
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    if raw == "一十":
        return 11
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    total = current = 0
    for ch in raw:
        if ch in digits:
            current = digits[ch]
        elif ch in "十百千万":
            unit = {"十": 10, "百": 100, "千": 1000, "万": 10000}[ch]
            total = (total + (current or 1)) * unit if unit == 10000 else total + (current or 1) * unit
            current = 0
        else:
            return None
    return total + current


def chapter_title_remainder(raw):
    title = re.sub(r"\s+", " ", raw or "").strip()
    title = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", title)
    title = re.sub(r"\(\s*\d+\s*/\s*\d+\s*\)\s*$", "", title).strip()
    title = re.sub(
        r"^(?:第\s*[0-9零〇一二三四五六七八九十百千万两]+\s*[章节回卷]"
        r"|章节\s*\d+|chapter\s*\d+)\s*[：:、.．·—\-]?\s*",
        "",
        title,
        flags=re.I,
    )
    title = re.sub(r"^\d+\s*[、.．:：)\]）\-—]\s*", "", title).strip()
    return "" if title in {"正文", "章节", "未命名", "无标题"} else title


def first_sentence_title(paragraphs):
    for paragraph in paragraphs:
        text = re.sub(r"\s+", " ", paragraph or "").strip()
        if len(text) < 2:
            continue
        match = re.search(r"^.*?[。！？!?](?:[”’」』》）】])?", text)
        sentence = match.group(0).strip() if match else text
        if len(sentence) > 52:
            sentence = sentence[:52].rstrip() + "…"
        return sentence
    return ""


def fallback_chapter_label(part):
    number = part.get("number")
    remainder = chapter_title_remainder(part.get("title", ""))
    if remainder:
        return f"第 {number} 章 · {remainder}"
    sentence = first_sentence_title(part.get("paragraphs", []))
    if sentence:
        return f"第 {number} 章 · {sentence}"
    return f"第 {number} 章"


def reflow(parts):
    pat = re.compile(r"^第([0-9零〇一二三四五六七八九十百千万两]+)章(?:\s*[：:、.．·—\- ]\s*(.*))?$")
    out, front, current, last, markers = [], [], None, 0, 0
    for part in parts:
        for para in part["paragraphs"]:
            m = pat.match(para.strip())
            num = cn_number(m.group(1)) if m else None
            valid = num is not None and ((last == 0 and num in (0, 1)) or num == last + 1)
            if not valid:
                (current["paragraphs"] if current else front).append(para)
                continue
            if current:
                out.append(current)
            if markers == 0 and front:
                out.append({"number": 0, "label": "作品信息", "paragraphs": list(front)})
                front.clear()
            label = f"第 {num} 章"
            if m and m.group(2) and m.group(2).strip():
                label += " · " + m.group(2).strip()
            current = {"number": num, "label": label, "paragraphs": []}
            last, markers = num, markers + 1
    if current:
        out.append(current)
    if markers >= 2:
        return out
    return [
        {
            "number": x["number"],
            "label": fallback_chapter_label(x),
            "paragraphs": x["paragraphs"],
        }
        for x in parts
    ]


def build_epub(title, chapters, author=""):
    display_name = f"{title} By {author}" if author else title
    safe = re.sub(r'[\\/:*?"<>|]+', "_", display_name).strip(" ._") or "novel"
    safe = re.sub(r"\s+", " ", safe)
    out = BOOKS / f"{safe}.epub"
    html_parts = []
    for c in chapters:
        heading = html.escape(c["label"])
        html_parts.append(f"<h1>{heading}</h1>")
        for p in c["paragraphs"]:
            html_parts.append(f"<p>{html.escape(p)}</p>")
    css = """
html, body {
  margin: 0;
  padding: 0;
  background: transparent;
  color: inherit;
}
body {
  font-family: serif;
  line-height: 1.85;
  padding: 0.25em 0.35em;
}
h1, h2 {
  font-family: sans-serif;
  text-align: center;
  color: inherit;
  page-break-before: auto !important;
  break-before: auto !important;
  page-break-after: avoid;
  margin: 0.15em 0 1.1em !important;
  line-height: 1.45 !important;
  font-size: 1.55em !important;
}
p {
  text-indent: 2em;
  margin: 0 0 0.85em;
  color: inherit;
  widows: 2;
  orphans: 2;
}
"""
    doc = f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style></head><body>" + "\n".join(html_parts) + "</body></html>"
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "book.html"
        css_path = Path(td) / "novel.css"
        src.write_text(doc, encoding="utf-8")
        css_path.write_text(css, encoding="utf-8")
        args = [
            shutil.which("pandoc") or "pandoc", str(src), "--from=html", "--to=epub3",
            "--metadata", f"title={title}", "--metadata", "lang=zh-CN",
            "--css", str(css_path),
            "--toc", "--split-level=1", "-o", str(out),
        ]
        if author:
            args[8:8] = ["--metadata", f"author={author}"]
        subprocess.run(args, check=True)
    return out


async def crawl(book, job_id):
    async with async_playwright() as p:
        launch_options = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        channel = os.environ.get("PLAYWRIGHT_CHANNEL", "").strip()
        if channel:
            # GitHub's Ubuntu runner already ships Google Chrome.  Using it
            # avoids downloading another browser on every single book task.
            launch_options["channel"] = channel
        browser = await p.chromium.launch(**launch_options)
        try:
            title, author, catalog = await crawl_catalog(browser, book, job_id)
            update(job_id, title=title, author=author, total=len(catalog), message=f"目录完成，共 {len(catalog)} 章")
            key = hashlib.sha1((book["origin"] + book["id"]).encode()).hexdigest()[:16]
            cdir = CACHE / key
            cdir.mkdir(exist_ok=True)
            sem = asyncio.Semaphore(6)
            parts = []
            completed = 0
            failed = {}
            errors = {}
            lock = asyncio.Lock()

            async def load_entry(entry):
                path = cdir / f"{entry['number']:04d}.json"
                data = None
                if path.exists():
                    try:
                        old = json.loads(path.read_text("utf-8"))
                        if old.get("url") in {x["url"] for x in entry["candidates"]}:
                            data = old
                            data.setdefault("title", entry["candidates"][0].get("label", ""))
                    except Exception:
                        pass
                if data is not None:
                    return data

                ctx = await new_mobile_context(browser)
                page = await ctx.new_page()
                reasons = []
                try:
                    for ref in entry["candidates"]:
                        try:
                            paras = await fetch_chapter(page, ref)
                            data = {
                                "number": entry["number"],
                                "url": ref["url"],
                                "title": ref.get("label", ""),
                                "paragraphs": paras,
                            }
                            path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
                            break
                        except Exception as exc:
                            reasons.append(str(exc))
                finally:
                    await ctx.close()
                if data is None:
                    errors[entry["number"]] = " / ".join(reasons[-3:]) or "没有可用章节链接"
                return data

            async def one(entry):
                nonlocal completed
                async with sem:
                    data = await load_entry(entry)
                    if data is None:
                        async with lock:
                            failed[entry["number"]] = entry
                        return
                    async with lock:
                        parts.append(data)
                        completed += 1
                        done_now = completed
                        update(job_id, done=done_now, failed=len(failed),
                               message=f"已完成 {done_now}/{len(catalog)} 章")
            await asyncio.gather(*(one(x) for x in catalog))

            # Some sources briefly reject several simultaneous requests. Retry only
            # those chapters one at a time with a fresh mobile context.
            for retry_round in range(1, 3):
                if not failed:
                    break
                pending = list(failed.values())
                update(job_id, message=f"有 {len(pending)} 章未完成，正在进行第 {retry_round} 轮慢速补抓…")
                for entry in pending:
                    await asyncio.sleep(1.5)
                    data = await load_entry(entry)
                    if data is None:
                        continue
                    async with lock:
                        failed.pop(entry["number"], None)
                        errors.pop(entry["number"], None)
                        parts.append(data)
                        completed += 1
                        done_now = completed
                        update(job_id, done=done_now, failed=len(failed),
                               message=f"补抓成功，已完成 {done_now}/{len(catalog)} 章")

            if failed or len(parts) != len(catalog):
                detail = "；".join(
                    f"第 {number} 章：{errors.get(number, '未知原因')}"
                    for number in sorted(failed)
                )
                print(f"抓取失败明细：{detail}", flush=True)
                raise RuntimeError(
                    f"仍有 {len(catalog)-len(parts)} 章没有成功（{detail}），请重新点击开始补抓"
                )
            parts.sort(key=lambda x: x["number"])
            chapters = reflow(parts)
            update(job_id, message=f"正在按原文真实章节排版（{len(parts)}页 → {sum(1 for x in chapters if x['number']>0)}章）…")
            out = await asyncio.to_thread(build_epub, title, chapters, author)
            true_count = sum(1 for x in chapters if x["number"] > 0)
            update(job_id, status="done", title=title, author=author, file=out.name, chapters=true_count,
                   message=f"完成：{true_count} 章，已生成 EPUB")
        finally:
            await browser.close()


def worker():
    while True:
        job_id, book = work_queue.get()
        update(job_id, status="running", message="正在打开封面和目录…")
        try:
            asyncio.run(crawl(book, job_id))
        except Exception as e:
            traceback.print_exc()
            update(job_id, status="error", message=str(e), error=str(e))
        finally:
            work_queue.task_done()


INDEX = r"""<!doctype html><html lang=zh-CN><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=theme-color content="#fff6f8"><title>🌸 整本 EPUB</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:#fff6f8;color:#263039;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;display:flex;justify-content:center}
main{width:min(92vw,620px);padding:54px 0 28px;text-align:center}.flower{font-size:66px}.title{font-size:30px;font-weight:800;margin:4px 0 8px}.sub{color:#747e86;font-size:15px;line-height:1.7}
.search{margin-top:34px;background:#fff;border:1px solid #ffe0e8;border-radius:22px;padding:8px;display:flex;box-shadow:0 5px 16px #d9aab52b}
input{flex:1;min-width:0;border:0;outline:0;background:transparent;padding:0 13px;font-size:16px;color:#263039}.pink{border:0;border-radius:16px;background:#e85378;color:#fff;font-weight:700;font-size:16px;padding:0 20px;min-height:48px}
#start{width:100%;height:60px;border-radius:23px;margin-top:18px;font-size:18px}.card{margin-top:22px;background:#fff;border:1px solid #ffe0e8;border-radius:20px;padding:18px 16px;box-shadow:0 3px 12px #d9aab522}
#status{font-size:16px;line-height:1.6}.progressText{color:#e33e67;font-weight:800;margin-top:10px}.bar{height:12px;background:#ffd6df;border-radius:8px;overflow:hidden;margin-top:12px}.fill{height:100%;width:0;background:#e83d6b;transition:width .3s}
#download{display:none;margin-top:18px;text-decoration:none;background:#e85378;color:white;font-weight:800;padding:17px;border-radius:20px}
.foot{color:#968b86;font-size:12px;margin-top:34px}.tip{font-size:13px;color:#8b777d;margin-top:12px;line-height:1.6}
</style></head><body><main><div class=flower>🌸</div><div class=title>🌸 整本 EPUB</div>
<div class=sub>把整本小说，轻轻收进你的口袋阅读器</div>
<div class=search><input id=url placeholder="把小说目录链接贴在这里…"><button id=paste class=pink>粘贴</button></div>
<button id=start class=pink>开始制作整本 EPUB ✨</button>
<div class=card><div id=status>🌸 等待投喂小说链接</div><div class=progressText id=pt>进度 0 / 0 章</div><div class=bar><div class=fill id=fill></div></div><a id=download>下载 EPUB 到 iPhone</a></div>
<div class=tip>可以关闭这个网页或锁屏，电脑会继续制作；回来时进度仍会显示。</div><div class=foot>蓝海搜书 · 多来源 · 原文真实章节 · KOReader / 图书</div></main>
<script>
const $=id=>document.getElementById(id);let timer=null,current=null;
$('paste').onclick=async()=>{try{$('url').value=(await navigator.clipboard.readText()).trim()}catch(e){$('url').focus()}};
function show(j){$('status').textContent=j.message||j.status;$('pt').textContent=`进度 ${j.done||0} / ${j.total||0} 章`+(j.failed?` · 待补抓 ${j.failed} 章`:'');$('fill').style.width=(j.status==='done'?100:Math.min(90,(j.total?j.done/j.total*90:0)))+'%';if(j.status==='done'){$('download').style.display='block';$('download').href='/download/'+j.id;$('download').download=j.file;$('start').textContent='刷新 / 重新抓取 EPUB';}if(j.status==='error'){$('status').textContent='失败：'+j.error}}
async function poll(){if(!current)return;let r=await fetch('/api/jobs/'+current);let j=await r.json();show(j);if(j.status==='running'||j.status==='queued')timer=setTimeout(poll,1000)}
$('start').onclick=async()=>{let url=$('url').value.trim();if(!url)return;$('download').style.display='none';if(current&&!$('start').textContent.startsWith('刷新')){};$('status').textContent='正在提交…';$('pt').textContent='进度 0 / 0 章';$('fill').style.width='0%';$('start').disabled=true;let r=await fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});let j=await r.json();$('start').disabled=false;if(!r.ok){$('status').textContent='失败：'+(j.error||'无法启动');return}current=j.id;localStorage.lastJob=current;show(j);clearTimeout(timer);timer=setTimeout(poll,700)};
if(localStorage.lastJob){current=localStorage.lastJob;poll()}
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(time.strftime("%H:%M:%S"), self.address_string(), fmt % args)
    def send_bytes(self, data, ctype, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            return self.send_bytes(INDEX.encode(), "text/html; charset=utf-8")
        if path.startswith("/api/jobs/"):
            jid = path.rsplit("/", 1)[-1]
            with jobs_lock:
                if jid not in jobs:
                    return self.send_bytes(b'{"error":"not found"}', "application/json", 404)
            return self.send_bytes(json.dumps(snapshot(jid), ensure_ascii=False).encode(), "application/json; charset=utf-8")
        if path.startswith("/download/"):
            jid = path.rsplit("/", 1)[-1]
            with jobs_lock:
                job = dict(jobs.get(jid, {}))
            name = job.get("file")
            f = BOOKS / name if name else None
            if not f or not f.is_file():
                return self.send_bytes(b"not found", "text/plain", 404)
            disposition = f"attachment; filename*=UTF-8''{quote(name)}"
            return self.send_bytes(f.read_bytes(), "application/epub+zip", 200, {"Content-Disposition": disposition})
        self.send_bytes(b"not found", "text/plain", 404)
    def do_POST(self):
        if urlsplit(self.path).path != "/api/start":
            return self.send_bytes(b"not found", "text/plain", 404)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n))
            book = parse_book_url(body.get("url", ""))
        except Exception as e:
            return self.send_bytes(json.dumps({"error": str(e)}, ensure_ascii=False).encode(), "application/json", 400)
        jid = uuid.uuid4().hex[:12]
        with jobs_lock:
            jobs[jid] = {"id": jid, "url": body["url"], "status": "queued", "message": "已排队", "done": 0, "total": 0, "failed": 0}
        work_queue.put((jid, book))
        self.send_bytes(json.dumps(snapshot(jid), ensure_ascii=False).encode(), "application/json")


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    print(f"🌸 个人小说网站：http://0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
