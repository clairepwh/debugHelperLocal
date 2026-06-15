from __future__ import annotations

import html
import os
import re
import sqlite3
from datetime import datetime
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs


BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "cases.db"
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"


def init_db() -> None:
    with sqlite3.connect(DATABASE) as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                filename TEXT NOT NULL,
                language TEXT NOT NULL,
                requirement TEXT NOT NULL,
                code TEXT NOT NULL,
                error_message TEXT NOT NULL,
                status TEXT NOT NULL,
                categories TEXT NOT NULL,
                summary TEXT NOT NULL
            )
            """
        )


def detect_language(filename: str) -> str | None:
    suffix = Path(filename).suffix.lower()
    if suffix == ".cpp":
        return "C++"
    if suffix == ".py":
        return "Python"
    return None


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def add_result(results: list[dict], category: str, reason: str, suggestion: str, confidence: int) -> None:
    results.append(
        {
            "category": category,
            "reason": reason,
            "suggestion": suggestion,
            "confidence": max(1, min(confidence, 100)),
        }
    )


def is_wa_message(error_message: str) -> bool:
    return bool(re.search(r"\bwa\b|wrong answer|答案錯誤", error_message.lower()))


def line_hint(code: str, pattern: str, flags: int = 0) -> str:
    for line_no, line in enumerate(code.splitlines(), 1):
        if re.search(pattern, line, flags):
            stripped = line.strip()
            if len(stripped) > 90:
                stripped = stripped[:87] + "..."
            return f"第 {line_no} 行附近：`{stripped}`"
    return ""


def analyze_oj_result(error_message: str, requirement: str, results: list[dict]) -> None:
    text = f"{error_message}\n{requirement}".lower()

    if re.search(r"\bce\b|compile error|編譯錯誤", text):
        add_result(
            results,
            "編譯錯誤",
            "程式沒有通過編譯，常見原因包含語法錯誤、型別錯誤、缺少標頭檔或變數未宣告。",
            "先從編譯器顯示的第一個錯誤開始檢查，因為後面的錯誤可能是連鎖反應。",
            86,
        )

    if re.search(r"\bre\b|runtime error|執行錯誤", text):
        add_result(
            results,
            "執行錯誤",
            "程式在執行時中斷，可能原因包含陣列越界、除以零、遞迴過深或非法記憶體存取。",
            "檢查索引範圍、除法分母、遞迴終止條件，以及空資料或極端測資。",
            84,
        )

    if re.search(r"\btle\b|time limit|超時", text):
        add_result(
            results,
            "無限迴圈或效率不足",
            "程式執行時間過長，可能是迴圈沒有結束，也可能是演算法複雜度太高。",
            "先確認迴圈條件會改變，再依照資料範圍評估是否需要更有效率的做法。",
            84,
        )


def analyze_requirement(code: str, requirement: str, results: list[dict]) -> None:
    if not requirement.strip():
        return

    lower_requirement = requirement.lower()
    lower_code = code.lower()

    if re.search(r"多筆|多組|直到 eof|until eof|multiple", lower_requirement):
        handles_eof = re.search(r"while\s*\(\s*cin|while\s+.*input|sys\.stdin|while\s+getline", lower_code)
        if not handles_eof and lower_code.count("cin") <= 1 and lower_code.count("input(") <= 1:
            add_result(
                results,
                "需求符合度問題",
                "需求描述提到可能有多筆資料或讀到 EOF，但程式看起來只讀取一次輸入。",
                "如果題目有多筆測資，C++ 可用 while (cin >> ...)；Python 可用 for line in sys.stdin 或依照題目給定的筆數迴圈。",
                84,
            )

    if re.search(r"小數點|四捨五入|decimal|precision", lower_requirement):
        if not re.search(r"setprecision|printf|round|format|\.\d+f", lower_code):
            add_result(
                results,
                "輸出格式錯誤",
                "需求描述提到小數輸出格式，但程式沒有明顯設定輸出精度。",
                "依照題目要求設定小數位數，例如 C++ 使用 fixed 與 setprecision，Python 使用格式化輸出。",
                82,
            )

    if re.search(r"資料範圍|constraint|10\^5|100000", lower_requirement):
        if re.search(r"for\s*\([^)]*\).*for\s*\(", code, re.S) or re.search(r"for .+:\s*\n\s+for ", code):
            add_result(
                results,
                "效率不足",
                "需求描述中的資料範圍可能較大，而程式出現巢狀迴圈，可能導致超時。",
                "根據資料範圍估計時間複雜度，必要時改用排序、雜湊表、前綴和等方法。",
                74,
            )


def analyze_cpp(code: str, error_message: str, requirement: str, results: list[dict]) -> None:
    lower_error = error_message.lower()
    lower_code = code.lower()

    if "expected ';'" in lower_error or "expected initializer" in lower_error:
        add_result(
            results,
            "語法錯誤",
            "錯誤訊息顯示程式缺少必要符號，常見原因是前一行少寫分號或括號沒有配對。",
            "檢查錯誤行與前一行，確認分號、小括號與大括號是否完整。",
            92,
        )

    if "was not declared" in lower_error or "undeclared" in lower_error:
        add_result(
            results,
            "變數未宣告",
            "程式使用了尚未宣告的變數、函式，或名稱拼錯。",
            "檢查錯誤訊息指出的名稱是否已宣告，並確認大小寫、拼字與作用範圍。",
            92,
        )

    if "no match for" in lower_error or "cannot convert" in lower_error:
        add_result(
            results,
            "型別錯誤",
            "程式可能把不相容的型別拿來運算、指定或當作函式參數。",
            "檢查變數型別、函式回傳值與參數型別，必要時修改型別或加入明確轉型。",
            86,
        )

    if re.search(r"\[[^\]]+\]", code) and re.search(r"<=\s*\w+", code):
        hint = line_hint(code, r"<=\s*\w+")
        add_result(
            results,
            "陣列越界",
            f"程式有使用陣列或字串索引，且迴圈條件出現 <=，可能多跑到超出範圍的位置。{hint}",
            "若陣列長度為 n，通常索引是 0 到 n-1，請檢查是否應將 i <= n 改為 i < n。",
            86,
        )

    if re.search(r"\bint\b", code) and re.search(r"10\^?9|1000000000|資料範圍|範圍", requirement):
        hint = line_hint(code, r"\bint\b")
        add_result(
            results,
            "整數溢位",
            f"需求描述或程式中出現較大的資料範圍，而程式仍使用 int，可能無法存放計算結果。{hint}",
            "檢查會累加、相乘或儲存大數的變數，必要時改用 long long。",
            82,
        )

    if "while" in lower_code and not re.search(r"(break|\+\+|--|\+=|-=)", code):
        add_result(
            results,
            "無限迴圈",
            "程式中有 while 迴圈，但不明顯有更新條件或跳出迴圈的敘述。",
            "確認 while 迴圈內是否會改變判斷條件，或在適當時機使用 break。",
            62,
        )

    if re.search(r"cout\s*<<\s*['\"]", code) and re.search(r"請輸入|輸入|answer|答案|output", lower_code):
        hint = line_hint(code, r"cout\s*<<\s*['\"]")
        add_result(
            results,
            "輸出格式錯誤",
            f"程式可能輸出了題目沒有要求的提示文字，Online Judge 會把這些字也拿去比對。{hint}",
            "把提示文字移除，只輸出題目要求的答案。例如不要輸出「請輸入：」或「答案是」。",
            88,
        )

    if re.search(r"if\s*\([^)]*[^=!<>]=[^=][^)]*\)", code):
        hint = line_hint(code, r"if\s*\([^)]*[^=!<>]=[^=][^)]*\)")
        add_result(
            results,
            "判斷式錯誤",
            f"if 條件中疑似使用了指定運算子 =，這會把值塞進變數，而不是比較兩者是否相等。{hint}",
            "如果你要比較是否相等，請使用 ==；只有在刻意賦值時才在條件中使用 =。",
            84,
        )

    uninit_match = re.search(r"\b(?:int|long long|float|double)\s+([a-zA-Z_]\w*)\s*;", code)
    if uninit_match and re.search(rf"\b{re.escape(uninit_match.group(1))}\s*\+=", code):
        hint = line_hint(code, rf"\b{re.escape(uninit_match.group(1))}\s*;")
        add_result(
            results,
            "初始化錯誤",
            f"變數 {uninit_match.group(1)} 宣告後沒有給初始值，後面又拿來累加，可能導致答案不固定。{hint}",
            f"若 {uninit_match.group(1)} 是總和或計數器，宣告時先設成 0，例如 {uninit_match.group(1)} = 0。",
            83,
        )

    if re.search(r"平均|小數|除法|average|decimal", requirement.lower()) and re.search(r"\bint\b", code) and "/" in code:
        hint = line_hint(code, r"/")
        add_result(
            results,
            "整數除法錯誤",
            f"需求可能需要小數結果，但 C++ 中兩個 int 相除會先做整數除法，小數部分會被捨去。{hint}",
            "將其中一個數轉成 double，例如 1.0 * a / b，或把相關變數改成 double。",
            80,
        )


def analyze_python(code: str, error_message: str, results: list[dict]) -> None:
    lower_error = error_message.lower()
    lower_code = code.lower()

    if "syntaxerror" in lower_error or "invalid syntax" in lower_error:
        add_result(
            results,
            "語法錯誤",
            "Python 回報語法錯誤，常見原因包含冒號、括號、引號或縮排不正確。",
            "檢查錯誤行與前一行，特別注意 if、for、while、def 後面是否有冒號。",
            92,
        )

    if "nameerror" in lower_error or "is not defined" in lower_error:
        add_result(
            results,
            "變數未宣告",
            "程式使用了尚未定義的變數或函式，也可能是拼字或大小寫不一致。",
            "確認錯誤訊息指出的名稱是否在使用前已賦值或定義。",
            91,
        )

    if "typeerror" in lower_error:
        add_result(
            results,
            "型別錯誤",
            "程式可能把不相容的資料型態拿來運算，或函式參數數量、型態不符合。",
            "檢查 input 讀入後是否需要轉成 int 或 float，並確認函式呼叫方式正確。",
            88,
        )

    if "indexerror" in lower_error or "list index out of range" in lower_error:
        add_result(
            results,
            "陣列越界",
            "程式存取串列、字串或陣列時，索引超出了可用範圍。",
            "檢查迴圈範圍與資料長度，確認索引是否介於 0 到 len(x)-1。",
            90,
        )

    if "zerodivisionerror" in lower_error:
        add_result(
            results,
            "除以零",
            "程式執行除法或取餘數時，分母可能為 0。",
            "在除法前加入判斷，確認分母不是 0，或依題目要求處理分母為 0 的情況。",
            92,
        )

    if re.search(r"while\s+true\s*:", lower_code) and "break" not in lower_code:
        add_result(
            results,
            "無限迴圈",
            "程式使用 while True，但沒有明顯的 break 條件。",
            "確認迴圈內是否有在符合條件時 break，或改成明確的 while 條件。",
            70,
        )

    if re.search(r"input\s*\(\s*['\"]", code):
        hint = line_hint(code, r"input\s*\(\s*['\"]")
        add_result(
            results,
            "輸出格式錯誤",
            f"Python 的 input('提示文字') 會先輸出提示文字，Online Judge 通常會因此判定格式錯誤。{hint}",
            "在 Online Judge 題目中請改成 input()，不要在括號內放提示文字。",
            88,
        )

    if re.search(r"for\s+\w+\s+in\s+range\s*\([^)]*\+\s*1\s*\)", code) and re.search(r"\[[^\]]+\]", code):
        hint = line_hint(code, r"range\s*\([^)]*\+\s*1\s*\)")
        add_result(
            results,
            "陣列越界",
            f"程式使用 range(... + 1) 搭配串列或字串索引，可能多跑一格。{hint}",
            "若資料長度是 n，索引通常只到 n-1，請確認 range(n + 1) 是否應改成 range(n)。",
            82,
        )

    assign_match = re.search(r"^([a-zA-Z_]\w*)\s*=\s*0\s*$", code, re.M)
    if assign_match and re.search(rf"\b{re.escape(assign_match.group(1))}\s*/\s*\w+", code) and re.search(r"小數|平均|average|decimal", code + error_message, re.I):
        add_result(
            results,
            "小數格式錯誤",
            "程式可能需要輸出小數，但目前沒有看到明確的格式化輸出。",
            "若題目要求固定小數位數，可使用 f'{ans:.2f}' 這類格式化方式。",
            72,
        )


def merge_results(results: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for item in results:
        category = item["category"]
        if category not in best or item["confidence"] > best[category]["confidence"]:
            best[category] = item
    return sorted(best.values(), key=lambda item: item["confidence"], reverse=True)


def analyze_code(language: str, code: str, error_message: str, requirement: str) -> list[dict]:
    results: list[dict] = []
    analyze_oj_result(error_message, requirement, results)
    analyze_requirement(code, requirement, results)

    if language == "C++":
        analyze_cpp(code, error_message, requirement, results)
    elif language == "Python":
        analyze_python(code, error_message, results)

    if is_wa_message(error_message) and not results:
        add_result(
            results,
            "WA 線索不足",
            "目前只知道 Online Judge 回傳 WA，但程式碼中沒有掃到明顯的格式、邊界、型別或迴圈線索。",
            "建議補上題目敘述、輸入輸出格式、資料範圍和一組你覺得應該正確但輸出錯誤的測資，系統才能進一步判斷是哪一類問題。",
            40,
        )

    if not results:
        add_result(
            results,
            "尚未能完整判斷",
            "目前錯誤訊息與程式碼特徵沒有符合已建立的規則。",
            "建議補充完整錯誤訊息、程式目標、輸入輸出格式與範例測資，並檢查錯誤發生前後的程式區塊。",
            35,
        )

    return merge_results(results)


def save_case(filename: str, language: str, requirement: str, code: str, error_message: str, results: list[dict]) -> None:
    categories = "、".join(item["category"] for item in results)
    status = "待確認" if results[0]["category"] == "尚未能完整判斷" else "已分析"
    summary = results[0]["reason"]

    with sqlite3.connect(DATABASE) as db:
        db.execute(
            """
            INSERT INTO cases (
                created_at, filename, language, requirement, code,
                error_message, status, categories, summary
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                filename,
                language,
                requirement,
                code,
                error_message,
                status,
                categories,
                summary,
            ),
        )


