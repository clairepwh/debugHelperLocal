# 程式錯誤類型分析與除錯輔助系統

本專案是一個針對初學者設計的程式除錯輔助系統。使用者可以輸入或上傳 C++ / Python 程式碼，並提供錯誤訊息、題目需求或程式目標。系統會根據程式碼與錯誤訊息進行分析，輸出可能的錯誤類型、可疑位置、原因、修改建議與測試方法。

本系統結合：

* 前端網頁介面
* Python 後端伺服器
* SQLite 案例資料庫
* 規則式分析
* 本地 AI 模型分析
* field-value 欄位式模型輸出
* Codeforces submissions 爬蟲資料蒐集工具

---

## 專案目標

許多初學者在寫程式時，即使看到編譯器或 Online Judge 回傳的錯誤訊息，也不一定能理解真正錯在哪裡。例如錯誤訊息指出某一行，但實際原因可能在前幾行；或是 Online Judge 只顯示 WA，卻沒有說明哪裡不符合題意。

因此，本專案希望建立一個除錯輔助系統，讓使用者可以輸入程式碼與錯誤訊息後，得到較具體的分析結果，包含：

* 錯誤類型
* 重點摘要
* 可疑程式位置
* 錯誤原因
* 建議修改方式
* 測試方法
* 信心分數

---

## 主要功能

### 1. 程式碼輸入

支援兩種輸入方式：

* 上傳 `.cpp` 或 `.py` 檔案
* 直接在網頁輸入框貼上程式碼

支援語言：

* C++
* Python

---

### 2. 錯誤訊息輸入

使用者可以輸入：

* 編譯錯誤訊息
* Python exception
* Online Judge 結果，例如 WA、RE、TLE
* 自己觀察到的錯誤狀況

---

### 3. 題目需求補充

使用者可以選填題目需求或程式目標，例如：

* 題目敘述
* 輸入格式
* 輸出格式
* 資料範圍
* 範例測資
* 預期功能

這部分在判斷 Wrong Answer 或輸出格式錯誤時特別重要。

---

### 4. 規則分析

系統會先透過規則分析找出常見錯誤，例如：

* `SyntaxError`
* `NameError`
* `IndexError`
* 陣列越界
* 變數未宣告
* 型別錯誤
* 輸出格式錯誤
* Wrong Answer
* 迴圈邊界錯誤

規則分析的作用是讓系統即使在 AI 模型無法使用時，仍能提供基本判斷。

---

### 5. AI 模型分析

本專案使用本地模型輔助分析程式錯誤。早期曾嘗試讓模型直接輸出完整 JSON，但測試後發現容易出現格式錯誤，例如：

* JSON 格式不合法
* 欄位缺漏
* 多輸出不必要文字
* 括號或引號錯誤
* 回覆內容不符合後端要求

因此後續改為 field-value 欄位式輸出。

---

## field-value 輸出設計

模型需要回答的欄位如下：

```text
CATEGORY
SUMMARY
LOCATION
REASON
SUGGESTION
TEST_CASE
CONFIDENCE
```

每個欄位的意義如下：

| 欄位         | 說明      |
| ---------- | ------- |
| CATEGORY   | 錯誤類型    |
| SUMMARY    | 一句話摘要   |
| LOCATION   | 可疑程式位置  |
| REASON     | 錯誤原因    |
| SUGGESTION | 具體修改建議  |
| TEST_CASE  | 測試方法或測資 |
| CONFIDENCE | 信心分數    |

模型分別輸出這些欄位後，再由後端程式組成完整 JSON。

範例輸出：

```json
{
  "results": [
    {
      "category": "邏輯錯誤",
      "summary": "程式統計的是奇數個數，不是偶數個數。",
      "suspicious_location": "第 5 行附近：if x % 2 == 1",
      "reason": "題目要求統計偶數，但目前條件代表 x 是奇數時才累加。",
      "suggestion": "將條件改成 x % 2 == 0。",
      "test_case": "輸入 5 與 1 2 3 4 6，正確輸出應為 3。",
      "confidence": 94
    }
  ]
}
```

---

## 專案架構

```text
debug-helper/
├── app.py
├── requirements.txt
├── cases.db
├── static/
│   └── style.css
├── templates/
│   ├── index.html
│   └── sources.html
├── model/
│   ├── output/
│   ├── serve_model.py
│   ├── train_colab.py
│   ├── train_field_value_colab.py
│   ├── export_train.py
│   ├── export_field_value_train.py
│   ├── requirements-serve.txt
│   └── requirements-train.txt
├── cf_debug_dataset_tools_v12.py
├── README.md
└── .gitignore
```

---

## 主要檔案說明

### `app.py`

系統主程式，負責：
* 啟動網頁伺服器
* 接收使用者輸入
* 儲存案例到 SQLite
* 執行規則分析
* 呼叫 AI 模型服務
* 整合分析結果
* 回傳結果給前端

---

### `cases.db`

