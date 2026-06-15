# WQ 提交追蹤器

一個跟 [MeowAlpha](https://) 並用的小工具，幫你記錄「哪些 alpha 已經提交」到 WorldQuant BRAIN。

它**不會碰 MeowAlpha 的程式**，只做一件事：

1. 讀取 MeowAlpha 存的候選（`~/.wq_gui_results.db` 的 `gold_bag`）
2. 向 WorldQuant 伺服器查每個 alpha 到底送了沒
3. 把結果永久記在 `~/WQTracker/tracker.db`

## 功能

| 按鈕 | 功能 |
| --- | --- |
| 🔁 讀取候選＋同步狀態 | 把 MeowAlpha 的候選抓進來，並從伺服器更新「已提交」打勾 |
| 🎯 今日精選 4 個 | 從還沒交的裡面挑 4 個彼此分散（不同 field）的 |
| 📤 提交選取 | 對選取的 alpha 提交（成功自動打勾） |
| ✓ 標記已提交 | 手動標記（你在別處交的） |
| 🌐 開啟網頁 | 到 BRAIN 網頁看那個 alpha |
| 💾 匯出未交清單 | 匯出成 CSV |

## 安裝

需要 Python 3.8 以上。

```bash
git clone https://github.com/cas665/submission_tracker.git
cd submission_tracker
pip install -r requirements.txt
```

> `tkinter` 介面是 Python 內建的。若 import 失敗（部分 Linux 發行版），請安裝系統套件，例如 Ubuntu：`sudo apt install python3-tk`。

## 使用

```bash
python submission_tracker.py
```

流程：先登入 → 按「🔁 讀取候選＋同步狀態」→ 之後每天按「🎯 今日精選 4 個」挑著交。

## 安全性提醒

- 勾選「記住」後，帳號密碼會以**明文**儲存在 `~/.wq_tracker_credentials.json`（檔案權限設為 `600`）。如果你的電腦是共用的，建議不要勾選「記住」。
- 本工具產生的所有個人資料（`.db`、`credentials.json` 等）都已列在 `.gitignore`，不會被上傳。

## 授權

本專案採用 MIT License，詳見 [LICENSE](LICENSE)。
