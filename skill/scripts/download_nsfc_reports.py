#!/usr/bin/env python
import argparse
import json
import subprocess
import time
import urllib.parse
from pathlib import Path

import requests
from PIL import Image

try:
    import websocket
except ImportError:
    websocket = None


SEARCH_URL = "https://kd.nsfc.cn/finalSearchList?s={keyword}"
DETAIL_URL = "https://kd.nsfc.cn/finalDetails?id={id}"
INFO_API = "https://kd.nsfc.cn/api/baseQuery/conclusionProjectInfo/{id}"
REPORT_API = "https://kd.nsfc.cn/api/baseQuery/completeProjectReport"
CDP_JSON = "http://127.0.0.1:{port}/json"


def safe_name(text, max_len=90):
    text = "".join(ch if ch not in r'\/:*?"<>|' else "_" for ch in text)
    return text[:max_len].rstrip(" .")


def ensure_deps():
    missing = []
    if websocket is None:
        missing.append("websocket-client")
    try:
        import PIL  # noqa: F401
    except Exception:
        missing.append("pillow")
    if missing:
        raise SystemExit("Missing Python packages: " + ", ".join(missing) + ". Install with: python -m pip install " + " ".join(missing))


def chrome_path():
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return None


def cdp_tabs(port):
    try:
        return requests.get(CDP_JSON.format(port=port), timeout=2).json()
    except Exception:
        return []


def launch_browser(port, url, profile_dir):
    exe = chrome_path()
    if not exe:
        raise SystemExit("Chrome/Edge not found. Open Chrome with --remote-debugging-port or install Chrome/Edge.")
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        exe,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        url,
    ]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if cdp_tabs(port):
            return
        time.sleep(0.5)
    raise SystemExit("Browser launched but CDP did not become available.")


