#!/usr/bin/env python3
"""
Codeforces failed submissions -> Excel -> field-value JSONL

Usage:
  python cf_debug_dataset_tools.py crawl --handle tourist --scan-count 200 --max-cases 50 --out cf_failed.xlsx
  python cf_debug_dataset_tools_v12.py crawl --handles tourist,Petr --cookie-file cf_cookie.txt --out cf_failed.xlsx
  python cf_debug_dataset_tools_v12.py check-cookie --cookie-file cf_cookie.txt
  python cf_debug_dataset_tools_v12.py debug-source --submission-url https://codeforces.com/contest/1/submission/123 --cookie-file cf_cookie.txt
  python cf_debug_dataset_tools_v12.py login-browser --browser-profile .cf_browser_profile
  python cf_debug_dataset_tools_v12.py crawl --handles tourist,Petr --use-browser --browser-profile .cf_browser_profile --out cf_failed.xlsx
  python cf_debug_dataset_tools.py crawl --handles-file handles.txt --cookie-file cf_cookie.txt --out cf_failed.xlsx
  python cf_debug_dataset_tools.py to-jsonl --input cf_failed.xlsx --out field_value_train.jsonl

Notes:
- Codeforces API does not normally include source code for other users. This script first uses the API for metadata,
  then tries to read the public submission page and extract <pre id="program-source-text">.
- If a source/statement is not visible, the corresponding cell is left blank or marked in crawl_note.
- Only scrape submissions you are allowed to view. Use a slow delay; Codeforces API limit is 1 call per 2 seconds.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, urlparse

import requests
from bs4 import BeautifulSoup
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

CF_BASE = "https://codeforces.com"
API_USER_STATUS = f"{CF_BASE}/api/user.status"

CATEGORIES = [
    "編譯錯誤",
    "語法錯誤",
    "執行錯誤",
    "邏輯錯誤",
    "輸出格式錯誤",
    "輸入處理錯誤",
    "型別錯誤",
    "索引越界",
    "迴圈邊界錯誤",
    "初始化錯誤",
    "變數未宣告",
    "資料型別範圍錯誤",
    "除以零",
    "無限迴圈",
    "函式使用錯誤",
    "反誤判",
]

FIELDS = [
    "CATEGORY",
    "SUMMARY",
    "LOCATION",
    "REASON",
    "SUGGESTION",
    "TEST_CASE",
    "CONFIDENCE",
]

ANSWER_COLUMNS = {
    "CATEGORY": "category",
    "SUMMARY": "summary",
    "LOCATION": "location",
    "REASON": "reason",
    "SUGGESTION": "suggestion",
    "TEST_CASE": "test_case",
    "CONFIDENCE": "confidence",
}

EXCEL_HEADERS = [
    "case_id",
    "handle",
    "submission_id",
    "contest_id",
    "problem_index",
    "problem_name",
    "problem_url",
    "submission_url",
    "language",
    "verdict",
    "passed_test_count",
    "time_ms",
    "memory_bytes",
    "creation_time",
    "requirement",
    "error_message",
    "code",
    "category",
    "summary",
    "location",
    "reason",
    "suggestion",
    "test_case",
    "confidence",
    "category_suggested",
    "crawl_note",
]

FAILED_VERDICTS = {
    "FAILED",
    "PARTIAL",
    "COMPILATION_ERROR",
    "RUNTIME_ERROR",
    "WRONG_ANSWER",
    "PRESENTATION_ERROR",
    "TIME_LIMIT_EXCEEDED",
    "MEMORY_LIMIT_EXCEEDED",
    "IDLENESS_LIMIT_EXCEEDED",
    "SECURITY_VIOLATED",
    "CRASHED",
    "INPUT_PREPARATION_CRASHED",
    "CHALLENGED",
    "REJECTED",
}

VERDICT_TO_CATEGORY_SUGGESTION = {
    "COMPILATION_ERROR": "編譯錯誤",
    "RUNTIME_ERROR": "執行錯誤",
    "CRASHED": "執行錯誤",
    "WRONG_ANSWER": "邏輯錯誤",
    "PRESENTATION_ERROR": "輸出格式錯誤",
    "TIME_LIMIT_EXCEEDED": "無限迴圈",
    "IDLENESS_LIMIT_EXCEEDED": "輸入處理錯誤",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def make_prompt(case: Dict[str, Any], field: str) -> str:
    category_hint = ""
    if field == "CATEGORY":
        category_hint = "可選錯誤類型：" + "、".join(CATEGORIES) + "\n"

    return (
        "你是程式除錯欄位模型。\n"
        "請根據資料只回答指定欄位的值。\n"
        "輸出規格：只有一行欄位值，不含欄位名稱，不含附加文字。\n"
        f"欄位：{field}\n"
        f"{category_hint}"
        "資料：\n"
        f"語言：{case['language']}\n"
        f"題目需求：{case['requirement']}\n"
        f"錯誤訊息：{case['error_message']}\n"
        "程式碼：\n"
        "[CODE]\n"
        f"{case['code'].strip()}\n"
        "[/CODE]\n"
        "<VALUE>\n"
    )


def now_iso_from_unix(ts: Optional[int]) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def excel_safe_text(value: Any, max_len: int = 32700) -> str:
    """Excel has a 32767-character cell limit. Keep some margin."""
    if value is None:
        return ""
    text = str(value)
    # Excel cannot store some control characters.
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    if len(text) > max_len:
        return text[:max_len] + "\n...[TRUNCATED]"
    return text


def normalize_cookie_text(raw: str) -> str:
    """Normalize several common cookie-copy formats into one Cookie header value.

    Supported inputs:
    - plain header value: JSESSIONID=...; 39ce7=...
    - whole request header line: Cookie: JSESSIONID=...; 39ce7=...
    - copied request headers containing many lines, one of which is Cookie: ...
    - Netscape/curl cookie jar lines: domain flag path secure expires name value
    """
    raw = (raw or "").strip()
    if not raw:
        return ""

    # If the user pasted a whole request header block, keep only the Cookie line.
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    for line in lines:
        if line.lower().startswith("cookie:"):
            return line.split(":", 1)[1].strip()

    # curl/Netscape cookie jar format: 7 tab-separated columns.
    pairs: List[str] = []
    for line in lines:
        if line.startswith("#") or "	" not in line:
            continue
        parts = line.split("	")
        if len(parts) >= 7:
            name = parts[-2].strip()
            value = parts[-1].strip()
            if name:
                pairs.append(f"{name}={value}")
    if pairs:
        return "; ".join(pairs)

    # If they pasted exactly one line but with a leading Cookie: handled above.
    # Keep as-is for normal `a=b; c=d` header values.
    return raw


def cf_session(cookie: str = "", extra_headers: Optional[Dict[str, str]] = None) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8,zh;q=0.7",
        "Referer": CF_BASE + "/",
    })
    if extra_headers:
        for k, v in extra_headers.items():
            if k.lower() not in HOP_BY_HOP_HEADERS:
                s.headers[k] = v
    cookie = normalize_cookie_text(cookie)
    if cookie:
        s.headers.update({"Cookie": cookie})
    elif extra_headers and extra_headers.get("Cookie"):
        s.headers.update({"Cookie": normalize_cookie_text(extra_headers["Cookie"])})
    return s


def read_cookie_from_args(cookie: str = "", cookie_file: str = "") -> str:
    """Read a Codeforces Cookie header from CLI text or a local file.

    Prefer --cookie-file so the login cookie does not appear in shell history.
    The file may contain exactly the Cookie header value, a line like
    `Cookie: ...`, a copied request-header block, or a Netscape/curl cookie jar.
    """
    if cookie_file:
        path = Path(cookie_file)
        if not path.exists():
            raise FileNotFoundError(f"cookie file not found: {path}")
        return normalize_cookie_text(path.read_text(encoding="utf-8"))
    return normalize_cookie_text(cookie.strip())


HOP_BY_HOP_HEADERS = {
    "host",
    "connection",
    "content-length",
    "accept-encoding",
}


def parse_headers_text(raw: str) -> Dict[str, str]:
    """Parse browser request headers copied from DevTools.

    Accepted formats:
    - many lines like `Accept: ...` and `Cookie: ...`
    - a single cURL command copied from DevTools, containing `-H "Name: value"` and/or `-b "a=b; c=d"`
    - Windows cmd/PowerShell copy-as-cURL with caret/backtick line continuations.

    v10 fix: some Windows cURL copies make headers appear as `^accept` / `^user-agent`.
    Those are not valid header names, so we strip leading line-continuation characters.
    """
    headers: Dict[str, str] = {}
    raw = (raw or "").strip()
    if not raw:
        return headers

    def strip_shell_continuation_prefix(s: str) -> str:
        # DevTools Copy as cURL on Windows may leave continuation chars at the start
        # of a physical line or token, e.g. `^accept: ...` or `` `accept: ...``.
        return (s or "").strip().lstrip("^` ").strip()

    def normalize_header_name(name: str) -> str:
        name = strip_shell_continuation_prefix(name)
        # Header names are case-insensitive. Use common capitalization for readability.
        common = {
            "accept": "Accept",
            "accept-language": "Accept-Language",
            "cache-control": "Cache-Control",
            "cookie": "Cookie",
            "pragma": "Pragma",
            "priority": "Priority",
            "referer": "Referer",
            "sec-ch-ua": "Sec-CH-UA",
            "sec-ch-ua-mobile": "Sec-CH-UA-Mobile",
            "sec-ch-ua-platform": "Sec-CH-UA-Platform",
            "sec-fetch-dest": "Sec-Fetch-Dest",
            "sec-fetch-mode": "Sec-Fetch-Mode",
            "sec-fetch-site": "Sec-Fetch-Site",
            "sec-fetch-user": "Sec-Fetch-User",
            "upgrade-insecure-requests": "Upgrade-Insecure-Requests",
            "user-agent": "User-Agent",
            "x-requested-with": "X-Requested-With",
        }
        return common.get(name.lower(), name)

    def add_header_line(line: str) -> None:
        line = strip_shell_continuation_prefix(line).strip("'").strip('"')
        line = strip_shell_continuation_prefix(line)
        if not line or ":" not in line:
            return
        name, value = line.split(":", 1)
        name = normalize_header_name(name)
        value = value.strip().strip("'").strip('"')
        if not name or name.lower() in HOP_BY_HOP_HEADERS:
            return
        # Pseudo headers from HTTP/2 are not valid in requests.
        if name.startswith(":"):
            return
        headers[name] = value

    # Normalize line continuations before both line-based and shlex-based parsing.
    # Handles: `^\r\n`, `^\n`, ` ^ \r\n`, PowerShell backtick continuation, and
    # cases where the caret is left at the beginning of the next token.
    cleaned = raw.replace("\r\n", "\n")
    cleaned = re.sub(r"[ \t]*\^[ \t]*\n", " ", cleaned)
    cleaned = re.sub(r"[ \t]*`[ \t]*\n", " ", cleaned)
    cleaned = cleaned.replace("\n^", "\n").replace("\n`", "\n")

    # First, normal copied request headers: one `Name: value` per line.
    for line in cleaned.splitlines():
        line = strip_shell_continuation_prefix(line)
        if not line:
            continue
        # DevTools sometimes copies leading `-H ` pieces; handle later too.
        if line.lower().startswith("curl "):
            break
        if line.startswith("-"):
            continue
        if ":" in line:
            add_header_line(line)

    # Then, support copied cURL commands from Chrome/Edge.
    if "curl " in cleaned.lower() or " -H " in cleaned or " --header " in cleaned or " -b " in cleaned:
        try:
            parts = shlex.split(cleaned, posix=True)
        except ValueError:
            parts = cleaned.split()
        parts = [strip_shell_continuation_prefix(p) for p in parts if strip_shell_continuation_prefix(p) not in {"", "^", "`"}]
        i = 0
        while i < len(parts):
            token = parts[i]
            if token in {"-H", "--header"} and i + 1 < len(parts):
                add_header_line(parts[i + 1])
                i += 2
                continue
            if token.startswith("-H") and len(token) > 2:
                add_header_line(token[2:].strip())
            if token in {"-b", "--cookie"} and i + 1 < len(parts):
                headers["Cookie"] = normalize_cookie_text(parts[i + 1])
                i += 2
                continue
            i += 1

        # Regex fallback for cURL strings that shlex did not split well.
        for m in re.finditer(r"(?:-H|--header)\s+(['\"])(.*?)\1", cleaned, flags=re.S):
            add_header_line(m.group(2))
        m = re.search(r"(?:-b|--cookie)\s+(['\"])(.*?)\1", cleaned, flags=re.S)
        if m:
            headers["Cookie"] = normalize_cookie_text(m.group(2))

    if "Cookie" in headers:
        headers["Cookie"] = normalize_cookie_text(headers["Cookie"])
    return headers

def read_headers_from_args(headers_file: str = "", curl_file: str = "") -> Dict[str, str]:
    merged: Dict[str, str] = {}
    for file_arg in [headers_file, curl_file]:
        if not file_arg:
            continue
        path = Path(file_arg)
        if not path.exists():
            raise FileNotFoundError(f"headers/curl file not found: {path}")
        merged.update(parse_headers_text(path.read_text(encoding="utf-8")))
    return merged


def resolve_handles(args: argparse.Namespace) -> List[str]:
    handles: List[str] = []

    if getattr(args, "handle", ""):
        handles.append(args.handle.strip())

    if getattr(args, "handles", ""):
        handles.extend(h.strip() for h in args.handles.split(",") if h.strip())

    handles_file = getattr(args, "handles_file", "")
    if handles_file:
        for line in Path(handles_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            handles.append(line)

    # Keep order but remove duplicates.
    seen = set()
    unique: List[str] = []
    for h in handles:
        key = h.lower()
        if key not in seen:
            seen.add(key)
            unique.append(h)

    if not unique:
        raise ValueError("Please provide --handle, --handles, or --handles-file")
    return unique


def api_get_user_submissions(
    session: requests.Session,
    handle: str,
    scan_count: int,
    include_sources: bool,
    api_page_size: int = 1000,
    api_sleep: float = 2.1,
) -> List[Dict[str, Any]]:
    """Fetch submissions from Codeforces user.status.

    scan_count > 0: fetch only that many latest submissions.
    scan_count <= 0: fetch all available submissions by paging with from/count.
    """

    def fetch_page(from_index: int, count: int) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"handle": handle, "from": from_index, "count": count}
        if include_sources:
            # This only works for your own account when API authorization/session permits it.
            params["includeSources"] = "true"

        r = session.get(API_USER_STATUS, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get("status") != "OK":
            raise RuntimeError(f"Codeforces API FAILED: {data.get('comment', 'unknown error')}")
        return data.get("result", [])

    if scan_count and scan_count > 0:
        return fetch_page(1, scan_count)

    page_size = max(1, int(api_page_size or 1000))
    all_submissions: List[Dict[str, Any]] = []
    from_index = 1

    while True:
        batch = fetch_page(from_index, page_size)
        if not batch:
            break
        all_submissions.extend(batch)
        if len(batch) < page_size:
            break
        from_index += page_size
        if api_sleep and api_sleep > 0:
            time.sleep(api_sleep)

    return all_submissions


def is_failed_submission(sub: Dict[str, Any]) -> bool:
    verdict = sub.get("verdict", "")
    return bool(verdict) and verdict != "OK" and verdict != "TESTING" and verdict in FAILED_VERDICTS


def contest_kind(contest_id: Optional[int]) -> str:
    if contest_id is None:
        return "contest"
    # Most gyms use ids >= 100000. If it is not a gym, fallback requests will still try /contest first.
    return "gym" if int(contest_id) >= 100000 else "contest"


def build_problem_url(contest_id: Optional[int], index: str) -> str:
    if not contest_id or not index:
        return ""
    kind = contest_kind(contest_id)
    return f"{CF_BASE}/{kind}/{contest_id}/problem/{quote(str(index))}"


def build_submission_url(contest_id: Optional[int], submission_id: int) -> str:
    if not contest_id or not submission_id:
        return ""
    kind = contest_kind(contest_id)
    return f"{CF_BASE}/{kind}/{contest_id}/submission/{submission_id}"


def get_with_contest_gym_fallback(session: requests.Session, url: str, sleep: float) -> Optional[requests.Response]:
    """Try original URL; if it is /gym, try /contest too; if it is /contest, try /gym too."""
    urls = [url]
    if "/gym/" in url:
        urls.append(url.replace("/gym/", "/contest/", 1))
    elif "/contest/" in url:
        urls.append(url.replace("/contest/", "/gym/", 1))

    for i, u in enumerate(dict.fromkeys(urls)):
        if i > 0:
            time.sleep(sleep)
        try:
            r = session.get(u, timeout=30)
        except requests.RequestException:
            continue
        if r.status_code == 200 and "Codeforces" in r.text:
            return r
    return None


def page_title(text: str) -> str:
    soup = BeautifulSoup(text or "", "html.parser")
    title = soup.find("title")
    return title.get_text(" ", strip=True) if title else ""


def diagnose_cf_page(response: Optional[requests.Response]) -> str:
    if response is None:
        return "no response"
    text = response.text or ""
    title = page_title(text)
    clues: List[str] = [f"http={response.status_code}"]
    if response.url:
        clues.append(f"final_url={response.url}")
    if title:
        clues.append(f"title={title}")
    lower = text.lower()

    # Do not mark a normal settings page as login just because it contains the word "login".
    # Codeforces pages often contain login-related menu/help text even when already logged in.
    final_url = (response.url or "").lower()
    title_lower = title.lower()
    if (
        "/enter" in final_url
        or title_lower.startswith("login - codeforces")
        or 'name="handleoremail"' in lower
        or "enter | codeforces" in lower
    ):
        clues.append("looks_like_not_logged_in_or_redirected_to_login")

    # Do not count CSS/JS helper id=program-source-text-copy as real source.
    if re.search(r"<(?:pre|code)\b[^>]*(?:id=[\"\\']program-source-text[\"\\']|class=[\"\\'][^\"\\']*program-source[^\"\\']*[\"\\'])", text, re.I):
        clues.append("real-program-source-present")
    elif "program-source-text" in text or "program-source" in text:
        clues.append("source-helper-marker-only")
    if "source should be available" in lower or "not available" in lower or "n/a" in lower:
        clues.append("source_not_available_message")
    if "captcha" in lower or "cloudflare" in lower or "checking your browser" in lower:
        clues.append("captcha_or_cloudflare_possible")
    if response.status_code in (403, 429, 503):
        clues.append("possibly_blocked_or_rate_limited")
    return "; ".join(clues)


def parse_submission_url_info(url: str) -> Tuple[str, str, str]:
    """Return (kind, contest_id, submission_id) if the URL looks like CF submission URL."""
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    # contest/2237/submission/379403212 or gym/xxxxx/submission/yyyy
    if len(parts) >= 4 and parts[0] in {"contest", "gym"} and parts[2] == "submission":
        return parts[0], parts[1], parts[3]
    return "", "", ""


def warmup_urls_for_submission(url: str) -> List[str]:
    kind, contest_id, _ = parse_submission_url_info(url)
    if not kind or not contest_id:
        return [CF_BASE + "/"]
    other = "gym" if kind == "contest" else "contest"
    return [
        f"{CF_BASE}/{kind}/{contest_id}",
        f"{CF_BASE}/{kind}/{contest_id}/status",
        f"{CF_BASE}/{other}/{contest_id}",
        f"{CF_BASE}/{other}/{contest_id}/status",
    ]


def submission_url_variants(url: str) -> List[str]:
    """Return URL variants that can expose a Codeforces submission source.

    Direct /contest/<id>/submission/<sid> sometimes gets normalized to /status by
    Codeforces, while a browser-visible body can be served from a status page that
    is filtered by submissionId. Try both forms.
    """
    kind, contest_id, submission_id = parse_submission_url_info(url)
    urls: List[str] = []

    def add(u: str) -> None:
        if u and u not in urls:
            urls.append(u)
            if "?" not in u:
                urls.append(u + "?locale=en")

    add(url)
    if "/gym/" in url:
        add(url.replace("/gym/", "/contest/", 1))
    elif "/contest/" in url:
        add(url.replace("/contest/", "/gym/", 1))

    if kind and contest_id and submission_id:
        # This is the important extra variant discovered from the browser body:
        # the page is visually the contest Status page but contains the source block.
        for k in [kind, "gym" if kind == "contest" else "contest"]:
            base_status = f"{CF_BASE}/{k}/{contest_id}/status"
            add(base_status + f"?submissionId={submission_id}")
            add(base_status + f"?submissionId={submission_id}&locale=en")
            # Some CF pages use query filters; harmless if ignored.
            add(base_status + f"?participant=&verdictName=&problemIndex=&programType=&language=&submissionId={submission_id}")

    return list(dict.fromkeys(urls))


def html_has_real_source_marker(text: str) -> bool:
    """True only for a real source block, not CSS/JS copy-button markers."""
    if not text:
        return False
    return bool(re.search(
        r'<(?:pre|code|textarea)\b[^>]*(?:id=["\']program-source-text["\']|class=["\'][^"\']*program-source[^"\']*["\'])',
        text,
        re.I,
    ))


def extract_csrf_token(text: str) -> str:
    """Extract Codeforces CSRF token from a page if present."""
    if not text:
        return ""
    patterns = [
        r'class=["\'][^"\']*csrf-token[^"\']*["\'][^>]*data-csrf=["\']([^"\']+)["\']',
        r'data-csrf=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*csrf-token[^"\']*["\']',
        r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
        r'X-Csrf-Token["\']?\s*:\s*["\']([^"\']+)["\']',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def get_session_csrf_token(session: requests.Session, referer_url: str = "") -> str:
    """Best-effort CSRF lookup for Codeforces AJAX endpoints."""
    for u in [referer_url, CF_BASE + "/", CF_BASE + "/settings/general"]:
        if not u:
            continue
        try:
            r = session.get(u, timeout=30, allow_redirects=True)
        except requests.RequestException:
            continue
        token = extract_csrf_token(r.text or "")
        if token:
            return token
    return ""


def _source_html_from_code(code: str) -> str:
    return '<pre id="program-source-text" class="program-source">' + html.escape(code or "") + '</pre>'


def extract_source_from_json_payload(payload: Any) -> str:
    """Extract source from Codeforces /data/submitSource JSON.

    In the browser body the source block is inserted by JavaScript.  The AJAX
    endpoint usually returns a JSON object containing a `source` string, but the
    exact key can vary, so this also recursively checks string values.
    """
    best = ""

    def consider_string(s: str) -> None:
        nonlocal best
        if not s:
            return
        # HTML source fragment case.
        code = extract_source_code_from_html(s)
        if _looks_like_nonempty_source(code) and len(code) > len(best):
            best = code
            return
        # Plain source code case.
        plain = html.unescape(s).replace("\r\n", "\n").replace("\r", "\n")
        if any(tok in plain for tok in ("#include", "int main", "using namespace", "def ", "import ", "public class", "fun main")):
            if len(plain.strip()) > len(best):
                best = plain.strip("\n")

    def walk(obj: Any, key_hint: str = "") -> None:
        if isinstance(obj, dict):
            # Prefer likely exact keys first.
            for k in ["source", "programSource", "sourceCode", "sourceHtml", "html"]:
                if k in obj:
                    walk(obj[k], k)
            for k, v in obj.items():
                if k not in {"source", "programSource", "sourceCode", "sourceHtml", "html"}:
                    walk(v, str(k))
        elif isinstance(obj, list):
            for v in obj:
                walk(v, key_hint)
        elif isinstance(obj, str):
            consider_string(obj)

    walk(payload)
    return best


def try_fetch_source_via_submit_source_api(
    session: requests.Session,
    submission_id: str,
    referer: str,
    csrf_token: str = "",
    save_response_func: Optional[Any] = None,
) -> Tuple[str, List[str], Optional[requests.Response]]:
    """Call Codeforces AJAX endpoint used by the submission-details page.

    The browser-visible body the user pasted contains:
      $.post("/data/submitSource", {submissionId: ...}, ...)
    and Codeforces' global ajaxPrefilter adds csrf_token/X-Csrf-Token.
    """
    diagnostics: List[str] = []
    if not submission_id:
        return "", diagnostics, None

    if not csrf_token:
        csrf_token = get_session_csrf_token(session, referer)
    data: Dict[str, str] = {"submissionId": str(submission_id)}
    if csrf_token:
        data["csrf_token"] = csrf_token

    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer or CF_BASE + "/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    if csrf_token:
        headers["X-Csrf-Token"] = csrf_token

    try:
        r = session.post(CF_BASE + "/data/submitSource", data=data, headers=headers, timeout=30, allow_redirects=True)
    except requests.RequestException as exc:
        diagnostics.append(f"submitSource api request failed: {exc}")
        return "", diagnostics, None

    if save_response_func:
        save_response_func("post_data_submitSource", r)
    diagnostics.append("submitSource api " + diagnose_cf_page(r))

    code = ""
    # Try JSON first.
    try:
        payload = r.json()
        keys = sorted(payload.keys()) if isinstance(payload, dict) else []
        if keys:
            diagnostics.append("submitSource json keys=" + ",".join(keys[:30]))
        if isinstance(payload, dict) and payload.get("success") == "false":
            diagnostics.append("submitSource success=false message=" + str(payload.get("message", ""))[:200])
        code = extract_source_from_json_payload(payload)
    except ValueError:
        # Some responses may be HTML instead of JSON.
        code = extract_source_code_from_html(r.text or "")

    if code:
        diagnostics.append(f"submitSource source extracted length={len(code)}")
    else:
        diagnostics.append("submitSource source not found")
    return code, diagnostics, r


def fetch_submission_page_requests(
    session: requests.Session,
    url: str,
    sleep: float,
    warmup: bool = True,
    save_all_dir: str = "",
) -> Tuple[Optional[requests.Response], List[str]]:
    """Fetch a submission page and keep diagnostics instead of discarding non-200 replies.

    v6 tries both normal page navigation headers and AJAX/modal-style headers. Codeforces
    sometimes returns the contest dashboard to a plain requests.get(submission_url), while
    the browser gets the source through a modal-like request.
    """
    diagnostics: List[str] = []
    savedir = Path(save_all_dir) if save_all_dir else None
    if savedir:
        savedir.mkdir(parents=True, exist_ok=True)
    save_counter = 0

    def save_response(label: str, resp: requests.Response) -> None:
        nonlocal save_counter
        if not savedir:
            return
        save_counter += 1
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("_")[:80] or "response"
        path = savedir / f"{save_counter:02d}_{safe_label}.html"
        path.write_text(resp.text or "", encoding="utf-8", errors="ignore")

    kind, contest_id, submission_id = parse_submission_url_info(url)
    status_referer = f"{CF_BASE}/{kind}/{contest_id}/status" if kind and contest_id else CF_BASE + "/"
    contest_referer = f"{CF_BASE}/{kind}/{contest_id}" if kind and contest_id else CF_BASE + "/"

    csrf_token = ""

    if warmup:
        for w in warmup_urls_for_submission(url):
            try:
                wr = session.get(w, timeout=30, allow_redirects=True)
                diagnostics.append("warmup " + diagnose_cf_page(wr))
                save_response("warmup", wr)
                if not csrf_token:
                    csrf_token = extract_csrf_token(wr.text or "")
                # Sometimes Codeforces embeds/loads the source directly on the status/modal page.
                if html_has_real_source_marker(wr.text or ""):
                    maybe_code = extract_source_code_from_html(wr.text or "")
                    if maybe_code:
                        diagnostics.append("warmup source extracted from status/modal page")
                        return wr, diagnostics
                    diagnostics.append("warmup source marker present but parser extracted empty; continuing")
                # Use the most specific page as Referer for the following submission request.
                if "/status" in (wr.url or ""):
                    session.headers.update({"Referer": wr.url})
                elif wr.url:
                    session.headers.update({"Referer": wr.url})
                time.sleep(sleep)
                if wr.status_code == 200 and "/enter" not in (wr.url or ""):
                    # Do not break too early if first warmup is just dashboard; status sometimes matters.
                    if "/status" in w:
                        break
            except requests.RequestException as exc:
                diagnostics.append(f"warmup request failed: {exc}")

    # Browser body shows submission details/source are injected by JS, and the
    # page includes $.post("/data/submitSource", {submissionId: ...}). Try that
    # AJAX endpoint before falling back to URL variants.
    if submission_id:
        code, api_diags, api_resp = try_fetch_source_via_submit_source_api(
            session,
            submission_id=submission_id,
            referer=status_referer,
            csrf_token=csrf_token,
            save_response_func=save_response,
        )
        diagnostics.extend(api_diags)
        if code and api_resp is not None:
            api_resp._content = _source_html_from_code(code).encode("utf-8")
            api_resp.encoding = "utf-8"
            return api_resp, diagnostics
        if api_resp is not None:
            last_api_response = api_resp
        else:
            last_api_response = None
    else:
        last_api_response = None

    def header_modes(request_url: str) -> List[Tuple[str, Dict[str, str]]]:
        base_headers = dict(session.headers)
        modes: List[Tuple[str, Dict[str, str]]] = []

        # 1) Whatever headers the user supplied / default browser navigation.
        modes.append(("default", {}))

        # 2) Full navigation style, close to Chrome when opening a URL normally.
        modes.append(("navigate", {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Referer": contest_referer,
        }))

        # 3) AJAX / modal style. This is the important extra attempt for Codeforces submission source.
        modes.append(("ajax_status_referer", {
            "Accept": "text/html, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Referer": status_referer,
        }))

        # 4) AJAX with the exact contest dashboard as referer.
        modes.append(("ajax_contest_referer", {
            "Accept": "text/html, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Referer": contest_referer,
        }))

        # 5) Some sites only switch behavior with X-Requested-With, but not with Sec-*.
        modes.append(("ajax_minimal", {
            "Accept": "*/*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": status_referer,
        }))
        return modes

    last_response: Optional[requests.Response] = last_api_response
    for u in submission_url_variants(url):
        for mode_name, extra in header_modes(u):
            try:
                r = session.get(u, timeout=30, allow_redirects=True, headers=extra)
                last_response = r
                diagnostics.append(f"try mode={mode_name} " + diagnose_cf_page(r))
                save_response(f"try_{mode_name}", r)
            except requests.RequestException as exc:
                diagnostics.append(f"try request failed mode={mode_name} url={u}: {exc}")
                continue

            if html_has_real_source_marker(r.text or ""):
                maybe_code = extract_source_code_from_html(r.text or "")
                if maybe_code:
                    return r, diagnostics
                diagnostics.append(f"try mode={mode_name} source marker present but parser extracted empty; continuing")
            time.sleep(sleep)

    return last_response, diagnostics

def extract_source_code_from_node(node: Any) -> str:
    """Extract source code from Codeforces <pre id="program-source-text">.

    Codeforces pretty-prints source as:
      <pre id="program-source-text"><ol><li><span>...</span></li>...</ol></pre>

    A plain get_text("\n") is wrong here because it inserts line breaks between
    every <span>. The correct parsing is: each <li> is one code line, and all
    text inside that <li> should be concatenated.
    """
    if node is None:
        return ""

    lis = node.select("ol.linenums > li") or node.select("ol > li")
    if lis:
        lines: List[str] = []
        for li in lis:
            line = li.get_text("", strip=False)
            line = html.unescape(line).replace("\xa0", " ")
            line = line.rstrip("\r\n")
            lines.append(line.rstrip())
        return "\n".join(lines).strip("\n")

    code = node.get_text("", strip=False)
    return html.unescape(code).replace("\xa0", " ").strip("\n")


def _looks_like_nonempty_source(code: str) -> bool:
    if not code:
        return False
    stripped = code.strip()
    if not stripped or stripped == "N/A":
        return False
    # Avoid treating an empty modal/template marker as code.
    return len(stripped) >= 2


def _extract_source_candidates_from_soup(soup: BeautifulSoup) -> List[Tuple[str, str]]:
    """Return (label, code) candidates from parsed HTML.

    Codeforces can expose the source in slightly different forms:
    - exact id="program-source-text" on the submission page
    - id/class containing program-source-text/program-source in a modal/template
    - raw <pre> text before Google's prettyprint JS turns it into <ol><li><span>...</span></li></ol>
    """
    candidates: List[Tuple[str, str]] = []
    seen: set[int] = set()

    def add(label: str, node: Any) -> None:
        if node is None:
            return
        marker = id(node)
        if marker in seen:
            return
        seen.add(marker)
        code = extract_source_code_from_node(node)
        if _looks_like_nonempty_source(code):
            candidates.append((label, code))

    add("id=program-source-text", soup.find(id="program-source-text"))

    # Avoid false positives like id="program-source-text-copy" (the Copy button).
    # Only source-like tags or source containers should be candidates.
    for node in soup.find_all(id=re.compile(r"(^|[-_])program-source-text($|[-_])", re.I)):
        if (node.name or "").lower() in {"pre", "code", "textarea"}:
            add("id~=program-source-text", node)

    # Submission source usually has class="program-source" on <pre>.
    for node in soup.select("pre.program-source, code.program-source, textarea.program-source"):
        add("class=program-source", node)

    # If the page contains one pre with source-looking code but a different id/class, keep it as a fallback.
    for node in soup.find_all("pre"):
        txt = node.get_text("", strip=False)
        if any(tok in txt for tok in ("#include", "using namespace", "int main", "def ", "import ", "public class")):
            add("pre-code-looking", node)

    return candidates


def _decode_embedded_html_variants(text: str) -> List[str]:
    """Decode common ways an HTML fragment can be embedded inside a status/modal page."""
    variants: List[str] = []
    base = text or ""

    def push(x: str) -> None:
        if x and x not in variants:
            variants.append(x)

    push(base)
    push(html.unescape(base))

    # JavaScript/string escaped fragments, e.g. \u003Cpre id=\"program-source-text\"...
    js = base
    replacements = {
        r"\u003c": "<", r"\u003C": "<",
        r"\u003e": ">", r"\u003E": ">",
        r"\u0026": "&",
        r"\/": "/",
        r"\"": '"',
        r"\'": "'",
        r"\n": "\n",
        r"\t": "\t",
    }
    for a, b in replacements.items():
        js = js.replace(a, b)
    push(html.unescape(js))

    return variants


def extract_source_code_from_html(text: str) -> str:
    # Try normal parsed HTML first.
    best: Tuple[str, str] = ("", "")
    for variant in _decode_embedded_html_variants(text or ""):
        soup = BeautifulSoup(variant, "html.parser")
        candidates = _extract_source_candidates_from_soup(soup)
        if candidates:
            # Prefer exact id if available; otherwise choose the longest source-looking block.
            candidates.sort(key=lambda item: (0 if item[0] == "id=program-source-text" else 1, -len(item[1])))
            label, code = candidates[0]
            if _looks_like_nonempty_source(code):
                return code
            if len(code) > len(best[1]):
                best = (label, code)

    return best[1]


def source_marker_contexts(text: str, limit: int = 5, radius: int = 240) -> List[str]:
    """Small debugging helper: show context around program-source markers without parsing full code."""
    out: List[str] = []
    if not text:
        return out
    for m in re.finditer(r"program-source-text|program-source", text, re.I):
        start = max(0, m.start() - radius)
        end = min(len(text), m.end() + radius)
        snippet = text[start:end].replace("\r", " ").replace("\n", " ")
        snippet = re.sub(r"\s+", " ", snippet)
        out.append(snippet)
        if len(out) >= limit:
            break
    return out


def scrape_submission_source(session: requests.Session, url: str, sleep: float) -> Tuple[str, str]:
    if not url:
        return "", "no submission url"
    r, diagnostics = fetch_submission_page_requests(session, url, sleep=sleep, warmup=True)
    if r is None:
        return "", "submission page not accessible; " + " | ".join(diagnostics)

    code = extract_source_code_from_html(r.text)
    if not code:
        return "", "source not found; " + diagnose_cf_page(r) + " | " + " | ".join(diagnostics)
    if code.strip() == "N/A":
        return "", "source is N/A or empty; " + diagnose_cf_page(r) + " | " + " | ".join(diagnostics)
    return code, ""


def clean_statement_text(soup: BeautifulSoup) -> str:
    statement = soup.select_one("div.problem-statement")
    if statement is None:
        return ""

    for tag in statement.select("script, style, .MathJax_Preview, .MathJax"):
        tag.decompose()

    # Convert sample blocks into readable text instead of gluing tokens.
    for pre in statement.find_all("pre"):
        pre.string = "\n" + pre.get_text("\n") + "\n"

    text = statement.get_text("\n")
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def scrape_problem_statement(session: requests.Session, url: str, sleep: float) -> Tuple[str, str]:
    if not url:
        return "", "no problem url"
    r = get_with_contest_gym_fallback(session, url, sleep=sleep)
    if r is None:
        return "", "problem page not accessible"
    soup = BeautifulSoup(r.text, "html.parser")
    text = clean_statement_text(soup)
    if not text:
        return "", "problem statement not found"
    return text, ""


def make_error_message(sub: Dict[str, Any]) -> str:
    verdict = sub.get("verdict", "") or ""
    pieces = [verdict]
    if "passedTestCount" in sub:
        pieces.append(f"passedTestCount={sub.get('passedTestCount')}")
    if "timeConsumedMillis" in sub:
        pieces.append(f"timeConsumedMillis={sub.get('timeConsumedMillis')}")
    if "memoryConsumedBytes" in sub:
        pieces.append(f"memoryConsumedBytes={sub.get('memoryConsumedBytes')}")
    return "；".join(pieces)


def lang_is_supported(language: str, allowed: Iterable[str]) -> bool:
    allowed_list = [x.lower().strip() for x in allowed if x.strip()]
    if not allowed_list:
        return True
    l = language.lower()
    return any(token in l for token in allowed_list)


def submission_to_row(
    sub: Dict[str, Any],
    handle: str,
    case_id: str,
    session: requests.Session,
    fetch_source: bool,
    fetch_statement: bool,
    source_sleep: float,
    statement_sleep: float,
    requirement_mode: str,
) -> Dict[str, Any]:
    problem = sub.get("problem", {}) or {}
    contest_id = problem.get("contestId") or sub.get("contestId")
    index = problem.get("index", "")
    problem_name = problem.get("name", "")
    submission_id = sub.get("id", "")
    language = sub.get("programmingLanguage", "")
    verdict = sub.get("verdict", "")

    problem_url = build_problem_url(contest_id, index)
    submission_url = build_submission_url(contest_id, submission_id)

    notes: List[str] = []

    code = sub.get("source", "") or ""
    if not code and fetch_source:
        time.sleep(source_sleep)
        code, note = scrape_submission_source(session, submission_url, sleep=source_sleep)
        if note:
            notes.append(note)

    requirement = problem_name
    if problem.get("rating"):
        requirement += f"\n難度 rating：{problem.get('rating')}"
    if problem.get("tags"):
        requirement += "\n標籤：" + "、".join(problem.get("tags", []))

    if requirement_mode == "statement" or fetch_statement:
        time.sleep(statement_sleep)
        statement, note = scrape_problem_statement(session, problem_url, sleep=statement_sleep)
        if statement:
            requirement = statement
        elif note:
            notes.append(note)

    return {
        "case_id": case_id,
        "handle": handle,
        "submission_id": submission_id,
        "contest_id": contest_id or "",
        "problem_index": index,
        "problem_name": problem_name,
        "problem_url": problem_url,
        "submission_url": submission_url,
        "language": language,
        "verdict": verdict,
        "passed_test_count": sub.get("passedTestCount", ""),
        "time_ms": sub.get("timeConsumedMillis", ""),
        "memory_bytes": sub.get("memoryConsumedBytes", ""),
        "creation_time": now_iso_from_unix(sub.get("creationTimeSeconds")),
        "requirement": requirement,
        "error_message": make_error_message(sub),
        "code": code,
        "category": "",
        "summary": "",
        "location": "",
        "reason": "",
        "suggestion": "",
        "test_case": "",
        "confidence": "",
        "category_suggested": VERDICT_TO_CATEGORY_SUGGESTION.get(verdict, ""),
        "crawl_note": "；".join(notes),
    }


def write_excel(rows: List[Dict[str, Any]], out_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "submissions"
    ws.append(EXCEL_HEADERS)

    for row in rows:
        ws.append([excel_safe_text(row.get(h, "")) for h in EXCEL_HEADERS])

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    widths = {
        "A": 12,  # case_id
        "B": 16,  # handle
        "C": 14,
        "D": 10,
        "E": 12,
        "F": 30,
        "G": 42,
        "H": 42,
        "I": 22,
        "J": 20,
        "K": 16,
        "L": 12,
        "M": 16,
        "N": 24,
        "O": 56,  # requirement
        "P": 44,  # error_message
        "Q": 72,  # code
        "R": 18,
        "S": 42,
        "T": 36,
        "U": 48,
        "V": 42,
        "W": 42,
        "X": 12,
        "Y": 18,
        "Z": 50,
    }
    for col, width in widths.items():
        ws.column_dimensions[col].width = width

    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    # Hidden category sheet + dropdown for the final category column.
    cat_ws = wb.create_sheet("categories")
    for i, cat in enumerate(CATEGORIES, start=1):
        cat_ws.cell(row=i, column=1, value=cat)
    cat_ws.sheet_state = "hidden"

    category_col = EXCEL_HEADERS.index("category") + 1
    category_letter = ws.cell(row=1, column=category_col).column_letter
    dv = DataValidation(type="list", formula1="=categories!$A$1:$A$16", allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"{category_letter}2:{category_letter}{max(2, len(rows) + 1)}")

    comments = {
        "category": "人工填：最後 JSONL 每個 field 都會用這個 category。CATEGORY 那行的 answer 也來自這裡。",
        "summary": "人工填：一句話摘要錯在哪裡。",
        "location": "人工填：例如「第 5 行附近：if x % 2 == 1」。",
        "reason": "人工填：說明為什麼錯。",
        "suggestion": "人工填：具體修改方式。",
        "test_case": "人工填：可觸發錯誤的最小測資或說明；不知道就先留空。",
        "confidence": "人工填：0~100 的整數。",
        "category_suggested": "程式根據 Codeforces verdict 粗略猜測，請不要直接全信。",
        "crawl_note": "爬不到 source/statement 時會寫原因。",
    }
    for h, msg in comments.items():
        c = ws.cell(row=1, column=EXCEL_HEADERS.index(h) + 1)
        c.comment = Comment(msg, "crawler")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)


def read_excel_rows(path: Path) -> List[Dict[str, Any]]:
    wb = load_workbook(path)
    ws = wb["submissions"] if "submissions" in wb.sheetnames else wb.active
    headers = [str(c.value or "").strip() for c in ws[1]]
    rows: List[Dict[str, Any]] = []
    for excel_row in ws.iter_rows(min_row=2, values_only=True):
        if not any(v is not None and str(v).strip() for v in excel_row):
            continue
        row = {headers[i]: excel_row[i] if i < len(excel_row) else "" for i in range(len(headers))}
        rows.append(row)
    return rows


def normalize_case_from_excel(row: Dict[str, Any]) -> Dict[str, str]:
    return {
        "case_id": str(row.get("case_id", "")).strip(),
        "language": str(row.get("language", "") or "").strip(),
        "requirement": str(row.get("requirement", "") or "").strip(),
        "error_message": str(row.get("error_message", "") or "").strip(),
        "code": str(row.get("code", "") or "").strip(),
        "category": str(row.get("category", "") or "").strip(),
        "summary": str(row.get("summary", "") or "").strip(),
        "location": str(row.get("location", "") or "").strip(),
        "reason": str(row.get("reason", "") or "").strip(),
        "suggestion": str(row.get("suggestion", "") or "").strip(),
        "test_case": str(row.get("test_case", "") or "").strip(),
        "confidence": str(row.get("confidence", "") or "").strip(),
    }


def excel_to_jsonl(input_path: Path, out_path: Path, allow_incomplete: bool = False) -> Tuple[int, int]:
    rows = read_excel_rows(input_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    written_lines = 0
    written_cases = 0

    with out_path.open("w", encoding="utf-8") as f:
        for raw in rows:
            case = normalize_case_from_excel(raw)
            if not case["case_id"]:
                continue
            required_base = ["language", "requirement", "error_message", "code", "category"]
            missing_base = [k for k in required_base if not case[k]]
            if missing_base and not allow_incomplete:
                print(f"SKIP {case['case_id']}: missing {', '.join(missing_base)}", file=sys.stderr)
                continue

            missing_answers = [ANSWER_COLUMNS[field] for field in FIELDS if not case.get(ANSWER_COLUMNS[field], "")]
            if missing_answers and not allow_incomplete:
                print(f"SKIP {case['case_id']}: missing answers {', '.join(missing_answers)}", file=sys.stderr)
                continue

            for field in FIELDS:
                answer_col = ANSWER_COLUMNS[field]
                obj = {
                    "case_id": case["case_id"],
                    "field": field,
                    "prompt": make_prompt(case, field),
                    "answer": case.get(answer_col, ""),
                    "category": case.get("category", ""),
                }
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                written_lines += 1
            written_cases += 1
    return written_cases, written_lines



def logged_in_guess(session: requests.Session) -> Tuple[bool, str]:
    try:
        r = session.get(CF_BASE + "/settings/general", timeout=30, allow_redirects=True)
    except requests.RequestException as exc:
        return False, f"request failed: {exc}"
    info = diagnose_cf_page(r)
    # /settings/general should require login; if it ends at /enter or has login form, cookie is not enough.
    ok = r.status_code == 200 and "/enter" not in r.url and "General settings" in r.text
    if not ok and ("settings" in r.url and "enter" not in r.url):
        # Some localized/template versions may not include the exact English phrase.
        ok = "logout" in r.text.lower() or "settings" in page_title(r.text).lower()
    return ok, info


def cmd_check_cookie(args: argparse.Namespace) -> None:
    cookie = read_cookie_from_args(cookie=args.cookie, cookie_file=args.cookie_file)
    extra_headers = read_headers_from_args(getattr(args, "headers_file", ""), getattr(args, "curl_file", ""))
    if not cookie and extra_headers.get("Cookie"):
        cookie = extra_headers["Cookie"]
    print(f"Cookie loaded: {len(cookie)} characters", file=sys.stderr)
    if cookie:
        # Print names only, not values.
        names = []
        for part in cookie.split(";"):
            part = part.strip()
            if "=" in part:
                names.append(part.split("=", 1)[0])
        print("Cookie keys: " + ", ".join(names[:30]), file=sys.stderr)
    if extra_headers:
        print("Extra headers loaded: " + ", ".join(sorted(extra_headers.keys())), file=sys.stderr)
    session = cf_session(cookie=cookie, extra_headers=extra_headers)
    ok, info = logged_in_guess(session)
    print("login_check=" + ("OK" if ok else "FAILED"), file=sys.stderr)
    print(info, file=sys.stderr)


def cmd_debug_source(args: argparse.Namespace) -> None:
    cookie = read_cookie_from_args(cookie=args.cookie, cookie_file=args.cookie_file)
    extra_headers = read_headers_from_args(getattr(args, "headers_file", ""), getattr(args, "curl_file", ""))
    if not cookie and extra_headers.get("Cookie"):
        cookie = extra_headers["Cookie"]
    if extra_headers:
        print("Extra headers loaded: " + ", ".join(sorted(extra_headers.keys())), file=sys.stderr)
    session = cf_session(cookie=cookie, extra_headers=extra_headers)
    ok, info = logged_in_guess(session)
    print("login_check=" + ("OK" if ok else "FAILED"), file=sys.stderr)
    print("login_page: " + info, file=sys.stderr)

    url = args.submission_url
    r, diagnostics = fetch_submission_page_requests(
        session,
        url,
        sleep=args.page_sleep,
        warmup=not args.no_warmup,
        save_all_dir=getattr(args, "save_all_html", ""),
    )
    for line in diagnostics:
        print("diagnostic: " + line, file=sys.stderr)
    print("submission_page: " + diagnose_cf_page(r), file=sys.stderr)
    if r is None:
        return
    code = extract_source_code_from_html(r.text)
    if code:
        print(f"source_found=yes length={len(code)}", file=sys.stderr)
        if args.print_code:
            print(code)
    else:
        print("source_found=no", file=sys.stderr)
        contexts = source_marker_contexts(r.text or "")
        if contexts:
            print("marker_contexts:", file=sys.stderr)
            for i, ctx in enumerate(contexts, start=1):
                print(f"  [{i}] {ctx[:800]}", file=sys.stderr)
        if args.save_html:
            Path(args.save_html).write_text(r.text, encoding="utf-8")
            print(f"saved_html={args.save_html}", file=sys.stderr)


class BrowserSourceFetcher:
    """Optional Playwright fallback. Uses a real browser profile when requests+cookie is blocked."""

    def __init__(self, profile_dir: str, headless: bool = False, slow_mo: int = 0):
        self.profile_dir = str(Path(profile_dir))
        self.headless = headless
        self.slow_mo = slow_mo
        self._pw = None
        self._context = None
        self._page = None

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise RuntimeError(
                "Playwright is not installed. Run: pip install playwright && python -m playwright install chromium"
            ) from exc
        self._pw = sync_playwright().start()
        Path(self.profile_dir).mkdir(parents=True, exist_ok=True)
        self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=self.profile_dir,
            headless=self.headless,
            slow_mo=self.slow_mo,
            viewport={"width": 1280, "height": 900},
            user_agent=USER_AGENT,
            locale="en-US",
        )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._context:
            self._context.close()
        if self._pw:
            self._pw.stop()

    @property
    def page(self):
        if self._page is None:
            raise RuntimeError("browser page is not initialized")
        return self._page

    def fetch_source(self, url: str, save_html: str = "") -> Tuple[str, str]:
        page = self.page
        notes: List[str] = []
        try:
            for w in warmup_urls_for_submission(url)[:2]:
                try:
                    page.goto(w, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(800)
                    notes.append(f"browser warmup ok url={page.url}")
                    break
                except Exception as exc:
                    notes.append(f"browser warmup failed {w}: {exc}")

            last_html = ""
            for u in submission_url_variants(url):
                try:
                    page.goto(u, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(1200)
                    last_html = page.content()
                    code = extract_source_code_from_html(last_html)
                    if code:
                        if code.strip() and code.strip() != "N/A":
                            return code, ""
                        notes.append("browser source node empty or N/A")
                    else:
                        notes.append(f"browser source node not found final_url={page.url} title={page.title()}")
                except Exception as exc:
                    notes.append(f"browser goto failed {u}: {exc}")
            if save_html and last_html:
                Path(save_html).write_text(last_html, encoding="utf-8")
                notes.append(f"saved_html={save_html}")
            return "", " | ".join(notes)
        except Exception as exc:
            return "", f"browser fetch failed: {exc}"


def cmd_login_browser(args: argparse.Namespace) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        raise RuntimeError(
            "Playwright is not installed. Run: pip install playwright && python -m playwright install chromium"
        ) from exc

    profile_dir = str(Path(args.browser_profile))
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            headless=False,
            viewport={"width": 1280, "height": 900},
            user_agent=USER_AGENT,
            locale="en-US",
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(CF_BASE + "/enter", wait_until="domcontentloaded")
        print("A browser window is open. Log in to Codeforces there, then return here and press Enter.", file=sys.stderr)
        input()
        page.goto(CF_BASE + "/settings/general", wait_until="domcontentloaded")
        print(f"final_url={page.url}; title={page.title()}", file=sys.stderr)
        context.close()


def cmd_debug_source_browser(args: argparse.Namespace) -> None:
    with BrowserSourceFetcher(profile_dir=args.browser_profile, headless=args.headless) as fetcher:
        code, note = fetcher.fetch_source(args.submission_url, save_html=args.save_html)
        print(f"source_found={'yes' if code else 'no'} length={len(code)}", file=sys.stderr)
        if note:
            print(note, file=sys.stderr)
        if code and args.print_code:
            print(code)


def cmd_parse_local_source(args: argparse.Namespace) -> None:
    text = Path(args.html_file).read_text(encoding=args.encoding)
    code = extract_source_code_from_html(text)
    print(f"source_found={'yes' if code else 'no'} length={len(code)}", file=sys.stderr)
    if args.out:
        Path(args.out).write_text(code, encoding="utf-8")
        print(f"saved_code={args.out}", file=sys.stderr)
    else:
        print(code)


def cmd_crawl(args: argparse.Namespace) -> None:
    cookie = read_cookie_from_args(cookie=args.cookie, cookie_file=args.cookie_file)
    extra_headers = read_headers_from_args(getattr(args, "headers_file", ""), getattr(args, "curl_file", ""))
    if not cookie and extra_headers.get("Cookie"):
        cookie = extra_headers["Cookie"]
    if extra_headers:
        print("Extra headers loaded: " + ", ".join(sorted(extra_headers.keys())), file=sys.stderr)
    session = cf_session(cookie=cookie, extra_headers=extra_headers)
    if cookie:
        print(f"Cookie loaded: {len(cookie)} characters, {cookie.count('=')} key/value markers", file=sys.stderr)
    else:
        print("No cookie loaded. Source code for other users may be unavailable.", file=sys.stderr)
    handles = resolve_handles(args)

    rows: List[Dict[str, Any]] = []
    serial = args.start_index
    allowed_languages = args.languages.split(",") if args.languages else []

    browser_fetcher = None
    use_browser = getattr(args, "use_browser", False)
    if use_browser and not args.no_fetch_source:
        browser_fetcher = BrowserSourceFetcher(profile_dir=args.browser_profile, headless=args.headless)
        browser_fetcher.__enter__()
        print(f"Using Playwright browser profile: {args.browser_profile}", file=sys.stderr)

    try:
        for handle in handles:
            print((f"Fetching latest {args.scan_count} submissions for {handle} ..." if args.scan_count and args.scan_count > 0 else f"Fetching all submissions for {handle} ..."), file=sys.stderr)
            try:
                submissions = api_get_user_submissions(
                    session=session,
                    handle=handle,
                    scan_count=args.scan_count,
                    include_sources=args.include_sources_api,
                    api_page_size=args.api_page_size,
                    api_sleep=args.api_sleep,
                )
            except Exception as exc:
                print(f"SKIP handle {handle}: {exc}", file=sys.stderr)
                continue

            handle_count = 0
            for sub in submissions:
                if not is_failed_submission(sub):
                    continue
                language = sub.get("programmingLanguage", "")
                if not lang_is_supported(language, allowed_languages):
                    continue
                case_id = f"{args.case_prefix}-{serial:03d}"
                row = submission_to_row(
                    sub=sub,
                    handle=handle,
                    case_id=case_id,
                    session=session,
                    fetch_source=(not args.no_fetch_source and not use_browser),
                    fetch_statement=args.fetch_statements,
                    source_sleep=args.page_sleep,
                    statement_sleep=args.page_sleep,
                    requirement_mode="statement" if args.fetch_statements else "name",
                )
                if browser_fetcher is not None:
                    code, note = browser_fetcher.fetch_source(row["submission_url"])
                    if code:
                        row["code"] = code
                    if note:
                        old = row.get("crawl_note", "")
                        row["crawl_note"] = (old + "；" if old else "") + note

                rows.append(row)
                handle_count += 1
                print(
                    f"{case_id}: {handle} {row['verdict']} {row['language']} {row['problem_name']} "
                    f"code={'yes' if row['code'] else 'no'}",
                    file=sys.stderr,
                )
                serial += 1
                if args.max_cases and handle_count >= args.max_cases:
                    break
    finally:
        if browser_fetcher is not None:
            browser_fetcher.__exit__(None, None, None)

    write_excel(rows, Path(args.out))
    print(f"Wrote {len(rows)} cases from {len(handles)} handle(s) to {args.out}", file=sys.stderr)


def cmd_to_jsonl(args: argparse.Namespace) -> None:
    cases, lines = excel_to_jsonl(Path(args.input), Path(args.out), allow_incomplete=args.allow_incomplete)
    print(f"Wrote {lines} lines from {cases} cases to {args.out}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Codeforces failed submissions dataset tools")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check-cookie", help="check whether the cookie really logs in to Codeforces")
    check.add_argument("--cookie", default="", help="Codeforces Cookie header; keep it private")
    check.add_argument("--cookie-file", default="", help="local text file containing your Codeforces Cookie header")
    check.add_argument("--headers-file", default="", help="optional DevTools request headers text file; may include Cookie")
    check.add_argument("--curl-file", default="", help="optional DevTools Copy as cURL text file; may include Cookie")
    check.set_defaults(func=cmd_check_cookie)

    dbg = sub.add_parser("debug-source", help="debug one submission page and show why source was not parsed")
    dbg.add_argument("--submission-url", required=True, help="a Codeforces submission URL visible in your browser")
    dbg.add_argument("--cookie", default="", help="Codeforces Cookie header; keep it private")
    dbg.add_argument("--cookie-file", default="", help="local text file containing your Codeforces Cookie header")
    dbg.add_argument("--headers-file", default="", help="optional DevTools request headers text file from the successful browser submission request")
    dbg.add_argument("--curl-file", default="", help="optional DevTools Copy as cURL text file from the successful browser submission request")
    dbg.add_argument("--page-sleep", type=float, default=2.1)
    dbg.add_argument("--no-warmup", action="store_true", help="do not visit contest/status page before fetching submission")
    dbg.add_argument("--print-code", action="store_true", help="print parsed source code to stdout")
    dbg.add_argument("--save-html", default="", help="save final fetched HTML when source is not found")
    dbg.add_argument("--save-all-html", default="", help="save every attempted response HTML into this directory for diagnosis")
    dbg.set_defaults(func=cmd_debug_source)

    login_browser = sub.add_parser("login-browser", help="open a real browser and save a logged-in Codeforces profile for Playwright mode")
    login_browser.add_argument("--browser-profile", default=".cf_browser_profile", help="directory for Playwright persistent browser profile")
    login_browser.set_defaults(func=cmd_login_browser)

    dbg_browser = sub.add_parser("debug-source-browser", help="debug one submission using a real browser profile instead of raw requests")
    dbg_browser.add_argument("--submission-url", required=True)
    dbg_browser.add_argument("--browser-profile", default=".cf_browser_profile")
    dbg_browser.add_argument("--headless", action="store_true")
    dbg_browser.add_argument("--print-code", action="store_true")
    dbg_browser.add_argument("--save-html", default="")
    dbg_browser.set_defaults(func=cmd_debug_source_browser)

    parse_local = sub.add_parser("parse-local-source", help="parse a saved Codeforces submission HTML file and extract source code")
    parse_local.add_argument("html_file", help="saved HTML file containing <pre id='program-source-text'>")
    parse_local.add_argument("--encoding", default="utf-8")
    parse_local.add_argument("--out", default="", help="write parsed code to this file instead of stdout")
    parse_local.set_defaults(func=cmd_parse_local_source)

    crawl = sub.add_parser("crawl", help="crawl failed Codeforces submissions and write an editable Excel file")
    crawl.add_argument("--handle", default="", help="one Codeforces handle to crawl")
    crawl.add_argument("--handles", default="", help="comma-separated Codeforces handles to crawl, e.g. tourist,Petr")
    crawl.add_argument("--handles-file", default="", help="text file with one Codeforces handle per line")
    crawl.add_argument("--scan-count", type=int, default=0, help="how many latest submissions to scan; 0 means all available submissions")
    crawl.add_argument("--max-cases", type=int, default=0, help="max failed cases to write per handle; 0 means unlimited")
    crawl.add_argument("--api-page-size", type=int, default=1000, help="API page size used when --scan-count 0 fetches all submissions")
    crawl.add_argument("--api-sleep", type=float, default=2.1, help="seconds to sleep between API pages when --scan-count 0")
    crawl.add_argument("--out", default="cf_failed_submissions.xlsx", help="output .xlsx path")
    crawl.add_argument("--case-prefix", default="train", help="case id prefix, e.g. train -> train-001")
    crawl.add_argument("--start-index", type=int, default=1, help="starting number for case_id")
    crawl.add_argument(
        "--languages",
        default="GNU C++,C++,Python,PyPy",
        help="comma-separated language tokens to keep; empty means all languages",
    )
    crawl.add_argument(
        "--page-sleep",
        type=float,
        default=2.1,
        help="delay between scraped HTML pages; Codeforces API limit is 1 call per 2 seconds",
    )
    crawl.add_argument(
        "--no-fetch-source",
        action="store_true",
        help="do not scrape submission pages; code cells will be blank unless API provides source",
    )
    crawl.add_argument(
        "--fetch-statements",
        action="store_true",
        help="also scrape full problem statements; slower but gives better requirement text",
    )
    crawl.add_argument(
        "--include-sources-api",
        action="store_true",
        help="ask API for includeSources=true; only available for your own account / permitted requests",
    )
    crawl.add_argument(
        "--cookie",
        default="",
        help="optional Codeforces Cookie header for pages you are allowed to view; keep it private",
    )
    crawl.add_argument(
        "--cookie-file",
        default="",
        help="local text file containing your Codeforces Cookie header; safer than typing --cookie directly",
    )
    crawl.add_argument(
        "--headers-file",
        default="",
        help="optional DevTools request headers text file from a successful submission-source request",
    )
    crawl.add_argument(
        "--curl-file",
        default="",
        help="optional DevTools Copy as cURL text file from a successful submission-source request",
    )
    crawl.set_defaults(func=cmd_crawl)

    conv = sub.add_parser("to-jsonl", help="convert filled Excel file to 7-field JSONL")
    conv.add_argument("--input", required=True, help="filled .xlsx path")
    conv.add_argument("--out", default="field_value_train.jsonl", help="output .jsonl path")
    conv.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="write rows even if some answer cells are blank; default skips incomplete rows",
    )
    conv.set_defaults(func=cmd_to_jsonl)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
