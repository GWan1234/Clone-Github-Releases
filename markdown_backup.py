#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用 Markdown 文档站爬虫。配置由 websites.yml 提供，不绑定本机路径。

支持：Markdown 普通/图片/引用链接、内嵌 HTML href/src、Docsify #/ 路由；
同域限制、相对路径解析、无扩展名链接补 .md、失败重试、下载报告。
"""
from __future__ import annotations
import argparse
import html
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
import yaml

MD_LINK = re.compile(r"!?\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))", re.M)
REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(?:<([^>]+)>|(\S+))", re.M)
AUTO_LINK = re.compile(r"https?://[^\s<>\"')]+", re.I)

class HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        for key in ("href", "src", "data-src"):
            if attrs.get(key):
                self.links.append(attrs[key].strip())
    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

def extract_links(text: str) -> list[str]:
    found = []
    for m in MD_LINK.finditer(text): found.append(m.group(1) or m.group(2) or "")
    for m in REF_LINK.finditer(text): found.append(m.group(1) or m.group(2) or "")
    parser = HTMLLinks()
    try:
        parser.feed(text)
        found.extend(parser.links)
    except Exception:
        pass
    found.extend(AUTO_LINK.findall(text))
    result, seen = [], set()
    for item in found:
        item = html.unescape(item.strip().strip("<>")).rstrip(".,;)")
        if item and item not in seen:
            seen.add(item); result.append(item)
    return result

def normalize_url(raw: str, current_url: str, allowed_hosts: set[str]) -> str | None:
    raw = html.unescape(raw.strip()).strip("<>")
    if not raw: return None
    # Docsify hash 路由：#/zh_cn/topic 或 /#/zh_cn/topic -> /zh_cn/topic.md
    if raw.startswith("/#/"): raw = "/" + raw[3:]
    elif raw.startswith("#/"): raw = "/" + raw[2:]
    # 原站点脚本中的 Docsify 特殊目录：这两类相对链接按站点根目录解析。
    elif raw.startswith(("zh_cn/", "navbar/")): raw = "/" + raw
    elif raw.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    joined = urllib.parse.urljoin(current_url, raw)
    p = urllib.parse.urlsplit(joined)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or host not in allowed_hosts: return None
    path = urllib.parse.unquote(p.path or "/")
    if not path or path.endswith("/"): path += "README.md"
    suffix = PurePosixPath(path).suffix.lower()
    if suffix and suffix not in (".md", ".markdown"): return None
    if not suffix: path += ".md"
    normalized = "/" + str(PurePosixPath(path.lstrip("/")))
    if ".." in PurePosixPath(normalized).parts: return None
    # 不把 query/hash 状态写成重复文件
    return urllib.parse.urlunsplit((p.scheme, p.netloc, normalized, "", ""))

def output_path(url: str, root: Path, allowed_hosts: set[str]) -> Path:
    p = urllib.parse.urlsplit(url)
    if (p.hostname or "").lower() not in allowed_hosts:
        raise ValueError("host not allowed")
    rel = urllib.parse.unquote(p.path).lstrip("/") or "README.md"
    relp = PurePosixPath(rel)
    if relp.suffix.lower() not in (".md", ".markdown"):
        relp = relp.with_name(relp.name + ".md")
    if ".." in relp.parts: raise ValueError("path traversal blocked")
    target = root.joinpath(*relp.parts)
    resolved_root, resolved_target = root.resolve(), target.resolve()
    if resolved_root not in resolved_target.parents: raise ValueError("output path escaped root")
    return target

def fetch(url: str, timeout: int, retries: int, user_agent: str):
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent,
        "Accept": "text/markdown,text/plain,text/*;q=0.9,*/*;q=0.5"
    })
    error = "unknown error"
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                data = response.read()
                ctype = response.headers.get("Content-Type", "").lower()
                sample = data[:2048].lstrip().lower()
                if response.status != 200: error = f"HTTP {response.status}"
                elif not data: error = "empty response"
                elif "text/html" in ctype or b"<html" in sample or b"<!doctype html" in sample:
                    error = "server returned HTML, not Markdown"
                else:
                    return data, ""
        except urllib.error.HTTPError as exc: error = f"HTTP {exc.code}"
        except Exception as exc: error = f"{type(exc).__name__}: {exc}"
        if attempt < retries: time.sleep(min(2 ** (attempt - 1), 8))
    return None, error

def read_config(config_file: Path, site_id: str) -> dict:
    cfg = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
    for site in cfg.get("websites", []):
        if site.get("id") == site_id:
            if not site.get("enabled", True): raise ValueError(f"site disabled: {site_id}")
            v3 = site.get("v3") or {}
            if not v3.get("enabled", False): raise ValueError(f"v3 disabled for: {site_id}")
            return v3
    raise ValueError(f"site id not found: {site_id}")

def main() -> int:
    ap = argparse.ArgumentParser(description="Generic Markdown website backup")
    ap.add_argument("--config", default="websites.yml")
    ap.add_argument("--site", required=True, help="site id in websites.yml")
    ap.add_argument("--base-url")
    ap.add_argument("--output")
    ap.add_argument("--max-pages", type=int)
    ap.add_argument("--delay", type=float)
    ap.add_argument("--timeout", type=int)
    ap.add_argument("--retries", type=int)
    args = ap.parse_args()
    try:
        cfg = read_config(Path(args.config), args.site)
        base = (args.base_url or cfg["base_url"]).strip()
        if not base.endswith("/"): base += "/"
        out = Path(args.output or cfg["export_dir"])
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr); return 2

    max_pages = args.max_pages or int(cfg.get("max_pages", 2000))
    delay = args.delay if args.delay is not None else float(cfg.get("request_delay", 0.35))
    timeout = args.timeout or int(cfg.get("request_timeout", 30))
    retries = args.retries or int(cfg.get("max_retries", 3))
    ua = cfg.get("user_agent", "Mozilla/5.0 (compatible; MarkdownBackup/1.0)")
    host = (urllib.parse.urlsplit(base).hostname or "").lower()
    if not host or urllib.parse.urlsplit(base).scheme not in ("http", "https"):
        print(f"Invalid base URL: {base}", file=sys.stderr); return 2
    allowed = {host} | {str(x).lower() for x in cfg.get("allowed_hosts", [])}
    seeds = cfg.get("seed_files", ["README.md", "_sidebar.md"])
    out.mkdir(parents=True, exist_ok=True)

    queue, queued, visited = deque(), set(), set()
    success, failed, existing = [], [], []
    def enqueue(url):
        if url and url not in queued and url not in visited:
            queued.add(url); queue.append(url)
    for seed in seeds: enqueue(normalize_url(str(seed), base, allowed))
    if not queue:
        print("No valid seed Markdown files.", file=sys.stderr); return 2

    start = time.time()
    print(f"Site: {args.site}\nBase: {base}\nOutput: {out}\nSeeds: {seeds}", flush=True)
    while queue and len(visited) < max_pages:
        url = queue.popleft(); queued.discard(url)
        if url in visited: continue
        visited.add(url)
        try: target = output_path(url, out, allowed)
        except Exception as exc:
            failed.append(f"{url}\tpath error: {exc}"); continue

        if target.is_file() and target.stat().st_size:
            try:
                content = target.read_text(encoding="utf-8-sig")
                existing.append(url)
                print(f"[EXISTS] {url}", flush=True)
            except Exception:
                data, err = fetch(url, timeout, retries, ua)
                if data is None: failed.append(f"{url}\t{err}"); continue
                target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(data)
                content = data.decode("utf-8", errors="replace"); success.append(url)
        else:
            print(f"[GET] {url}", flush=True)
            data, err = fetch(url, timeout, retries, ua)
            if data is None:
                failed.append(f"{url}\t{err}"); print(f"  [FAILED] {err}", flush=True)
                time.sleep(delay); continue
            target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(data)
            content = data.decode("utf-8", errors="replace"); success.append(url)
            print(f"  [OK] {target}", flush=True)

        for link in extract_links(content): enqueue(normalize_url(link, url, allowed))
        if delay > 0: time.sleep(delay)

    remaining = list(queue)
    elapsed = time.time() - start
    (out / "markdown-download-success.txt").write_text("\n".join(success) + ("\n" if success else ""), encoding="utf-8")
    (out / "markdown-download-failed.txt").write_text("\n".join(failed) + ("\n" if failed else ""), encoding="utf-8")
    (out / "markdown-download-existing.txt").write_text("\n".join(existing) + ("\n" if existing else ""), encoding="utf-8")
    summary = [f"site: {args.site}", f"base_url: {base}", f"visited: {len(visited)}",
               f"download_success: {len(success)}", f"already_existing: {len(existing)}",
               f"failed: {len(failed)}", f"queue_remaining: {len(remaining)}",
               f"max_pages: {max_pages}", f"elapsed_seconds: {elapsed:.2f}"]
    (out / "markdown-download-summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    if remaining:
        (out / "markdown-download-queue-remaining.txt").write_text("\n".join(remaining) + "\n", encoding="utf-8")
    print("\n".join(summary), flush=True)
    # 失败或触及页数上限且仍有队列时返回非零，防止把不完整备份当成功发布。
    return 1 if failed or remaining else 0

if __name__ == "__main__":
    raise SystemExit(main())
