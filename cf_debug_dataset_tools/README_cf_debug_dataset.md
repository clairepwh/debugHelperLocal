# Codeforces failed submission dataset tools
## Crawl example

```powershell
python .\cf_debug_dataset_tools_v12\cf_debug_dataset_tools.py crawl --handles 使用者名稱 --cookie-file .\cf_cookie.txt --out failed_submissions.xlsx
```

## Unlimited mode

預設 `--scan-count 0` 與 `--max-cases 0`，代表掃全部 submissions，輸出全部失敗 submissions。

```powershell
python .\cf_debug_dataset_tools.py crawl --handles 使用者名稱1,使用者名稱2,使用者名稱3 --cookie-file .\cf_cookie.txt --scan-count 0 --max-cases 0 --out cf_failed_submissions.xlsx
```

## Convert Excel to JSONL

```powershell
python .\cf_debug_dataset_tools.py to-jsonl --input failed_submissions.xlsx --out field_value_train.jsonl
```