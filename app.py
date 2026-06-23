from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import ssl
import certifi
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs


BASE_DIR = Path(__file__).resolve().parent

DATABASE = Path(os.environ.get("DATABASE_PATH", str(BASE_DIR / "cases.db")))

TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
SOURCES_TEMPLATE_PATH = BASE_DIR / "templates" / "sources.html"

DEFAULT_AI_PROVIDER = os.environ.get("AI_PROVIDER", "local").strip().lower()

LOCAL_MODEL_URL = (
    os.environ.get("LOCAL_MODEL_URL")
    or os.environ.get("MODEL_API_URL")
    or "http://127.0.0.1:8001/analyze"
)
LOCAL_MODEL_TIMEOUT = int(os.environ.get("LOCAL_MODEL_TIMEOUT", "180"))
DEFAULT_AI_MODEL = os.environ.get("AI_MODEL", "debug-helper-local")

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

CLAUDE_API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-3-5-haiku-latest")

def connect_db() -> sqlite3.Connection:
    db = sqlite3.connect(DATABASE, timeout=5)
    db.execute("PRAGMA busy_timeout = 5000")
    db.execute("PRAGMA journal_mode = WAL")
    return db


def init_db() -> None:
    with connect_db() as db:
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
                summary TEXT NOT NULL,
                training_input_json TEXT NOT NULL DEFAULT '',
                model_output_json TEXT NOT NULL DEFAULT '',
                target_output_json TEXT NOT NULL DEFAULT '',
                fixed_code TEXT NOT NULL DEFAULT '',
                user_note TEXT NOT NULL DEFAULT '',
                approved_for_training INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        ensure_training_columns(db)


def ensure_training_columns(db: sqlite3.Connection) -> None:
    columns = {
        row[1]
        for row in db.execute("PRAGMA table_info(cases)").fetchall()
    }
    migrations = {
        "training_input_json": "ALTER TABLE cases ADD COLUMN training_input_json TEXT NOT NULL DEFAULT ''",
        "model_output_json": "ALTER TABLE cases ADD COLUMN model_output_json TEXT NOT NULL DEFAULT ''",
        "target_output_json": "ALTER TABLE cases ADD COLUMN target_output_json TEXT NOT NULL DEFAULT ''",
        "fixed_code": "ALTER TABLE cases ADD COLUMN fixed_code TEXT NOT NULL DEFAULT ''",
        "user_note": "ALTER TABLE cases ADD COLUMN user_note TEXT NOT NULL DEFAULT ''",
        "approved_for_training": "ALTER TABLE cases ADD COLUMN approved_for_training INTEGER NOT NULL DEFAULT 0",
    }
    for column, sql in migrations.items():
        if column not in columns:
            db.execute(sql)


def detect_language(filename: str) -> str | None:
    suffix = Path(filename).suffix.lower()
    if suffix == ".cpp":
        return "C++"
    if suffix == ".py":
        return "Python"
    return None


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_inline_code(value: object) -> str:
    text = str(value)
    parts = re.split(r"(`[^`]+`)", text)
    rendered = []
    for part in parts:
        if len(part) >= 2 and part.startswith("`") and part.endswith("`"):
            rendered.append(f"<code>{esc(part[1:-1])}</code>")
        else:
            rendered.append(esc(part))
    return "".join(rendered)


