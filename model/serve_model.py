from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import torch
from fastapi import Body, FastAPI
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer


BASE_MODEL = os.environ.get("BASE_MODEL", "Qwen/Qwen2.5-Coder-0.5B-Instruct")
ADAPTER_ROOT = Path(os.environ.get("ADAPTER_PATH", "model/output"))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8001"))
MAX_LENGTH = int(os.environ.get("MAX_LENGTH", "1536"))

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

FIELD_GUIDES = {
    "CATEGORY": "請只回答一個錯誤類型，必須從可選錯誤類型中選一個。",
    "SUMMARY": "請用一句話描述具體錯誤，不要只回答錯誤類型，也不要直接寫修改方式。",
    "LOCATION": "請指出最可疑的程式位置，可以包含行號或程式片段。",
    "REASON": "請說明為什麼這個位置會造成錯誤，不要只回答錯誤類型。",
    "SUGGESTION": "請給出具體修改方式，最好包含要改成什麼程式片段。",
    "TEST_CASE": "請給一組能驗證錯誤的測試資料與正確結果，不要寫抽象描述。",
    "CONFIDENCE": "請只輸出 0 到 100 的整數，不要輸出其他文字。",
}

MAX_NEW_TOKENS = {
    "CATEGORY": 24,
    "SUMMARY": 80,
    "LOCATION": 90,
    "REASON": 140,
    "SUGGESTION": 150,
    "TEST_CASE": 150,
    "CONFIDENCE": 8,
}

app = FastAPI(title="Debug Helper Local Field-Value Model Server")

_tokenizer = None
_model = None
_adapter_path = None


def find_adapter_path(root: Path) -> Path:
    root = root.expanduser().resolve()

    if (root / "adapter_config.json").exists():
        return root

    candidates = list(root.rglob("adapter_config.json")) if root.exists() else []

    if not candidates:
        raise FileNotFoundError(
            f"找不到 adapter_config.json：{root}\n"
            "請把 ADAPTER_PATH 指到 output_field_value_guided_from_diverse，"
            "或指到裡面真正含有 adapter_config.json 的 checkpoint 資料夾。"
        )

    def score(path: Path) -> int:
        for part in reversed(path.parts):
            if part.startswith("checkpoint-"):
                try:
                    return int(part.split("-", 1)[1])
                except ValueError:
                    return -1
        return 10**9

    candidates.sort(key=score, reverse=True)
    return candidates[0].parent


def get_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def load_model_if_needed():
    global _tokenizer, _model, _adapter_path

    if _tokenizer is not None and _model is not None:
        return _tokenizer, _model

    adapter_path = find_adapter_path(ADAPTER_ROOT)
    device = get_device()

    print("BASE_MODEL =", BASE_MODEL)
    print("ADAPTER_PATH =", adapter_path)
    print("device =", device)

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=True)

    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    dtype = torch.float16 if device == "cuda" else torch.float32

    base_model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL,
        torch_dtype=dtype,
        low_cpu_mem_usage=True,
        trust_remote_code=True,
    )

    model = PeftModel.from_pretrained(base_model, str(adapter_path))
    model.to(device)
    model.eval()

    _tokenizer = tokenizer
    _model = model
    _adapter_path = adapter_path

    return tokenizer, model


def adapter_status() -> dict[str, Any]:
    root = ADAPTER_ROOT.expanduser().resolve()
    direct = root / "adapter_config.json"
    candidates = list(root.rglob("adapter_config.json")) if root.exists() else []

    return {
        "adapter_root": str(root),
        "adapter_root_exists": root.exists(),
        "direct_adapter_config_exists": direct.exists(),
        "adapter_config_count": len(candidates) + (1 if direct.exists() and direct not in candidates else 0),
        "adapter_config_paths": [str(p) for p in candidates[:5]],
    }


def strip_number_prefix(numbered_code: str) -> str:
    lines = []
    for line in numbered_code.splitlines():
        lines.append(re.sub(r"^\s*\d+\s*[:：]\s?", "", line))
    return "\n".join(lines).strip()


