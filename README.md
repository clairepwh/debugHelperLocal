# 程式錯誤類型分析與除錯輔助系統

這是一個網頁式原型系統，使用 Python 內建網頁伺服器與 SQLite 資料庫，不需要安裝外部套件。

## 專案結構
```text
code-debug-helper/
  app.py
  templates/
    index.html
  static/
    style.css
```
- `app.py`：後端程式、錯誤分析規則、資料庫儲存與案例比對
- `templates/index.html`：網頁 HTML
- `static/style.css`：網頁樣式
- `cases.db`：執行後自動產生的 SQLite 資料庫

## 執行方式
自訓模型版本：
```bash
python app_local.py
```
Gemini 版本：
```bash
export GEMINI_API_KEY="你的 Gemini key"
python app_gemini.py
```
接著開啟瀏覽器進入 http://127.0.0.1:5000

## 使用流程
- 上傳 `.cpp` 或 `.py` 程式碼檔案
- 輸入錯誤訊息或 Online Judge 結果
- （非必填）輸入程式目標與需求描述
- 分析可能錯誤類型、可能原因、建議修改方向
- 比對資料庫中的相似案例
- 將分析結果儲存到 SQLite 資料庫