def add_clue(
    clues: list[dict],
    clue_type: str,
    evidence: str,
    hypothesis: str,
    check: str,
    confidence: int,
    location: str = "",
) -> None:
    clues.append(
        {
            "type": clue_type,
            "evidence": evidence,
            "location": location,
            "hypothesis": hypothesis,
            "check": check,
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


def collect_common_clues(error_message: str, requirement: str, clues: list[dict]) -> None:
    text = f"{error_message}\n{requirement}".lower()

    if re.search(r"\bce\b|compile error|編譯錯誤", text):
        add_clue(
            clues,
            "compile_error",
            "錯誤訊息或需求文字包含 CE / compile error / 編譯錯誤。",
            "程式沒有通過編譯，可能與語法、型別、標頭檔或未宣告名稱有關。",
            "請 AI 優先根據錯誤訊息中的第一個錯誤，檢查對應行與前一行。",
            86,
        )

    if re.search(r"\bre\b|runtime error|執行錯誤", text):
        add_clue(
            clues,
            "runtime_error",
            "錯誤訊息或需求文字包含 RE / runtime error / 執行錯誤。",
            "程式執行時中斷，可能與陣列越界、除以零、遞迴過深或非法記憶體存取有關。",
            "請 AI 優先檢查索引範圍、除法分母、遞迴終止條件，以及空資料或極端測資。",
            84,
        )

    if re.search(r"\btle\b|time limit|超時", text):
        add_clue(
            clues,
            "time_limit",
            "錯誤訊息或需求文字包含 TLE / time limit / 超時。",
            "程式執行時間過長，可能是迴圈沒有結束或演算法複雜度太高。",
            "請 AI 比對資料範圍與程式迴圈，判斷是無限迴圈還是需要更有效率的作法。",
            84,
        )

    if is_wa_message(error_message):
        add_clue(
            clues,
            "wrong_answer",
            "錯誤訊息顯示 WA / wrong answer / 答案錯誤。",
            "程式可以執行，但輸出與標準答案不一致；可能是邏輯、邊界、格式或輸入理解問題。",
            "請 AI 不要只給通用建議，必須根據題目需求與程式碼指出最可疑的位置。",
            58,
        )


def collect_requirement_clues(language: str, code: str, requirement: str, clues: list[dict]) -> None:
    if not requirement.strip():
        return

    lower_requirement = requirement.lower()
    lower_code = code.lower()

    if re.search(r"多筆|多組|直到 eof|until eof|multiple", lower_requirement):
        handles_eof = re.search(r"while\s*\(\s*cin|while\s+.*input|sys\.stdin|while\s+getline", lower_code)
        if not handles_eof and lower_code.count("cin") <= 1 and lower_code.count("input(") <= 1:
            add_clue(
                clues,
                "multiple_cases",
                "需求描述提到多筆資料、多組資料或讀到 EOF，但程式看起來只讀取一次輸入。",
                "程式可能只處理第一筆測資，造成部分測資 WA。",
                f"請 AI 檢查這份 {language} 程式是否應該使用迴圈讀入多筆資料。",
                84,
            )

    if re.search(r"小數點|四捨五入|decimal|precision", lower_requirement):
        if not re.search(r"setprecision|printf|round|format|\.\d+f", lower_code):
            add_clue(
                clues,
                "decimal_format",
                "需求描述提到小數、四捨五入、decimal 或 precision，但程式沒有明顯設定輸出精度。",
                "輸出的小數位數或四捨五入方式可能不符合題目要求。",
                "請 AI 檢查答案型別與輸出格式，必要時建議 fixed/setprecision 或格式化字串。",
                82,
            )

    if re.search(r"資料範圍|constraint|10\^5|100000", lower_requirement):
        has_cpp_nested_loop = re.search(r"for\s*\([^)]*\).*for\s*\(", code, re.S)
        has_python_nested_loop = re.search(r"for .+:\s*\n\s+for ", code)
        if has_cpp_nested_loop or has_python_nested_loop:
            add_clue(
                clues,
                "complexity",
                "需求描述出現較大資料範圍，且程式有巢狀迴圈。",
                "時間複雜度可能過高，造成 TLE 或大型測資無法通過。",
                "請 AI 根據題目需求估計複雜度，並指出可改用的資料結構或演算法方向。",
                74,
            )


def collect_cpp_clues(code: str, error_message: str, requirement: str, clues: list[dict]) -> None:
    lower_error = error_message.lower()
    lower_code = code.lower()

    if re.search(r"hello,\s+world", requirement, re.I) and re.search(r'cout\s*<<\s*"hello,"\s*<<', code):
        add_clue(
            clues,
            "output_format",
            '題目範例要求輸出 "hello, world"，但程式輸出 "hello," 後直接接上輸入字串。',
            "逗號後少了一個空格，會使輸出變成 hello,world，與標準答案不完全相同。",
            '把 `cout << "hello," << a << endl;` 改成 `cout << "hello, " << a << endl;`。',
            96,
            line_hint(code, r'cout\s*<<\s*"hello,"\s*<<'),
        )

    if re.search(r"\bvector\s*<", code) and not re.search(r"#\s*include\s*<vector>|#\s*include\s*<bits/stdc\+\+\.h>", code):
        add_clue(
            clues,
            "cpp_undeclared_name",
            "程式使用 vector，但沒有 include <vector> 或 <bits/stdc++.h>。",
            "C++ 編譯時可能找不到 vector 型別，導致程式無法正確通過評測。",
            "在檔案開頭加入 `#include <vector>`，或改用 `#include <bits/stdc++.h>`。",
            91,
            line_hint(code, r"\bvector\s*<"),
        )

    if re.search(r"\bn\b", code) and not re.search(r"\b(?:int|long long|size_t)\s+n\b", code):
        add_clue(
            clues,
            "cpp_undeclared_name",
            "程式使用變數 n，但沒有看到 n 的宣告。",
            "像 `vector<int> v(n)` 或 `i < n` 需要先宣告並讀入 n，否則程式無法正確使用資料筆數。",
            "在建立 vector 前加入 `int n; cin >> n;`，再依照 n 讀入資料。",
            93,
            line_hint(code, r"\bn\b"),
        )

    if "expected ';'" in lower_error or "expected initializer" in lower_error:
        add_clue(
            clues,
            "cpp_syntax",
            "C++ 編譯錯誤訊息包含 expected ';' 或 expected initializer。",
            "錯誤行或前一行可能少分號、括號不配對，或宣告語法不完整。",
            "請 AI 根據錯誤訊息和程式碼附近行數指出最可能要補的符號。",
            92,
        )

    if "was not declared" in lower_error or "undeclared" in lower_error:
        add_clue(
            clues,
            "cpp_undeclared_name",
            "C++ 編譯錯誤訊息包含 was not declared 或 undeclared。",
            "程式可能使用了尚未宣告的變數、函式，或名稱拼錯。",
            "請 AI 找出錯誤訊息指出的名稱，檢查宣告位置、大小寫、拼字與作用範圍。",
            92,
        )

    if "no match for" in lower_error or "cannot convert" in lower_error:
        add_clue(
            clues,
            "cpp_type_error",
            "C++ 編譯錯誤訊息包含 no match for 或 cannot convert。",
            "程式可能把不相容的型別拿來運算、指定或當作函式參數。",
            "請 AI 檢查錯誤訊息附近的運算子、指定敘述或函式呼叫。",
            86,
        )

    if re.search(r"\[[^\]]+\]", code) and re.search(r"<=\s*\w+", code):
        add_clue(
            clues,
            "index_bound",
            "程式有使用陣列或字串索引，且迴圈條件出現 <=。",
            "如果索引從 0 開始，迴圈可能多跑到超出範圍的位置。",
            "請 AI 檢查該迴圈的索引範圍是否應從 <= 改成 <，但不要在不確定時武斷判定。",
            86,
            line_hint(code, r"<=\s*\w+"),
        )

    if re.search(r"\bint\b", code) and re.search(r"10\^?9|1000000000|資料範圍|範圍", requirement):
        add_clue(
            clues,
            "integer_overflow",
            "需求描述出現較大資料範圍，而 C++ 程式中使用 int。",
            "累加、相乘或儲存大數時可能超過 int 範圍。",
            "請 AI 檢查哪些變數會參與大數運算，必要時建議改成 long long。",
            82,
            line_hint(code, r"\bint\b"),
        )

    if "while" in lower_code and not re.search(r"(break|\+\+|--|\+=|-=)", code):
        add_clue(
            clues,
            "loop_progress",
            "C++ 程式中有 while 迴圈，但沒有明顯的 break、遞增、遞減或累加更新。",
            "while 條件可能不會改變，導致無限迴圈。",
            "請 AI 檢查 while 迴圈內是否有改變判斷條件的敘述。",
            62,
        )

    if re.search(r"cout\s*<<\s*['\"]", code) and re.search(r"請輸入|輸入|answer|答案|output", lower_code):
        add_clue(
            clues,
            "output_format",
            "C++ 程式中偵測到 cout 輸出疑似提示文字。",
            "Online Judge 可能會因為多餘輸出而 WA。",
            "請 AI 檢查該輸出是否為題目要求的一部分；若不是，建議移除。",
            88,
            line_hint(code, r"cout\s*<<\s*['\"]"),
        )

    if re.search(r"if\s*\([^)]*[^=!<>]=[^=][^)]*\)", code):
        add_clue(
            clues,
            "assignment_in_condition",
            "C++ if 條件中疑似使用單一等號 =。",
            "這可能是在條件中賦值，而不是比較是否相等。",
            "請 AI 判斷該位置是否應使用 ==，或是否為刻意賦值。",
            84,
            line_hint(code, r"if\s*\([^)]*[^=!<>]=[^=][^)]*\)"),
        )

    uninit_match = re.search(r"\b(?:int|long long|float|double)\s+([a-zA-Z_]\w*)\s*;", code)
    if uninit_match and re.search(rf"\b{re.escape(uninit_match.group(1))}\s*\+=", code):
        variable = uninit_match.group(1)
        add_clue(
            clues,
            "uninitialized_accumulator",
            f"C++ 變數 {variable} 宣告後沒有初始值，後面又使用 +=。",
            "若該變數是總和或計數器，未初始化可能導致答案不固定。",
            f"請 AI 檢查 {variable} 的用途，若是累加器，建議初始化為 0。",
            83,
            line_hint(code, rf"\b{re.escape(variable)}\s*;"),
        )

    if re.search(r"平均|小數|除法|average|decimal", requirement.lower()) and re.search(r"\bint\b", code) and "/" in code:
        add_clue(
            clues,
            "integer_division",
            "需求可能需要小數結果，且 C++ 程式中使用 int 與除法。",
            "兩個 int 相除會先做整數除法，小數部分可能被捨去。",
            "請 AI 檢查除法運算是否應轉成 double，例如 1.0 * a / b。",
            80,
            line_hint(code, r"/"),
        )


def collect_python_clues(code: str, error_message: str, requirement: str, clues: list[dict]) -> None:
    lower_error = error_message.lower()
    lower_code = code.lower()

    if "syntaxerror" in lower_error or "invalid syntax" in lower_error:
        add_clue(
            clues,
            "python_syntax",
            "Python 錯誤訊息包含 SyntaxError 或 invalid syntax。",
            "可能與冒號、括號、引號或縮排不正確有關。",
            "請 AI 檢查錯誤行與前一行，尤其是 if、for、while、def 後方是否有冒號。",
            92,
        )

    if "nameerror" in lower_error or "is not defined" in lower_error:
        add_clue(
            clues,
            "python_name_error",
            "Python 錯誤訊息包含 NameError 或 is not defined。",
            "程式可能使用了尚未定義的變數或函式，也可能是拼字或大小寫不一致。",
            "請 AI 找出錯誤訊息指出的名稱，檢查是否在使用前已賦值或定義。",
            91,
        )

    if "typeerror" in lower_error:
        add_clue(
            clues,
            "python_type_error",
            "Python 錯誤訊息包含 TypeError。",
            "程式可能把不相容的資料型態拿來運算，或函式參數數量、型態不符合。",
            "請 AI 檢查 input 讀入後是否需要轉型，並確認函式呼叫方式正確。",
            88,
        )

    if "indexerror" in lower_error or "list index out of range" in lower_error:
        add_clue(
            clues,
            "index_bound",
            "Python 錯誤訊息包含 IndexError 或 list index out of range。",
            "程式存取 list 或字串時，索引可能超出可用範圍。",
            "請 AI 檢查迴圈範圍與資料長度，確認索引是否介於 0 到 len(x)-1。",
            90,
        )

    if "zerodivisionerror" in lower_error:
        add_clue(
            clues,
            "zero_division",
            "Python 錯誤訊息包含 ZeroDivisionError。",
            "程式執行除法或取餘數時，分母可能為 0。",
            "請 AI 檢查分母來源，並判斷是否需要在除法前加入判斷。",
            92,
        )

    if re.search(r"while\s+true\s*:", lower_code) and "break" not in lower_code:
        add_clue(
            clues,
            "loop_progress",
            "Python 程式使用 while True，但沒有明顯的 break。",
            "迴圈可能無法結束，造成 TLE 或程式卡住。",
            "請 AI 檢查 while True 內是否有其他等價跳出機制；若沒有，建議補上 break 條件。",
            70,
        )

    if re.search(r"input\s*\(\s*['\"]", code):
        add_clue(
            clues,
            "output_format",
            "Python input() 中包含提示文字。",
            "Online Judge 會把提示文字也算進輸出，可能造成 WA。",
            "請 AI 檢查是否應改成沒有提示文字的 input()。",
            88,
            line_hint(code, r"input\s*\(\s*['\"]"),
        )

    if re.search(r"for\s+\w+\s+in\s+range\s*\([^)]*\+\s*1\s*\)", code) and re.search(r"\[[^\]]+\]", code):
        add_clue(
            clues,
            "index_bound",
            "Python 程式使用 range(... + 1) 搭配串列或字串索引。",
            "如果資料長度是 n，索引可能多跑到 n 而越界。",
            "請 AI 檢查該 range 是否應改成 range(n)，但要根據題意判斷。",
            82,
            line_hint(code, r"range\s*\([^)]*\+\s*1\s*\)"),
        )

    assign_match = re.search(r"^([a-zA-Z_]\w*)\s*=\s*0\s*$", code, re.M)
    if assign_match and re.search(rf"\b{re.escape(assign_match.group(1))}\s*/\s*\w+", code) and re.search(r"小數|平均|average|decimal", code + error_message + requirement, re.I):
        add_clue(
            clues,
            "decimal_format",
            "Python 程式可能需要輸出小數，但沒有看到明確格式化輸出。",
            "若題目要求固定小數位數，直接 print 可能不符合格式。",
            "請 AI 檢查題目要求的小數位數，必要時建議 f-string 格式化。",
            72,
        )


def dedupe_clues(clues: list[dict], limit: int = 8) -> list[dict]:
    seen = set()
    unique = []

    for clue in sorted(clues, key=lambda item: item["confidence"], reverse=True):
        key = (clue["type"], clue["location"], clue["evidence"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(clue)

    return unique[:limit]


def collect_rule_clues(language: str, code: str, error_message: str, requirement: str) -> list[dict]:
    clues: list[dict] = []

    collect_common_clues(error_message, requirement, clues)
    collect_requirement_clues(language, code, requirement, clues)

    if language == "C++":
        collect_cpp_clues(code, error_message, requirement, clues)
    elif language == "Python":
        collect_python_clues(code, error_message, requirement, clues)

    return dedupe_clues(clues)

def normalize_provider(value: str) -> str:
    provider = (value or "").strip().lower()

    aliases = {
        "local": "local",
        "本地模型": "local",
        "gemini": "gemini",
        "google": "gemini",
        "google gemini": "gemini",
        "claude": "claude",
        "anthropic": "claude",
        "rule": "rule",
        "rules": "rule",
        "rule_based": "rule",
        "規則": "rule",
        "只用規則": "rule",
    }

    return aliases.get(provider, DEFAULT_AI_PROVIDER)

def normalize_ai_results(raw_items: object) -> list[dict]:
    if not isinstance(raw_items, list):
        return []

    results = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "category": "AI 分析" if str(item.get("category") or "") == "目前分析狀態" else str(item.get("category") or "AI 分析"),
                "summary": str(item.get("summary") or item.get("reason") or "AI 已產生一項分析結果。"),
                "suspicious_location": str(item.get("suspicious_location") or ""),
                "reason": str(item.get("reason") or item.get("summary") or ""),
                "suggestion": str(item.get("suggestion") or ""),
                "test_case": str(item.get("test_case") or ""),
                "confidence": max(1, min(int(item.get("confidence") or 50), 100)),
            }
        )
    return [item for item in results if not is_bad_ai_result(item)]


def is_bad_ai_result(item: dict) -> bool:
    text = " ".join(str(value) for value in item.values())
    blocked_phrases = [
        "模型尚未產生可用分析",
        "本次提交已先存入資料庫",
        "target_output_json",
        "approved_for_training",
        "請 AI 不要只給通用建議",
        "直辖市",
        "可尝试",
        "尚未連接到測資",
    ]
    return any(phrase in text for phrase in blocked_phrases)


def validate_model_results(prompt_data: dict, results: list[dict]) -> list[dict]:
    if not results:
        return []

    source = f"{prompt_data.get('requirement', '')}\n{prompt_data.get('numbered_code', '')}".lower()
    validated = []
    for item in results:
        text = f"{item.get('summary', '')}\n{item.get('reason', '')}\n{item.get('suggestion', '')}\n{item.get('test_case', '')}".lower()
        code_already_sums = re.search(r"ans\s*\+=\s*v\s*\[\s*i\s*\]", source) and re.search(r"cout\s*<<\s*ans", source)
        claims_no_sum = re.search(r"沒有總和|沒有加總|未加總|沒有累加|未累加|答案沒有總和", text)
        if code_already_sums and claims_no_sum:
            continue
        validated.append(item)
    return validated


def user_facing_clue(clue: dict) -> dict | None:
    clue_type = clue["type"]
    if clue_type == "wrong_answer":
        return None

    suggestions = {
        "output_format": clue["check"],
        "multiple_cases": "確認題目是否有多筆測資；如果有，程式需要用迴圈讀到 EOF 或依照題目給定的筆數處理。",
        "decimal_format": "確認題目要求的小數位數與四捨五入方式，並使用固定格式輸出。",
        "complexity": "根據資料範圍估計時間複雜度；若資料量大，巢狀迴圈可能需要改成排序、雜湊表或前綴和等方法。",
        "index_bound": "檢查陣列、字串或 list 的索引範圍，特別是是否多跑到 n 或少處理最後一格。",
        "integer_overflow": "檢查會累加或相乘的變數，C++ 中可能需要使用 long long。",
        "integer_division": "如果題目需要小數，檢查 C++ 除法是否被 int / int 截掉小數。",
        "assignment_in_condition": "檢查 if 條件中的單一等號是否應改成 ==。",
        "uninitialized_accumulator": "檢查累加器或計數器是否有初始化為 0。",
        "loop_progress": "檢查迴圈內是否真的會改變條件或跳出，避免無限迴圈。",
        "compile_error": "先看編譯器回報的第一個錯誤，通常後面的錯誤可能是連鎖反應。",
        "runtime_error": "檢查索引越界、除以零、遞迴終止條件和空資料。",
        "time_limit": "確認是無限迴圈還是演算法複雜度太高，並用最大資料範圍估算執行時間。",
        "cpp_syntax": "檢查錯誤行和前一行是否少分號、括號或宣告語法不完整。",
        "cpp_undeclared_name": clue["check"],
        "cpp_type_error": "檢查運算、指定或函式呼叫的型別是否相容。",
        "python_syntax": "檢查錯誤行和前一行，特別是冒號、括號、引號和縮排。",
        "python_name_error": "檢查變數或函式是否在使用前已經定義。",
        "python_type_error": "檢查 input() 讀入後是否需要轉成 int 或 float。",
        "zero_division": "檢查除法或取餘數的分母是否可能為 0。",
    }

    return {
        "category": "規則初篩：" + clue_type,
        "summary": clue["hypothesis"],
        "suspicious_location": clue["location"],
        "reason": clue["evidence"],
        "suggestion": suggestions.get(clue_type, "這只是初步線索，仍需要搭配題目需求與測資確認。"),
        "test_case": "請用最小測資確認這個線索是否真的會影響輸出結果。",
        "confidence": clue["confidence"],
    }


DEBUG_AI = os.environ.get("DEBUG_AI", "1") != "0"


def log_ai_debug(message: str, **kwargs) -> None:
    if not DEBUG_AI:
        return

    safe_parts = []

    for key, value in kwargs.items():
        if key.lower() in {"api_key", "key", "token", "password"}:
            continue

        text = str(value)
        if len(text) > 500:
            text = text[:500] + "..."

        safe_parts.append(f"{key}={text}")

    if safe_parts:
        print("[AI DEBUG]", message, "|", " ".join(safe_parts))
    else:
        print("[AI DEBUG]", message)


def fallback_from_clues(
    rule_clues: list[dict],
    public_message: str = "目前線索不足，請補充題目需求、最小測資、實際輸出與正確輸出後再分析。",
    debug_message: str = "",
) -> list[dict]:
    if debug_message:
        log_ai_debug(debug_message)

    useful_clues = [
        item
        for item in (user_facing_clue(clue) for clue in rule_clues)
        if item is not None
    ]

    if useful_clues:
        return useful_clues[:3]

    return [
        {
            "category": "需要補充資訊",
            "summary": public_message,
            "suspicious_location": "尚未定位",
            "reason": "目前輸入內容不足以可靠定位具體錯誤位置。",
            "suggestion": "請補上題目完整敘述、範例輸入輸出、你的實際輸出與標準答案差異。",
            "test_case": "先使用一組最小輸入，比對實際輸出與題目要求輸出是否完全一致。",
            "confidence": 30,
        }
    ]


def serialize_similar_cases(rows: list[sqlite3.Row]) -> list[dict]:
    return [
        {
            "id": row["id"],
            "language": row["language"],
            "requirement": row["requirement"][:500],
            "error_message": row["error_message"][:500],
            "categories": row["categories"],
            "summary": row["summary"],
        }
        for row in rows
    ]


def extract_response_text(data: dict) -> str:
    if isinstance(data.get("output_text"), str):
        return data["output_text"]

    texts = []
    for item in data.get("output", []):
        for content in item.get("content", []):
            if isinstance(content.get("text"), str):
                texts.append(content["text"])
    return "\n".join(texts)


def build_ai_payload(
    language: str,
    code: str,
    error_message: str,
    requirement: str,
    rule_clues: list[dict],
    similar_cases: list[sqlite3.Row],
) -> dict:
    numbered_code = "\n".join(
        f"{line_no:>4}: {line}"
        for line_no, line in enumerate(code[:12000].splitlines(), 1)
    )
    return {
        "language": language,
        "requirement": requirement.strip() or "使用者未提供程式目標與需求描述。",
        "error_message": error_message,
        "numbered_code": numbered_code,
        "rule_clues": rule_clues,
        "similar_cases": serialize_similar_cases(similar_cases),
    }


def result_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "results": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "category": {"type": "string"},
                        "summary": {"type": "string"},
                        "suspicious_location": {"type": "string"},
                        "reason": {"type": "string"},
                        "suggestion": {"type": "string"},
                        "test_case": {"type": "string"},
                        "confidence": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                    "required": [
                        "category",
                        "summary",
                        "suspicious_location",
                        "reason",
                        "suggestion",
                        "test_case",
                        "confidence",
                    ],
                },
            }
        },
        "required": ["results"],
    }


