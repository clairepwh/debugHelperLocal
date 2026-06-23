# Codeforces failed submission dataset tools v12

這版修掉 v11 的 `args.use_browser` AttributeError。

## Crawl example

```powershell
python .\cf_debug_dataset_tools_v12\cf_debug_dataset_tools_v12.py crawl --handles Benq --cookie-file .\cf_cookie.txt --out Benq_failed_submissions.xlsx
```

## Unlimited mode

預設 `--scan-count 0` 與 `--max-cases 0`，代表掃全部 submissions，輸出全部失敗 submissions。

```powershell
python .\cf_debug_dataset_tools_v12\cf_debug_dataset_tools_v12.py crawl --handles tourist,Petr,Benq --cookie-file .\cf_cookie.txt --scan-count 0 --max-cases 0 --out cf_failed_submissions.xlsx
```

## Convert Excel to JSONL

```powershell
python .\cf_debug_dataset_tools_v12\cf_debug_dataset_tools_v12.py to-jsonl --input Benq_failed_submissions.xlsx --out field_value_train.jsonl
```

Cookie 檔不要公開、不要 commit。