def find_similar_cases(error_message: str, requirement: str, code: str) -> list[sqlite3.Row]:
    with sqlite3.connect(DATABASE) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT id, created_at, filename, language, requirement, error_message, categories, summary
            FROM cases
            ORDER BY id DESC
            LIMIT 80
            """
        ).fetchall()

    query = f"{error_message}\n{requirement}\n{code[:800]}"
    scored = []
    for row in rows:
        target = f"{row['error_message']}\n{row['requirement']}\n{row['summary']}"
        score = SequenceMatcher(None, query.lower(), target.lower()).ratio()
        if score >= 0.28:
            scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in scored[:3]]


def recent_cases() -> list[sqlite3.Row]:
    with sqlite3.connect(DATABASE) as db:
        db.row_factory = sqlite3.Row
        return db.execute(
            """
            SELECT created_at, filename, language, status, categories
            FROM cases
            ORDER BY id DESC
            LIMIT 8
            """
        ).fetchall()


def parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    match = re.search(r"boundary=(.+)", content_type)
    if not match:
        return {}, {}

    boundary = match.group(1).strip().strip('"').encode()
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}

    for part in body.split(b"--" + boundary):
        part = part.strip(b"\r\n")
        if not part or part == b"--" or b"\r\n\r\n" not in part:
            continue

        raw_headers, content = part.split(b"\r\n\r\n", 1)
        headers = raw_headers.decode("utf-8", errors="replace")
        content = content.rstrip(b"\r\n")

        name_match = re.search(r'name="([^"]+)"', headers)
        if not name_match:
            continue

        name = name_match.group(1)
        filename_match = re.search(r'filename="([^"]*)"', headers)
        if filename_match:
            files[name] = (Path(filename_match.group(1)).name, content)
        else:
            fields[name] = content.decode("utf-8", errors="replace")

    return fields, files


def build_results_html(results: list[dict]) -> str:
    return "".join(
        f"""
        <article class="result">
          <div class="result-head">
            <h3>{esc(item["category"])}</h3>
            <span>{esc(item["confidence"])}%</span>
          </div>
          <p><strong>可能原因：</strong>{esc(item["reason"])}</p>
          <p><strong>建議修改：</strong>{esc(item["suggestion"])}</p>
        </article>
        """
        for item in results
    )


def build_similar_html(rows: list[sqlite3.Row]) -> str:
    if not rows:
        return ""
    items = "".join(
        f"""
        <article class="case">
          <div class="case-title">#{esc(row["id"])} {esc(row["filename"])} / {esc(row["language"])}</div>
          <p>{esc(row["summary"])}</p>
          <small>{esc(row["categories"])} · {esc(row["created_at"])}</small>
        </article>
        """
        for row in rows
    )
    return f'<h3 class="subheading">相關案例參考</h3><div class="case-list">{items}</div>'


def build_recent_html() -> str:
    rows = recent_cases()
    if not rows:
        return '<p class="muted">目前尚未有案例。</p>'

    trs = "".join(
        f"""
        <tr>
          <td>{esc(row["created_at"])}</td>
          <td>{esc(row["filename"])}</td>
          <td>{esc(row["language"])}</td>
          <td>{esc(row["status"])}</td>
          <td>{esc(row["categories"])}</td>
        </tr>
        """
        for row in rows
    )
    return f"""
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>時間</th>
            <th>檔案</th>
            <th>語言</th>
            <th>狀態</th>
            <th>錯誤類型</th>
          </tr>
        </thead>
        <tbody>{trs}</tbody>
      </table>
    </div>
    """


def render_page(
    error: str = "",
    filename: str = "",
    language: str = "",
    results: list[dict] | None = None,
    similar_cases: list[sqlite3.Row] | None = None,
) -> bytes:
    template = Template(TEMPLATE_PATH.read_text(encoding="utf-8"))
    has_result = results is not None

    result_html = '<div class="empty"><p>分析結果會顯示在這裡。</p></div>'
    if has_result:
        result_html = f"""
        <div class="meta">
          <span>{esc(filename)}</span>
          <span>{esc(language)}</span>
        </div>
        <div class="result-list">{build_results_html(results or [])}</div>
        {build_similar_html(similar_cases or [])}
        """

    page = template.safe_substitute(
        error_html=f'<div class="alert">{esc(error)}</div>' if error else "",
        result_html=result_html,
        recent_html=build_recent_html(),
    )
    return page.encode("utf-8")


class DebugHelperHandler(BaseHTTPRequestHandler):
    def send_bytes(self, content: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        if self.path == "/style.css":
            self.send_bytes((BASE_DIR / "static" / "style.css").read_bytes(), "text/css; charset=utf-8")
            return
        self.send_bytes(render_page())

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        content_type = self.headers.get("Content-Type", "")
        body = self.rfile.read(length)

        if "multipart/form-data" in content_type:
            fields, files = parse_multipart(body, content_type)
        else:
            parsed = parse_qs(body.decode("utf-8", errors="replace"))
            fields = {key: values[0] for key, values in parsed.items()}
            files = {}

        file_info = files.get("code_file")
        error_message = fields.get("error_message", "").strip()
        requirement = fields.get("requirement", "").strip()

        if not file_info or not file_info[0]:
            self.send_bytes(render_page(error="請上傳 .cpp 或 .py 程式碼檔案。"))
            return

        filename, raw_code = file_info
        language = detect_language(filename)
        if language is None:
            self.send_bytes(render_page(error="檔案格式不符合規定，請上傳 .cpp 或 .py 檔案。"))
            return

        if not error_message:
            self.send_bytes(render_page(error="請輸入錯誤訊息或 Online Judge 結果。"))
            return

        try:
            code = raw_code.decode("utf-8")
        except UnicodeDecodeError:
            code = raw_code.decode("big5", errors="replace")

        results = analyze_code(language, code, error_message, requirement)
        similar_cases = find_similar_cases(error_message, requirement, code)
        save_case(filename, language, requirement, code, error_message, results)
        self.send_bytes(render_page(filename=filename, language=language, results=results, similar_cases=similar_cases))


def main() -> None:
    init_db()
    port = int(os.environ.get("PORT", "5000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), DebugHelperHandler)
    print(f"Server started: http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