def build_model_prompt(prompt_data: dict) -> str:
    return (
        "你是一位高中程式課助教，專門協助初學者除錯 C++ 與 Python。\n"
        "請根據程式碼、錯誤訊息、需求描述、規則式線索與相似案例，找出最可能出錯的位置與具體修正方向。\n"
        "rule_clues 只是可能線索，不一定正確；請把它當參考，不要直接照抄。\n"
        "請使用繁體中文，語氣清楚直接。不要執行程式，也不要聲稱你已實際測試。\n"
        "如果是 WA，不要回答「答案與標準答案不同」這種空話。\n"
        "欄位值必須是合法 JSON 字串；不要直接貼含雙引號的原始程式碼，請改寫成行號或文字描述。\n"
        "不要把 category 寫成「目前分析狀態」，這是系統保留給模型失敗時使用的分類。\n"
        "請只輸出 JSON，格式如下：\n"
        '{"results":[{"category":"...","summary":"...","suspicious_location":"...",'
        '"reason":"...","suggestion":"...","test_case":"...","confidence":80}]}\n\n'
        "除錯資料：\n"
        + json.dumps(prompt_data, ensure_ascii=False, indent=2)
        + "\n\n答案：\n"
    )


def parse_provider_response(data: object) -> list[dict]:
    if isinstance(data, dict):
        if "results" in data:
            results = normalize_ai_results(data.get("results"))
            if results:
                return results
        if "output_text" in data:
            parsed = extract_json_from_text(str(data["output_text"]))
            results = normalize_ai_results(parsed.get("results"))
            if results:
                return results
            return recover_json_like_results(str(data["output_text"]))
    return []


