from __future__ import annotations

import csv
import json
import os
import re
from pathlib import Path

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig


BASE_MODEL = os.environ.get("BASE_MODEL", "Qwen/Qwen2.5-Coder-0.5B-Instruct")
ADAPTER_PATH = os.environ["ADAPTER_PATH"]
EVAL_PATH = os.environ.get("EVAL_PATH", "/content/drive/MyDrive/debug-helper/debug_eval_200.jsonl")
OUTPUT_CSV = os.environ.get("OUTPUT_CSV", "/content/drive/MyDrive/debug-helper/eval_result.csv")
EVAL_LIMIT = int(os.environ.get("EVAL_LIMIT", "0"))
MAX_NEW_TOKENS = int(os.environ.get("MAX_NEW_TOKENS", "700"))
MAX_LENGTH = int(os.environ.get("MAX_LENGTH", "1536"))


def build_prompt(case: dict) -> str:
    return f"""你是一個程式除錯分析器。請只輸出合法 JSON，不要輸出 Markdown，不要解釋 JSON 外的文字。

輸出格式必須是：
{{"results":[{{"category":"錯誤類型","summary":"摘要","suspicious_location":"可疑位置","reason":"原因","suggestion":"建議","test_case":"測試方法","confidence":80}}]}}

請使用繁體中文。

語言：
{case["language"]}

題目需求：
{case["requirement"]}

錯誤訊息或 Online Judge 結果：
{case["error_message"]}

程式碼：
```{case["language"]}
{case["code"]}
```
"""


def extract_json(text: str):
    text = text.strip()

    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            return None

    return None


def flatten_text(obj) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False)


def score_output(case: dict, output_text: str) -> dict:
    parsed = extract_json(output_text)
    flat = flatten_text(parsed) if parsed is not None else output_text

    json_valid = parsed is not None
    has_results = isinstance(parsed, dict) and isinstance(parsed.get("results"), list) and len(parsed["results"]) > 0

    forbidden_hits = []
    for word in case.get("forbidden", []):
        if word and word in flat:
            forbidden_hits.append(word)

    expected_category = case.get("expected_category", "")
    category_hit = expected_category in flat

    must_include = case.get("must_include", [])
    must_hits = [word for word in must_include if word in flat]
    must_ratio = len(must_hits) / max(1, len(must_include))

    simplified_flags = ["请", "尝试", "错误", "输出", "变量", "数组", "这里", "应该"]
    simplified_hit = any(word in flat for word in simplified_flags)

    score = 0
    score += 25 if json_valid else 0
    score += 20 if has_results else 0
    score += 20 if category_hit else 0
    score += 20 * must_ratio
    score += 15 if not forbidden_hits and not simplified_hit else 0

    return {
        "id": case["id"],
        "language": case["language"],
        "expected_category": expected_category,
        "json_valid": int(json_valid),
        "has_results": int(has_results),
        "category_hit": int(category_hit),
        "must_hit_count": len(must_hits),
        "must_total": len(must_include),
        "must_ratio": round(must_ratio, 3),
        "forbidden_hits": "、".join(forbidden_hits),
        "simplified_hit": int(simplified_hit),
        "score": round(score, 2),
        "raw_output": output_text.replace("\n", "\\n")[:2000],
    }


def main() -> None:
    eval_path = Path(EVAL_PATH)
    cases = [json.loads(line) for line in eval_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    if EVAL_LIMIT > 0:
        cases = cases[:EVAL_LIMIT]

    print("評估設定")
    print("BASE_MODEL =", BASE_MODEL)
    print("ADAPTER_PATH =", ADAPTER_PATH)
    print("EVAL_PATH =", EVAL_PATH)
    print("OUTPUT_CSV =", OUTPUT_CSV)
    print("cases =", len(cases))

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    quant_config = None
    if torch.cuda.is_available():
        quant_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.float16,
        )

    base_model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL,
        device_map="auto",
        torch_dtype=torch.float16 if torch.cuda.is_available() else torch.float32,
        quantization_config=quant_config,
        trust_remote_code=True,
    )

    model = PeftModel.from_pretrained(base_model, ADAPTER_PATH)
    model.eval()

    rows = []

    for idx, case in enumerate(cases, 1):
        prompt = build_prompt(case)
        inputs = tokenizer(
            prompt,
            return_tensors="pt",
            truncation=True,
            max_length=MAX_LENGTH,
        ).to(model.device)

        with torch.no_grad():
            generated = model.generate(
                **inputs,
                max_new_tokens=MAX_NEW_TOKENS,
                do_sample=False,
                pad_token_id=tokenizer.eos_token_id,
            )

        new_tokens = generated[0][inputs["input_ids"].shape[1]:]
        output_text = tokenizer.decode(new_tokens, skip_special_tokens=True)

        row = score_output(case, output_text)
        rows.append(row)

        print(
            f'{idx}/{len(cases)}',
            case["id"],
            case["language"],
            "score=",
            row["score"],
            "json=",
            row["json_valid"],
            "cat=",
            row["category_hit"],
        )

    fieldnames = [
        "id",
        "language",
        "expected_category",
        "json_valid",
        "has_results",
        "category_hit",
        "must_hit_count",
        "must_total",
        "must_ratio",
        "forbidden_hits",
        "simplified_hit",
        "score",
        "raw_output",
    ]

    output_csv = Path(OUTPUT_CSV)
    output_csv.parent.mkdir(parents=True, exist_ok=True)

    with output_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    n = len(rows)
    avg_score = sum(r["score"] for r in rows) / n
    json_rate = sum(r["json_valid"] for r in rows) / n
    result_rate = sum(r["has_results"] for r in rows) / n
    category_rate = sum(r["category_hit"] for r in rows) / n
    simplified_rate = sum(r["simplified_hit"] for r in rows) / n
    forbidden_rate = sum(1 for r in rows if r["forbidden_hits"]) / n

    print()
    print("SUMMARY")
    print("avg_score =", round(avg_score, 2))
    print("json_valid_rate =", round(json_rate, 3))
    print("has_results_rate =", round(result_rate, 3))
    print("category_hit_rate =", round(category_rate, 3))
    print("simplified_hit_rate =", round(simplified_rate, 3))
    print("forbidden_hit_rate =", round(forbidden_rate, 3))
    print("saved =", output_csv)


if __name__ == "__main__":
    main()