SQLite 資料庫，用於儲存使用者提交的案例，包含：
* 程式語言
* 程式碼
* 錯誤訊息
* 題目需求
* 分析結果
* 是否可作為訓練資料

此檔案不公開於 GitHub。

---

### `static/`

前端靜態檔案。

包含：

* 網頁樣式
* 程式碼輸入框互動
* 結果顯示邏輯

---

### `templates/`

HTML 頁面。

包含：

* 主頁面
* 資料來源頁面

---

### `model/train_colab.py`

早期模型訓練腳本，主要用於一般 JSON 輸出模型訓練。

---

### `model/train_field_value_colab.py`

field-value 模型訓練腳本，目前主要使用此腳本訓練欄位式輸出模型。

---

### `model/serve_model.py`

本地模型服務，用於載入 base model 與 LoRA adapter，並提供 API 讓主系統呼叫。

---

### `model/evaluate_model.py`

模型評估程式，用於測試模型在不同案例上的輸出品質，例如：

* JSON 是否合法
* 是否有 `results`
* 錯誤類型是否正確
* 回答是否太籠統
* 是否產生無關文字

---

### `cf_debug_dataset_tools.py`

Codeforces submissions 爬蟲與資料整理工具。

用途：

1. 從 Codeforces 取得 failed submissions metadata
2. 嘗試抓取 submission source code
3. 可選擇抓取 problem statement
4. 輸出成可人工標註的 Excel
5. 將補標後的 Excel 轉成 field-value JSONL
6. 作為後續訓練或測試資料來源

---

## 訓練資料格式

目前 field-value 訓練資料採用 JSONL 格式，每一行代表一個欄位的訓練資料。
範例：

```json
{
  "case_id": "case-001",
  "field": "CATEGORY",
  "prompt": "你是程式除錯欄位模型...",
  "answer": "邏輯錯誤",
  "category": "邏輯錯誤"
}
```

同一個 case 會拆成 7 行，分別對應：

```text
CATEGORY
SUMMARY
LOCATION
REASON
SUGGESTION
TEST_CASE
CONFIDENCE
```

---

## 本地執行方式

### 1. 建立虛擬環境

macOS / Linux：

```bash
python -m venv .venv
source .venv/bin/activate
```

Windows PowerShell：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

---

### 2. 安裝套件

網站與基本後端：

```bash
pip install -r requirements.txt
```

模型訓練：

```bash
pip install -r model/requirements-train.txt
```

模型服務：

```bash
pip install -r model/requirements-serve.txt
```

---

### 3. 啟動本地模型服務

若要使用本地 AI 模型，需另外啟動模型服務。主系統會透過 HTTP API 呼叫此模型服務取得 AI 分析結果。

macOS / Linux：

```bash
export ADAPTER_PATH="/path/to/output"
python3 -m uvicorn model.serve_model:app --host 127.0.0.1 --port 8001
```

Windows PowerShell：

```powershell
$env:ADAPTER_PATH="C:\path\to\output"
python -m uvicorn model.serve_model:app --host 127.0.0.1 --port 8001
```

預設模型服務位置：

```text
http://127.0.0.1:8001
```

可先用以下網址確認模型服務是否成功啟動：

```text
http://127.0.0.1:8001/health
```

若 `/health` 顯示 `adapter_root_exists` 為 `false`，或 `adapter_config_count` 為 `0`，代表 `ADAPTER_PATH` 指到錯誤的資料夾。此時應將 `ADAPTER_PATH` 改成含有 `adapter_config.json` 的 LoRA adapter 資料夾，或改成包含 `checkpoint-*` 的模型輸出資料夾。

---

### 4. 啟動主系統

```bash
python app.py
```

啟動後可在瀏覽器開啟本機網址。
```text
http://127.0.0.1:5000
```

---

## Google Colab 訓練方式

目前主要在 Google Colab 訓練模型。

常用設定如下：

```text
BASE_MODEL=基礎模型
DATA_PATH=訓練資料路徑
OUTPUT_DIR=輸出資料夾路徑
RESUME_ADAPTER=接續模型版本路徑
NUM_EPOCHS=1
LEARNING_RATE=1e-5
GRADIENT_ACCUMULATION_STEPS=16
MAX_LENGTH=1536
```

訓練指令範例：
```bash
python -u /content/drive/MyDrive/debug-helper/train_field_value_colab.py
```

---

## Codeforces submissions 爬蟲工具

本專案另外實作 Codeforces submissions 爬蟲工具：

```text
cf_debug_dataset_tools.py
```

此工具用途是蒐集真實的 Online Judge 失敗提交資料，作為測試資料或後續訓練資料來源。

---

### 1. 檢查 cookie 是否有效

```bash
python cf_debug_dataset_tools.py check-cookie --cookie-file cf_cookie.txt
```

---

### 2. 爬取單一使用者 submissions

```bash
python cf_debug_dataset_tools.py crawl \
  --handle 使用者名稱 \
  --cookie-file cf_cookie.txt \
  --out cf_failed_submissions.xlsx
```