def recover_json_like_results(text: str) -> list[dict]:
    field_order = ["category", "summary", "suspicious_location", "reason", "suggestion", "test_case"]
    item: dict[str, object] = {}
    for index, field in enumerate(field_order):
        next_field = field_order[index + 1] if index + 1 < len(field_order) else "confidence"
        match = re.search(rf'"{field}"\s*:\s*"(.*?)"\s*,\s*"{next_field}"', text, re.S)
        if not match:
            continue
        value = match.group(1).replace('\\"', '"').strip()
        item[field] = value

    confidence_match = re.search(r'"confidence"\s*:\s*(\d+)', text)
    item["confidence"] = int(confidence_match.group(1)) if confidence_match else 50

    if item.get("category") and (item.get("summary") or item.get("reason")):
        return normalize_ai_results([item])
    return []


def extract_json_from_text(text: str) -> dict:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}

    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}


def ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


def post_json(
    url: str,
    payload: dict,
    timeout: int = 30,
    headers: dict | None = None,
) -> dict:
    body = json.dumps(payload).encode("utf-8")

    request_headers = {
        "Content-Type": "application/json",
    }

    if headers:
        request_headers.update(headers)

    request = urllib.request.Request(
        url,
        data=body,
        headers=request_headers,
        method="POST",
    )

    with urllib.request.urlopen(
        request,
        timeout=timeout,
        context=SSL_CONTEXT,
    ) as response:
        text = response.read().decode("utf-8")
        return json.loads(text)


