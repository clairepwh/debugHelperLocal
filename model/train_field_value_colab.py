from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import torch
from datasets import load_dataset
from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    BitsAndBytesConfig,
    Trainer,
    TrainingArguments,
)


BASE_MODEL = os.environ.get("BASE_MODEL", "Qwen/Qwen2.5-Coder-0.5B-Instruct")
DATA_PATH = os.environ.get("DATA_PATH", "/content/drive/MyDrive/debug-helper/field_value_train_guided_v1.jsonl")
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/content/drive/MyDrive/debug-helper/output_field_value_guided_from_diverse")
RESUME_ADAPTER = os.environ.get("RESUME_ADAPTER", "").strip()

MAX_LENGTH = int(os.environ.get("MAX_LENGTH", "1536"))
NUM_EPOCHS = float(os.environ.get("NUM_EPOCHS", "1"))
LEARNING_RATE = float(os.environ.get("LEARNING_RATE", "1e-5"))
WEIGHT_DECAY = float(os.environ.get("WEIGHT_DECAY", "0.01"))
WARMUP_RATIO = float(os.environ.get("WARMUP_RATIO", "0.03"))
GRADIENT_ACCUMULATION_STEPS = int(os.environ.get("GRADIENT_ACCUMULATION_STEPS", "16"))
PER_DEVICE_TRAIN_BATCH_SIZE = int(os.environ.get("PER_DEVICE_TRAIN_BATCH_SIZE", "1"))
SAVE_TOTAL_LIMIT = int(os.environ.get("SAVE_TOTAL_LIMIT", "2"))
LOGGING_STEPS = int(os.environ.get("LOGGING_STEPS", "10"))

LORA_TARGET_MODULES = [
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
]


def find_adapter_path(path_text: str) -> str:
    if not path_text:
        return ""

    root = Path(path_text)

    if (root / "adapter_config.json").exists():
        return str(root)

    candidates = list(root.rglob("adapter_config.json")) if root.exists() else []
    if not candidates:
        raise FileNotFoundError(f"找不到 adapter_config.json：{root}")

    def score(path: Path) -> int:
        for part in reversed(path.parts):
            if part.startswith("checkpoint-"):
                try:
                    return int(part.split("-", 1)[1])
                except ValueError:
                    return -1
        return 10**9

    candidates.sort(key=score, reverse=True)
    return str(candidates[0].parent)


def build_model():
    quant_config = None

    if torch.cuda.is_available():
        quant_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.float16,
        )

    model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL,
        device_map="auto",
        torch_dtype=torch.float16 if torch.cuda.is_available() else torch.float32,
        quantization_config=quant_config,
        trust_remote_code=True,
    )

    if quant_config is not None:
        model = prepare_model_for_kbit_training(model)

    adapter_path = find_adapter_path(RESUME_ADAPTER)

    if adapter_path:
        model = PeftModel.from_pretrained(model, adapter_path, is_trainable=True)
        print("loaded adapter:", adapter_path)
    else:
        lora_config = LoraConfig(
            r=8,
            lora_alpha=16,
            lora_dropout=0.05,
            bias="none",
            task_type="CAUSAL_LM",
            target_modules=LORA_TARGET_MODULES,
        )
        model = get_peft_model(model, lora_config)
        print("created new LoRA adapter")

    model.config.use_cache = False
    model.print_trainable_parameters()
    return model


def main() -> None:
    print("field-value training")
    print("BASE_MODEL =", BASE_MODEL)
    print("DATA_PATH =", DATA_PATH)
    print("OUTPUT_DIR =", OUTPUT_DIR)
    print("RESUME_ADAPTER =", RESUME_ADAPTER or "<none>")
    print("MAX_LENGTH =", MAX_LENGTH)
    print("NUM_EPOCHS =", NUM_EPOCHS)
    print("LEARNING_RATE =", LEARNING_RATE)

    if not Path(DATA_PATH).exists():
        raise FileNotFoundError(f"找不到訓練資料：{DATA_PATH}")

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=True)

    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = build_model()
    dataset = load_dataset("json", data_files=DATA_PATH, split="train")

    def tokenize(example: dict[str, Any]) -> dict[str, list[int]]:
        prompt = str(example.get("prompt") or "")
        answer = str(example.get("answer") or "").strip()
        text = prompt + answer + (tokenizer.eos_token or "")

        tokenized = tokenizer(
            text,
            truncation=True,
            max_length=MAX_LENGTH,
            padding=False,
        )

        prompt_ids = tokenizer(
            prompt,
            truncation=True,
            max_length=MAX_LENGTH,
            padding=False,
        )["input_ids"]

        labels = tokenized["input_ids"].copy()
        prompt_len = min(len(prompt_ids), len(labels))
        labels[:prompt_len] = [-100] * prompt_len
        tokenized["labels"] = labels
        return tokenized

    dataset = dataset.map(tokenize, remove_columns=dataset.column_names)

    def collate(features: list[dict[str, Any]]) -> dict[str, torch.Tensor]:
        labels = [feature.pop("labels") for feature in features]
        batch = tokenizer.pad(features, padding=True, return_tensors="pt")
        max_len = batch["input_ids"].shape[1]

        padded_labels = []
        for label in labels:
            padded_labels.append(label + [-100] * (max_len - len(label)))

        batch["labels"] = torch.tensor(padded_labels, dtype=torch.long)
        return batch

    args = TrainingArguments(
        output_dir=OUTPUT_DIR,
        per_device_train_batch_size=PER_DEVICE_TRAIN_BATCH_SIZE,
        gradient_accumulation_steps=GRADIENT_ACCUMULATION_STEPS,
        learning_rate=LEARNING_RATE,
        weight_decay=WEIGHT_DECAY,
        warmup_ratio=WARMUP_RATIO,
        num_train_epochs=NUM_EPOCHS,
        logging_steps=LOGGING_STEPS,
        save_strategy="epoch",
        save_total_limit=SAVE_TOTAL_LIMIT,
        fp16=torch.cuda.is_available(),
        gradient_checkpointing=True,
        report_to="none",
    )

    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=dataset,
        data_collator=collate,
    )

    trainer.train()

    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    model.save_pretrained(OUTPUT_DIR)
    tokenizer.save_pretrained(OUTPUT_DIR)
    print("saved =", OUTPUT_DIR)


if __name__ == "__main__":
    main()