---

### 3. 爬取多個使用者 submissions

```bash
python cf_debug_dataset_tools.py crawl \
  --handles 使用者名稱1,使用者名稱2,使用者名稱3 \
  --cookie-file cf_cookie.txt \
  --out cf_failed_submissions.xlsx
```

---

### 4. 使用 handles 檔案

```bash
python cf_debug_dataset_tools.py crawl \
  --handles-file handles.txt \
  --cookie-file cf_cookie.txt \
  --out cf_failed_submissions.xlsx
```

---

### 5. 轉成 field-value JSONL

當 Excel 補完人工標註欄位後，可以轉成 JSONL：

```bash
python cf_debug_dataset_tools.py to-jsonl \
  --input cf_failed_submissions.xlsx \
  --out field_value_train_cf.jsonl
```

---

### 6. Excel 欄位

爬蟲輸出的 Excel 會包含：
`case_id`、`handle`、`submission_id`、`contest_id`、`problem_index`、`problem_name`、`problem_url`、`submission_url`、`language`、`verdict`、`passed_test_count`、`time_ms`、`memory_bytes`、`creation_time`、`requirement`、`error_message`、`code`、`category`、`summary`、`location`、`reason`、`suggestion`、`test_case`、`confidence`、`category_suggested`、`crawl_note`

其中 `category`、`summary`、`location`、`reason`、`suggestion`、`test_case`、`confidence` 可由人工補標後作為訓練資料。

---

### 7. 注意事項

請只爬取有權查看的 submissions。
爬蟲若無法取得 source code 或 problem statement，會將原因記錄在 `crawl_note`。

---

## 環境變數

可依實際需求設定：

```text
LOCAL_MODEL_URL=http://127.0.0.1:8001/analyze
MODEL_API_URL=http://127.0.0.1:8001/analyze
DATABASE_PATH=cases.db
BASE_MODEL=Qwen/Qwen2.5-Coder-0.5B-Instruct
ADAPTER_PATH=/path/to/output
```

其中：

* LOCAL_MODEL_URL / MODEL_API_URL：主系統呼叫模型服務的位置
* DATABASE_PATH：SQLite 資料庫位置
* BASE_MODEL：Hugging Face base model 名稱
* ADAPTER_PATH：LoRA adapter 位置

---

## 模型訓練

field-value 模型訓練使用：

model/train_field_value_colab.py
常用設定：

```text
BASE_MODEL=Qwen/Qwen2.5-Coder-0.5B-Instruct
DATA_PATH=/content/drive/MyDrive/debug-helper/field_value_train_guided_v1.jsonl
OUTPUT_DIR=/content/drive/MyDrive/debug-helper/output_field_value_guided_from_diverse
RESUME_ADAPTER=/content/drive/MyDrive/debug-helper/output_field_value_diverse_from_v2
NUM_EPOCHS=1
LEARNING_RATE=1e-5
GRADIENT_ACCUMULATION_STEPS=16
MAX_LENGTH=1536
```

舊版 model/train_colab.py 是直接 JSON 輸出模型的訓練腳本，目前保留作為歷史版本，不是主要使用的訓練方式。

---

## `.gitignore` 建議

建議不要提交下列檔案：

```gitignore
cases.db
*.db
__pycache__/
.venv/
.env

cf_cookie.txt
*.cookie
*.headers
*.curl
.cf_browser_profile/

output/
*.safetensors
*.bin
*.pt

*.xlsx
*.csv
```

---

## 常見問題

### 1. AI 分析失敗，只看到規則分析

可能原因：

* 模型服務沒有啟動
* `MODEL_API_URL` 設定錯誤
* 模型回傳格式不合法
* API key 未設定
* 本地模型載入失敗

可先確認規則分析是否正常，再檢查模型服務。

---

### 2. `database is locked`

通常是 SQLite 資料庫正在被其他程式開啟，例如 DB Browser。

解法：

* 關閉 DB Browser
* 確認沒有其他 Python server 同時使用資料庫
* 重新啟動後端

---

### 3. Codeforces 爬不到 source code

可能原因：

* cookie 失效
* 該 submission 無權查看
* Codeforces 頁面被 Cloudflare 或 captcha 擋住
* source code 本來就不可見
* 需要使用 browser profile 模式

可先使用：

```bash
python cf_debug_dataset_tools.py check-cookie --cookie-file cf_cookie.txt
```

再針對單一 submission debug：

```bash
python cf_debug_dataset_tools.py debug-source \
  --submission-url <submission_url> \
  --cookie-file cf_cookie.txt
```

---

## 目前狀態

目前已完成：
* 前端輸入介面
* C++ / Python 程式碼輸入
* 錯誤訊息輸入
* 題目需求輸入
* SQLite 案例儲存
* 規則分析
* AI 分析流程
* field-value 模型訓練流程
* Codeforces submissions 爬蟲工具
* Excel 轉 JSONL 工具
* 多版本模型實驗