def http_error_message(error: urllib.error.HTTPError) -> str:
    try:
        body = error.read().decode("utf-8", errors="replace")
    except Exception:
        body = ""
    body = body.strip()
    if len(body) > 500:
        body = body[:500] + "..."
    if body:
        return f"HTTP {error.code}: {body}"
    return f"HTTP {error.code}: {error.reason}"


def analyze_with_local_model(prompt_data: dict, rule_clues: list[dict]) -> list[dict]:
    payload = {
        "model": DEFAULT_AI_MODEL,
        "input": prompt_data,
    }
    try:
        data = post_json(LOCAL_MODEL_URL, payload, timeout=LOCAL_MODEL_TIMEOUT)
        results = validate_model_results(prompt_data, parse_provider_response(data))
        if results:
            return results
        raw_text = ""
        if isinstance(data, dict):
            raw_text = str(data.get("output_text") or data.get("raw_text") or "")
        snippet = raw_text.strip().replace("\n", " ")
        if len(snippet) > 220:
            snippet = snippet[:220] + "..."
        if snippet:
            print(f"Local model unusable response: {snippet}")
        return fallback_from_clues(rule_clues, "本地模型暫時沒有產生可靠分析。")
    except urllib.error.HTTPError as exc:
        print(f"Local model HTTP error: {http_error_message(exc)}")
        return fallback_from_clues(rule_clues, "本地模型暫時無法連線。")
    except urllib.error.URLError as exc:
        print(f"Local model connection error: {exc.reason}; url={LOCAL_MODEL_URL}")
        return fallback_from_clues(rule_clues, "本地模型暫時無法連線。")
    except (TimeoutError, json.JSONDecodeError, ValueError, KeyError) as exc:
        print(f"Local model parse error: {exc.__class__.__name__}")
        return fallback_from_clues(rule_clues, "本地模型暫時沒有產生可靠分析。")

    return fallback_from_clues(rule_clues, "本地模型暫時沒有產生可靠分析。")


