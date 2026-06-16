from __future__ import annotations

import json
import sqlite3
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
DATABASE = ROOT_DIR / "cases.db"
OUTPUT_PATH = Path(__file__).resolve().parent / "debug_train.jsonl"


def build_prompt(training_input: dict) -> str:
    return (
        "你是一位高中程式課助教，請根據以下除錯資料輸出 JSON 格式的具體建議。\n"
        "輸出格式必須是："
        '{"results":[{"category":"...","summary":"...","suspicious_location":"...",'
        '"reason":"...","suggestion":"...","test_case":"...","confidence":80}]}\n\n'
        "除錯資料：\n"
        + json.dumps(training_input, ensure_ascii=False, indent=2)
    )


def main() -> None:
    if not DATABASE.exists():
        raise SystemExit(f"找不到資料庫：{DATABASE}")

    with sqlite3.connect(DATABASE) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT id, training_input_json, target_output_json
            FROM cases
            WHERE approved_for_training = 1
              AND training_input_json != ''
              AND target_output_json != ''
            ORDER BY id
            """
        ).fetchall()

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as output:
        for row in rows:
            training_input = json.loads(row["training_input_json"])
            target_output = json.loads(row["target_output_json"])
            record = {
                "text": build_prompt(training_input) + "\n\n答案：\n" + json.dumps(target_output, ensure_ascii=False),
                "case_id": row["id"],
            }
            output.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(f"匯出 {len(rows)} 筆訓練資料到 {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