def normalize_case(payload: dict[str, Any]) -> dict[str, str]:
    data = payload.get("input") if isinstance(payload.get("input"), dict) else payload

    language = str(data.get("language") or "")
    requirement = str(data.get("requirement") or "")
    error_message = str(data.get("error_message") or "")

    code = str(data.get("code") or "")
    numbered_code = str(data.get("numbered_code") or "")

    if not code and numbered_code:
        code = strip_number_prefix(numbered_code)

    return {
        "language": language,
        "requirement": requirement or "使用者未提供程式目標與需求描述。",
        "error_message": error_message,
        "code": code,
    }


def compact_code(code: str, limit: int = 12000) -> str:
    code = (code or "").strip()
    if len(code) <= limit:
        return code
    return code[:limit] + "\n...[程式碼過長，已截斷]"


def make_prompt(case: dict[str, str], field: str) -> str:
    category_hint = ""

    if field == "CATEGORY":
        category_hint = "可選錯誤類型：" + "、".join(CATEGORIES) + "\n"

    return (
        "你是程式除錯欄位模型。\n"
        "請根據資料只回答指定欄位的值。\n"
        "輸出規格：只輸出答案本身，不含欄位名稱，不含 JSON，不含 Markdown，不含附加說明。\n"
        f"欄位：{field}\n"
        f"欄位要求：{FIELD_GUIDES[field]}\n"
        f"{category_hint}"
        "資料：\n"
        f"語言：{case['language']}\n"
        f"題目需求：{case['requirement']}\n"
        f"錯誤訊息：{case['error_message']}\n"
        "程式碼：\n"
        "[CODE]\n"
        f"{compact_code(case['code'])}\n"
        "[/CODE]\n"
        "<VALUE>\n"
    )


def clean_value(raw: str, field: str, tokenizer) -> str:
    raw = (raw or "").replace(tokenizer.eos_token or "", "").strip()
    raw = re.sub(r"</?VALUE>", "", raw, flags=re.I).strip()

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    value = lines[0] if lines else ""

    value = re.sub(
        r"^(CATEGORY|SUMMARY|LOCATION|REASON|SUGGESTION|TEST_CASE|CONFIDENCE)\s*[:：]\s*",
        "",
        value,
    ).strip("` ")

    if field == "CATEGORY":
        for category in CATEGORIES:
            if value == category or category in value:
                return category
        return value or "邏輯錯誤"

    if field == "CONFIDENCE":
        match = re.search(r"\d+", value)
        if not match:
            return "70"
        score = max(0, min(100, int(match.group())))
        return str(score)

    if value in CATEGORIES:
        return ""

    return value


def generate_field(case: dict[str, str], field: str) -> str:
    tokenizer, model = load_model_if_needed()

    prompt = make_prompt(case, field)

    inputs = tokenizer(
        prompt,
        return_tensors="pt",
        truncation=True,
        max_length=MAX_LENGTH,
    ).to(model.device)

    with torch.no_grad():
        output = model.generate(
            **inputs,
            max_new_tokens=MAX_NEW_TOKENS[field],
            do_sample=False,
            pad_token_id=tokenizer.eos_token_id,
            eos_token_id=tokenizer.eos_token_id,
            repetition_penalty=1.08,
        )

    generated_ids = output[0][inputs["input_ids"].shape[1]:]
    raw = tokenizer.decode(generated_ids, skip_special_tokens=True)
    return clean_value(raw, field, tokenizer)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "model_loaded": _model is not None,
        "base_model": BASE_MODEL,
        "device": get_device(),
        **adapter_status(),
    }


@app.post("/analyze")
def analyze(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    case = normalize_case(payload)

    values = {}

    for field in FIELDS:
        values[field] = generate_field(case, field)

    return {
        "results": [
            {
                "category": values["CATEGORY"],
                "summary": values["SUMMARY"],
                "suspicious_location": values["LOCATION"],
                "reason": values["REASON"],
                "suggestion": values["SUGGESTION"],
                "test_case": values["TEST_CASE"],
                "confidence": int(values["CONFIDENCE"]),
            }
        ],
        "field_values": values,
        "model_mode": "field-value-guided",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)