def extract_gemini_text(data: dict) -> str:
    parts = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [])
    )
    return "\n".join(
        part.get("text", "")
        for part in parts
        if isinstance(part, dict)
    )


def analyze_with_gemini(
    prompt_data: dict,
    rule_clues: list[dict],
    api_key: str = "",
    model_name: str = "",
) -> list[dict]:
    api_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    model_name = (model_name or DEFAULT_GEMINI_MODEL).strip()

    log_ai_debug(
        "Gemini request prepared",
        model_name=model_name,
        api_key_len=len(api_key),
    )

    if not api_key:
        return fallback_from_clues(
            rule_clues,
            public_message="目前無法取得 AI 分析結果，已先依照規則與輸入內容提供初步判斷。",
            debug_message="Gemini selected but api_key is empty",
        )

    url = f"{GEMINI_API_URL}/{model_name}:generateContent?key={api_key}"

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": build_model_prompt(prompt_data)}
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.2,
        },
    }

    try:
        data = post_json(url, payload, timeout=60)
        raw_text = extract_gemini_text(data)

        log_ai_debug(
            "Gemini raw response",
            raw_text_head=raw_text[:300].replace("\n", " "),
        )

        parsed = extract_json_from_text(raw_text)
        results = normalize_ai_results(parsed.get("results"))

        if results:
            return results

        return fallback_from_clues(
            rule_clues,
            public_message="目前無法取得穩定的 AI 分析結果，已先依照規則與輸入內容提供初步判斷。",
            debug_message="Gemini returned text but no valid results JSON",
        )

    except urllib.error.HTTPError as exc:
        error_text = http_error_message(exc)

        return fallback_from_clues(
            rule_clues,
            public_message="目前無法取得 AI 分析結果，已先依照規則與輸入內容提供初步判斷。",
            debug_message=f"Gemini HTTPError: {error_text}",
        )

    except urllib.error.URLError as exc:
        return fallback_from_clues(
            rule_clues,
            public_message="目前無法取得 AI 分析結果，已先依照規則與輸入內容提供初步判斷。",
            debug_message=f"Gemini URLError: {exc.reason}",
        )

    except (TimeoutError, json.JSONDecodeError, ValueError, KeyError) as exc:
        return fallback_from_clues(
            rule_clues,
            public_message="目前無法取得穩定的 AI 分析結果，已先依照規則與輸入內容提供初步判斷。",
            debug_message=f"Gemini parse error: {exc.__class__.__name__}: {exc}",
        )