def connect_cdp(port, url=None):
    tabs = cdp_tabs(port)
    target = None
    for tab in tabs:
        if "kd.nsfc.cn" in tab.get("url", "") and tab.get("webSocketDebuggerUrl"):
            target = tab
            break
    if not target:
        for tab in tabs:
            if tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"):
                target = tab
                break
    if not target:
        raise SystemExit("No CDP page target found.")
    ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=60)
    seq = 0

    def call(method, params=None):
        nonlocal seq
        seq += 1
        ws.send(json.dumps({"id": seq, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == seq:
                return msg

    call("Runtime.enable")
    call("Page.enable")
    if url:
        call("Page.navigate", {"url": url})
    return ws, call


def eval_js(call, expression):
    res = call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
    result = res.get("result", {})
    if "exceptionDetails" in result:
        raise RuntimeError(result["exceptionDetails"])
    return result.get("result", {}).get("value")


def extract_projects(call, keyword, max_wait=35):
    quoted = urllib.parse.quote(keyword)
    eval_js(call, f"location.href = '{SEARCH_URL.format(keyword=quoted)}'")
    deadline = time.time() + max_wait
    expr = r"""
(() => {
  const out = [];
  const walk = (el) => {
    if (!el) return;
    const v = el.__vue__;
    if (v && Array.isArray(v.resultsData) && v.resultsData.length) {
      for (const e of v.resultsData) {
        out.push({
          id: e[0], title: e[1], ratify: e[2], type: e[3], unit: e[4],
          pi: e[5], budget: e[6], approve_year: e[7], keywords: e[8],
          has_report: String(e[13]) === 'true', code: e[14], end_year: e[15]
        });
      }
    }
    Array.from(el.children || []).forEach(walk);
  };
  walk(document.body);
  return out;
})()
"""
    last_text = ""
    while time.time() < deadline:
        projects = eval_js(call, expr) or []
        if projects:
            dedup = {}
            for project in projects:
                dedup[project["id"]] = project
            return list(dedup.values())
        last_text = eval_js(call, "document.body.innerText.slice(0,1000)") or ""
        time.sleep(1)
    raise SystemExit("No search results detected. Page text was:\n" + last_text)


def project_from_info_api(session, project_id):
    response = session.post(INFO_API.format(id=project_id), timeout=30)
    if response.status_code != 200:
        response = session.get(INFO_API.format(id=project_id), timeout=30)
    if response.status_code != 200:
        response.raise_for_status()
    payload = response.json()
    data = payload.get("data") or {}
    return {
        "id": project_id,
        "title": data.get("projectName") or project_id,
        "ratify": data.get("ratifyNo") or project_id[:8],
        "type": data.get("projectTypeName") or data.get("projectType") or "",
        "unit": data.get("dependUnit") or "",
        "pi": data.get("projectAdmin") or "",
        "budget": data.get("supportNum") or "",
        "approve_year": data.get("approveYear") or "",
        "keywords": data.get("projectKeywordC") or "",
        "has_report": bool(data.get("hasReport", True)),
        "code": data.get("code") or "",
        "end_year": data.get("conclusionYear") or "",
    }


def normalize_detail_id(value):
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme and parsed.netloc:
        query = urllib.parse.parse_qs(parsed.query)
        ids = query.get("id")
        if ids:
            return ids[0]
        raise SystemExit("Detail URL does not contain an id query parameter.")
    return value.strip()


def build_projects(args, session, call=None):
    projects = []
    if args.id:
        for project_id in args.id:
            projects.append(project_from_info_api(session, normalize_detail_id(project_id)))
    if args.url:
        for url in args.url:
            projects.append(project_from_info_api(session, normalize_detail_id(url)))
    if args.query:
        if call is None:
            raise SystemExit("Keyword search requires a browser CDP session.")
        projects.extend(extract_projects(call, args.query))
    dedup = {}
    for project in projects:
        dedup[project["id"]] = project
    return list(dedup.values())


def collect_report_urls(session, project, max_pages):
    urls = []
    for index in range(1, max_pages + 1):
        session.headers["Referer"] = f"https://kd.nsfc.cn/finalDetails?id={project['id']}"
        response = None
        for attempt in range(6):
            response = session.post(REPORT_API, data={"id": project["id"], "index": index}, timeout=30)
            if response.status_code != 503:
                break
            time.sleep(1.5 + attempt)
        if response.status_code != 200:
            break
        data = response.json()
        url = (data.get("data") or {}).get("url")
        if data.get("code") != 200 or not url:
            break
        full = "https://kd.nsfc.cn" + url if url.startswith("/") else url
        if full in urls:
            break
        urls.append(full)
        time.sleep(0.35)
    return urls


def download_pages(session, project, urls, output_dir):
    image_dir = output_dir / "images" / project["ratify"]
    image_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for idx, url in enumerate(urls, 1):
        path = image_dir / f"page_{idx:03d}.jpg"
        if not path.exists():
            response = None
            for attempt in range(8):
                response = session.get(url, timeout=30)
                if response.status_code in (200, 404):
                    break
                time.sleep(2 + attempt)
            if response.status_code == 404:
                print(f"stop missing image: {project['ratify']} page {idx}")
                break
            response.raise_for_status()
            path.write_bytes(response.content)
            time.sleep(0.5)
        with Image.open(path) as image:
            print(project["ratify"], idx, image.size)
        paths.append(path)
    return paths


def make_pdf(project, page_paths, output_dir):
    if not page_paths:
        return None
    images = [Image.open(path).convert("RGB") for path in page_paths]
    pdf = output_dir / f"{project['ratify']}_{safe_name(project['title'])}_final_report.pdf"
    images[0].save(pdf, save_all=True, append_images=images[1:])
    for image in images:
        image.close()
    return pdf


def merge_pdfs_as_images(projects, output_dir):
    images = []
    for project in projects:
        for path in sorted((output_dir / "images" / project["ratify"]).glob("page_*.jpg")):
            images.append(Image.open(path).convert("RGB"))
    if not images:
        return None
    merged = output_dir / "NSFC_final_reports_merged.pdf"
    images[0].save(merged, save_all=True, append_images=images[1:])
    for image in images:
        image.close()
    return merged


def main():
    parser = argparse.ArgumentParser(description="Download public NSFC final report image pages and merge PDFs.")
    parser.add_argument("query", nargs="?", help="Keyword to search on kd.nsfc.cn final project list.")
    parser.add_argument("--id", action="append", help="Download one project by finalDetails id. Can be repeated.")
    parser.add_argument("--url", action="append", help="Download one project by finalDetails URL. Can be repeated.")
    parser.add_argument("--output", default="output/pdf/nsfc_reports", help="Output directory")
    parser.add_argument("--port", type=int, default=9222, help="Chrome/Edge CDP port")
    parser.add_argument("--max-pages", type=int, default=160, help="Maximum pages per report")
    parser.add_argument("--max-projects", type=int, default=100, help="Maximum projects to download")
    parser.add_argument("--keep-browser", action="store_true", help="Do not launch a new browser if CDP is unavailable")
    args = parser.parse_args()

    ensure_deps()
    if not args.query and not args.id and not args.url:
        parser.error("provide a keyword query, --id, or --url")
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    if args.query:
        search_url = SEARCH_URL.format(keyword=urllib.parse.quote(args.query))
        if not cdp_tabs(args.port):
            if args.keep_browser:
                raise SystemExit(f"No browser on CDP port {args.port}. Start Chrome with --remote-debugging-port={args.port}.")
            launch_browser(args.port, search_url, Path.cwd() / "tmp" / "nsfc_chrome_profile")
        ws, call = connect_cdp(args.port, search_url)
        try:
            projects = build_projects(args, session, call)
        finally:
            ws.close()
    else:
        projects = build_projects(args, session)

    report_projects = [p for p in projects if p.get("has_report")][: args.max_projects]
    (output_dir / "projects.json").write_text(json.dumps(report_projects, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"found {len(projects)} projects, {len(report_projects)} with reports")

    completed = []
    for project in report_projects:
        print(f"project: {project['ratify']} {project['title']}")
        urls = collect_report_urls(session, project, args.max_pages)
        (output_dir / f"{project['ratify']}_urls.json").write_text(json.dumps(urls, ensure_ascii=False, indent=2), encoding="utf-8")
        paths = download_pages(session, project, urls, output_dir)
        pdf = make_pdf(project, paths, output_dir)
        if pdf:
            completed.append(project)
            print("PDF", pdf.resolve(), len(paths))

    merged = merge_pdfs_as_images(completed, output_dir)
    if merged:
        print("MERGED", merged.resolve())


if __name__ == "__main__":
    main()