def extract_claude_text(data: dict) -> str:
    return "\n".join(
        item.get("text", "")
        for item in data.get("content", [])
        if isinstance(item, dict) and item.get("type") == "text"
    )


def analyze_with_claude(prompt_data: dict, rule_clues: list[dict], api_key: str = "", model_name: str = "") -> list[dict]:
    api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return fallback_from_clues(rule_clues, "Claude API key is missing.")

    payload = {
        "model": model_name.strip() or DEFAULT_CLAUDE_MODEL,
        "max_tokens": 900,
        "temperature": 0.2,
        "messages": [
            {
                "role": "user",
                "content": build_model_prompt(prompt_data),
            }
        ],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    try:
        data = post_json(CLAUDE_API_URL, payload, headers=headers, timeout=60)
        raw_text = extract_claude_text(data)
        parsed = extract_json_from_text(raw_text)
        results = normalize_ai_results(parsed.get("results"))
        if results:
            return validate_model_results(prompt_data, results)
        snippet = raw_text.strip().replace("\n", " ")
        if len(snippet) > 220:
            snippet = snippet[:220] + "..."
        if snippet:
            return fallback_from_clues(rule_clues, f"Claude unusable response: {snippet}")
    except urllib.error.HTTPError as exc:
        return fallback_from_clues(rule_clues, f"Claude API error: {http_error_message(exc)}")
    except urllib.error.URLError as exc:
        return fallback_from_clues(rule_clues, f"Claude connection error: {exc.reason}")
    except (TimeoutError, json.JSONDecodeError, ValueError, KeyError) as exc:
        return fallback_from_clues(rule_clues, f"Claude parse error: {exc.__class__.__name__}")

    return fallback_from_clues(rule_clues, "Claude returned no text.")


def analyze_with_ai(
    language: str,
    code: str,
    error_message: str,
    requirement: str,
    rule_clues: list[dict],
    similar_cases: list[sqlite3.Row],
    model_source: str = "local",
    api_provider: str = "gemini",
    api_key: str = "",
    api_model: str = "",
) -> list[dict]:
    prompt_data = build_ai_payload(
        language,
        code,
        error_message,
        requirement,
        rule_clues,
        similar_cases,
    )

    model_source = (model_source or "local").lower()
    api_provider = (api_provider or "gemini").lower()

    if model_source == "local":
        return analyze_with_local_model(prompt_data, rule_clues)
    if model_source == "api":
        if api_provider == "gemini":
            return analyze_with_gemini(prompt_data, rule_clues, api_key=api_key, model_name=api_model)
        if api_provider == "claude":
            return analyze_with_claude(prompt_data, rule_clues, api_key=api_key, model_name=api_model)
        return fallback_from_clues(rule_clues, f"Unknown API provider: {api_provider}")

    return fallback_from_clues(rule_clues, f"Unknown model source: {model_source}")


def analyze_code(
    language: str,
    code: str,
    error_message: str,
    requirement: str,
    model_source: str = "local",
    api_provider: str = "gemini",
    api_key: str = "",
    api_model: str = "",
) -> list[dict]:
    rule_clues = collect_rule_clues(language, code, error_message, requirement)
    similar_cases = find_similar_cases(error_message, requirement, code)

    return analyze_with_ai(
        language=language,
        code=code,
        error_message=error_message,
        requirement=requirement,
        rule_clues=rule_clues,
        similar_cases=similar_cases,
        model_source=model_source,
        api_provider=api_provider,
        api_key=api_key,
        api_model=api_model,
    )


def build_training_input_json(language: str, code: str, error_message: str, requirement: str) -> str:
    rule_clues = collect_rule_clues(language, code, error_message, requirement)
    payload = {
        "language": language,
        "requirement": requirement,
        "error_message": error_message,
        "code": code,
        "rule_clues": rule_clues,
    }
    return json.dumps(payload, ensure_ascii=False)


def save_case(filename: str, language: str, requirement: str, code: str, error_message: str, results: list[dict]) -> None:
    categories = "、".join(item["category"] for item in results)
    status = "待確認" if results[0]["confidence"] < 50 else "已分析"
    summary = results[0].get("summary") or results[0].get("reason") or "已產生分析結果"
    training_input_json = build_training_input_json(language, code, error_message, requirement)
    has_model_output = results[0].get("category") != "目前分析狀態"
    model_output_json = json.dumps({"results": results}, ensure_ascii=False) if has_model_output else ""

    with connect_db() as db:
        db.execute(
            """
            INSERT INTO cases (
                created_at, filename, language, requirement, code,
                error_message, status, categories, summary,
                training_input_json, model_output_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                training_input_json,
                model_output_json,
            ),
        )


def find_similar_cases(error_message: str, requirement: str, code: str) -> list[sqlite3.Row]:
    with connect_db() as db:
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
    try:
        with connect_db() as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                """
                SELECT created_at, filename, language, status, categories
                FROM cases
                ORDER BY id DESC
                LIMIT 8
                """
            ).fetchall()
    except sqlite3.OperationalError:
        return []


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
          <p><strong>重點摘要：</strong>{render_inline_code(item.get("summary", ""))}</p>
          <p><strong>可疑位置：</strong>{render_inline_code(item.get("suspicious_location", "") or "AI 未指定明確行數")}</p>
          <p><strong>判斷原因：</strong>{render_inline_code(item.get("reason", ""))}</p>
          <p><strong>建議修改：</strong>{render_inline_code(item.get("suggestion", ""))}</p>
          <p><strong>測試方法：</strong>{render_inline_code(item.get("test_case", ""))}</p>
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
    form_state: dict | None = None,
) -> bytes:
    template = Template(TEMPLATE_PATH.read_text(encoding="utf-8"))
    has_result = results is not None
    state = {
        "code_language": "C++",
        "code_text": "",
        "error_message": "",
        "requirement": "",
        "model_source": "local",
        "api_provider": "gemini",
        "api_model": "",
        **(form_state or {}),
    }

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
        code_text=esc(state["code_text"]),
        error_message=esc(state["error_message"]),
        requirement=esc(state["requirement"]),
        cpp_selected="selected" if state["code_language"] == "C++" else "",
        python_selected="selected" if state["code_language"] == "Python" else "",
        local_checked="checked" if state["model_source"] == "local" else "",
        api_checked="checked" if state["model_source"] == "api" else "",
        gemini_selected="selected" if state["api_provider"] == "gemini" else "",
        claude_selected="selected" if state["api_provider"] == "claude" else "",
        api_model=esc(state["api_model"]),
    )
    return page.encode("utf-8")


def render_sources_page() -> bytes:
    template = Template(SOURCES_TEMPLATE_PATH.read_text(encoding="utf-8"))
    return template.safe_substitute(updated_at=datetime.now().strftime("%Y-%m-%d")).encode("utf-8")


class DebugHelperHandler(BaseHTTPRequestHandler):
    def send_bytes(self, content: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        try:
            path = self.path.split("?", 1)[0]
            if path == "/style.css":
                self.send_bytes((BASE_DIR / "static" / "style.css").read_bytes(), "text/css; charset=utf-8")
                return
            if path == "/sources":
                self.send_bytes(render_sources_page())
                return
            self.send_bytes(render_page())
        except Exception:
            traceback.print_exc()
            self.send_bytes(render_page(error="頁面暫時無法載入，請稍後再試。"))

    def do_POST(self) -> None:
        try:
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
            code_text = fields.get("code_text", "")
            selected_language = fields.get("code_language", "").strip()
            model_source = fields.get("model_source", "local").strip() or "local"
            api_provider = fields.get("api_provider", "gemini").strip() or "gemini"
            api_key = fields.get("api_key", "").strip()
            api_model = fields.get("api_model", "").strip()
            form_state = {
                "code_language": selected_language if selected_language in {"C++", "Python"} else "C++",
                "code_text": code_text,
                "error_message": error_message,
                "requirement": requirement,
                "model_source": model_source,
                "api_provider": api_provider,
                "api_model": api_model,
            }

            if file_info and file_info[0]:
                filename, raw_code = file_info
                language = detect_language(filename)
                if language is None:
                    self.send_bytes(render_page(error="檔案格式不符合規定，請上傳 .cpp 或 .py 檔案。", form_state=form_state))
                    return
                try:
                    code = raw_code.decode("utf-8")
                except UnicodeDecodeError:
                    code = raw_code.decode("big5", errors="replace")
                form_state["code_language"] = language
            else:
                if not code_text.strip():
                    self.send_bytes(render_page(error="請上傳 .cpp / .py 檔案，或直接貼上程式碼。", form_state=form_state))
                    return
                if selected_language not in {"C++", "Python"}:
                    self.send_bytes(render_page(error="直接輸入程式碼時，請選擇 C++ 或 Python。", form_state=form_state))
                    return
                language = selected_language
                filename = "pasted.cpp" if language == "C++" else "pasted.py"
                code = code_text

            if not error_message:
                self.send_bytes(render_page(error="請輸入錯誤訊息或 Online Judge 結果。", form_state=form_state))
                return

            if model_source not in {"local", "api"}:
                self.send_bytes(render_page(error="請選擇有效的模型來源。", form_state=form_state))
                return
            if model_source == "api" and api_provider not in {"gemini", "claude"}:
                self.send_bytes(render_page(error="請選擇有效的 API 供應商。", form_state=form_state))
                return

            results = analyze_code(
                language,
                code,
                error_message,
                requirement,
                model_source=model_source,
                api_provider=api_provider,
                api_key=api_key,
                api_model=api_model,
            )
            similar_cases = find_similar_cases(error_message, requirement, code)
            save_case(filename, language, requirement, code, error_message, results)
            self.send_bytes(render_page(filename=filename, language=language, results=results, similar_cases=similar_cases, form_state=form_state))
        except Exception:
            traceback.print_exc()
            self.send_bytes(render_page(error="分析暫時失敗，請確認輸入資料後再試一次。"))


def main() -> None:
    init_db()
    port = int(os.environ.get("PORT", "5000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), DebugHelperHandler)
    print(f"Server started: http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
