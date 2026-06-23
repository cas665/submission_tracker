#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WQ 提交追蹤器 — 跟 MeowAlpha 並用的小工具

它不碰 MeowAlpha 的程式，只做一件事：幫你記錄「哪些 alpha 已經提交」。
做法：讀 MeowAlpha 自己存的候選（~/.wq_gui_results.db 的 gold_bag），
      再向 WorldQuant 伺服器查每個到底送了沒，把結果永久記在 ~/WQTracker/tracker.db。

一個視窗、幾顆按鈕：
  🔁 讀取候選＋同步狀態   把 MeowAlpha 的候選抓進來，並從伺服器更新「已提交」打勾
  🎯 今日精選 4 個        從還沒交的裡面挑 4 個彼此分散的，幫你選好
  📤 提交選取             對選取提交（可多選；須伺服器確認才打勾）
  ✓ 標記已提交           手動標記（你在別處交的）
  🌐 開啟網頁             到 BRAIN 網頁看那個 alpha

執行：python submission_tracker.py
只需要：pip install requests   （介面用內建 tkinter；有裝 sv-ttk 會自動套深色主題）
"""

import os
import csv
import time
import json
import queue
import sqlite3
import threading
import webbrowser
from pathlib import Path
from datetime import datetime

import requests

API = "https://api.worldquantbrain.com"
PLATFORM = "https://platform.worldquantbrain.com"
TIMEOUT = 30
JWT_LIFE = 4 * 3600

MEOW_DB_DEFAULT = Path.home() / ".wq_gui_results.db"
APP_DIR = Path.home() / "WQTracker"
APP_DIR.mkdir(exist_ok=True)
TRACKER_DB = APP_DIR / "tracker.db"
CREDS = Path.home() / ".wq_tracker_credentials.json"
CFG = APP_DIR / "config.json"

_KNOWN = {"rank", "zscore", "normalize", "quantile", "winsorize", "ts_rank", "ts_zscore",
          "ts_delta", "ts_mean", "ts_std_dev", "ts_scale", "ts_decay_linear", "ts_backfill",
          "ts_corr", "ts_regression", "group_rank", "group_zscore", "group_neutralize",
          "scale", "log", "abs", "sign", "min", "max", "industry", "subindustry", "sector",
          "market", "std"}


def guess_field(expr):
    import re
    for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr or ""):
        if t not in _KNOWN:
            return t
    return "?"


class PersonaRequired(Exception):
    pass


# ─────────────────────────── 登入 ───────────────────────────
class WQSession:
    def __init__(self, email, pw):
        self.email, self.pw = email, pw
        self.s = requests.Session()
        self.s.headers.update({"Connection": "keep-alive"})
        self._lock = threading.Lock()
        self.login_time = None
        self.authenticated = False
        self.persona_url = None      # 給使用者開的辨識網址
        self._auth_url = None        # /authentication 的實際 URL
        self._persona_body = None    # 含 inquiry 的回應內容，收尾時要原樣帶回

    def authenticate(self):
        """嘗試登入。回傳 'ok' 或 'persona'（需要生物辨識）；帳密錯則 raise。
        重點：不論結果如何，這個 session 物件都保留著，辨識完成後用它收尾。"""
        self.s.auth = (self.email, self.pw)
        r = self.s.post(f"{API}/authentication", timeout=TIMEOUT)
        if r.status_code == 201:
            self.authenticated = True
            self.login_time = time.time()
            return "ok"
        body = {}
        try:
            body = r.json()
        except Exception:
            pass
        if "user" not in body and "inquiry" in body:
            self._auth_url = r.url
            self._persona_body = body
            self.persona_url = f"{r.url}/persona?inquiry={body['inquiry']}"
            return "persona"
        raise RuntimeError(f"登入失敗 {r.status_code}: {str(body)[:140]}（多半是帳號或密碼錯）")

    def complete_persona(self):
        """在瀏覽器完成生物辨識後呼叫：用同一條 session 收尾。
        成功回 True；若辨識其實還沒做完，回 False（叫使用者去做完再按一次）。"""
        if not self._auth_url:
            return False
        r = self.s.post(f"{self._auth_url}/persona", json=self._persona_body, timeout=TIMEOUT)
        if r.status_code in (200, 201):
            self.authenticated = True
            self.login_time = time.time()
            return True
        return False

    def jwt_remaining(self):
        return None if not self.login_time else max(0, JWT_LIFE - (time.time() - self.login_time))

    def request(self, method, url, **kw):
        kw.setdefault("timeout", TIMEOUT)
        for attempt in range(4):
            try:
                r = self.s.request(method, url, **kw)
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (401, 403):
                with self._lock:
                    status = self.authenticate()
                    if status == "persona":
                        raise PersonaRequired(self.persona_url)
                continue
            return r
        raise RuntimeError("連線重試多次仍失敗")


def fetch_submitted(wq, alpha_id):
    """回傳 (是否已提交, 提交日期或None)。容忍不同帳號層級的欄位差異。"""
    try:
        r = wq.request("GET", f"{API}/alphas/{alpha_id}")
        if r.status_code != 200:
            return None, None
        m = r.json()
        date = m.get("dateSubmitted") or None
        if date:
            return True, date
        st = str(m.get("status", "")).upper()
        if st in ("ACTIVE", "SUBMITTED", "RUNNING", "IS_ACTIVE"):
            return True, None
        if st == "UNSUBMITTED":
            return False, None
        if m.get("submitted") is True or m.get("is_submitted") is True:
            return True, None
        return False, None
    except Exception:
        return None, None


def submit(wq, alpha_id):
    return wq.request("POST", f"{API}/alphas/{alpha_id}/submit")


def submit_and_verify(wq, alpha_id, retries=6, delay=1.0):
    """提交後向伺服器確認。回傳 (是否成功, dateSubmitted 或錯誤訊息)。"""
    r = submit(wq, alpha_id)
    if r.status_code not in (200, 201):
        return False, f"HTTP {r.status_code} {r.text[:120]}"
    for _ in range(retries):
        time.sleep(delay)
        flag, date = fetch_submitted(wq, alpha_id)
        if flag is True:
            return True, date
    flag, date = fetch_submitted(wq, alpha_id)
    if flag is True:
        return True, date
    return False, "伺服器尚未確認為已提交（可能配額滿、驗證失敗或仍在處理中）"


# ─────────────────────────── 資料 ───────────────────────────
def read_meow_candidates(db_path):
    """讀 MeowAlpha 的 gold_bag（可提交候選）。回傳 [{alpha_id,sharpe,fitness,turnover,exp}]。"""
    if not Path(db_path).exists():
        return []
    con = sqlite3.connect(str(db_path))
    out = []
    try:
        try:
            rows = con.execute(
                "SELECT alpha_id, sharpe, fitness, turnover, exp FROM gold_bag").fetchall()
        except sqlite3.OperationalError:
            # 沒有 gold_bag 就退而求其次讀 alpha_result
            rows = con.execute(
                "SELECT alpha_id, sharpe, fitness, turnover, exp FROM alpha_result").fetchall()
        for aid, sh, ft, to, exp in rows:
            out.append({"alpha_id": aid, "sharpe": sh, "fitness": ft,
                        "turnover": to, "exp": exp or ""})
    finally:
        con.close()
    return out


class Tracker:
    """本工具自己的永久記錄：哪些 alpha 已提交。"""
    def __init__(self, path):
        self.lock = threading.Lock()
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.execute("""CREATE TABLE IF NOT EXISTS submissions(
            alpha_id TEXT PRIMARY KEY, submitted INT DEFAULT 0, submitted_at TEXT)""")
        self.con.commit()

    def status_map(self):
        with self.lock:
            return {a: (s, t) for a, s, t in
                    self.con.execute("SELECT alpha_id, submitted, submitted_at FROM submissions")}

    def mark(self, alpha_id, submitted=True, when=None):
        with self.lock:
            self.con.execute(
                "INSERT OR REPLACE INTO submissions(alpha_id, submitted, submitted_at) VALUES(?,?,?)",
                (alpha_id, 1 if submitted else 0,
                 (when or datetime.now().isoformat(timespec="seconds")) if submitted else None))
            self.con.commit()

    def is_submitted(self, alpha_id):
        with self.lock:
            r = self.con.execute(
                "SELECT submitted FROM submissions WHERE alpha_id=?", (alpha_id,)).fetchone()
            return bool(r and r[0])

    def submitted_today(self):
        today = datetime.now().date().isoformat()
        with self.lock:
            return self.con.execute(
                "SELECT COUNT(*) FROM submissions WHERE submitted=1 AND substr(submitted_at,1,10)=?",
                (today,)).fetchone()[0]


def load_creds():
    if CREDS.exists():
        try:
            d = json.loads(CREDS.read_text(encoding="utf-8"))
            return d.get("email", ""), d.get("password", "")
        except Exception:
            pass
    return "", ""


def save_creds(e, p):
    CREDS.write_text(json.dumps({"email": e, "password": p}), encoding="utf-8")
    try:
        os.chmod(CREDS, 0o600)
    except Exception:
        pass


def clear_creds():
    if CREDS.exists():
        CREDS.unlink()


def load_db_path():
    if CFG.exists():
        try:
            return json.loads(CFG.read_text(encoding="utf-8")).get("meow_db", str(MEOW_DB_DEFAULT))
        except Exception:
            pass
    return str(MEOW_DB_DEFAULT)


def save_db_path(p):
    CFG.write_text(json.dumps({"meow_db": p}), encoding="utf-8")


# ─────────────────────────── GUI ───────────────────────────
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog

try:
    import sv_ttk
    _SV = True
except Exception:
    _SV = False


class App:
    def __init__(self, root):
        self.root = root
        root.title("WQ 提交追蹤器")
        root.geometry("860x600")
        self.q = queue.Queue()
        self.wq = None
        self.tracker = Tracker(TRACKER_DB)
        self.meow_path = load_db_path()
        self.cands = []          # 來自 MeowAlpha 的候選
        self.busy = False

        self._build()
        self.root.after(120, self._drain)
        self.root.after(1000, self._tick)
        if _SV:
            try:
                sv_ttk.set_theme("dark")
            except Exception:
                pass

    def _build(self):
        pad = {"padx": 5, "pady": 4}
        # 標題列
        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="⚡ WQ 提交追蹤器", font=("", 16, "bold")).pack(side="left")
        self.lbl_today = ttk.Label(top, text="今日已交 0 / 4", font=("", 13, "bold"),
                                   foreground="#e0a800")
        self.lbl_today.pack(side="right")
        self.lbl_jwt = ttk.Label(top, text="", foreground="#888")
        self.lbl_jwt.pack(side="right", padx=10)

        # 登入
        lf = ttk.LabelFrame(self.root, text="登入 WorldQuant BRAIN")
        lf.pack(fill="x", **pad)
        ttk.Label(lf, text="帳號").grid(row=0, column=0, **pad)
        self.e_email = ttk.Entry(lf, width=30)
        self.e_email.grid(row=0, column=1, **pad)
        ttk.Label(lf, text="密碼").grid(row=0, column=2, **pad)
        self.e_pw = ttk.Entry(lf, width=22, show="•")
        self.e_pw.grid(row=0, column=3, **pad)
        self.remember = tk.BooleanVar(value=CREDS.exists())
        ttk.Checkbutton(lf, text="記住", variable=self.remember).grid(row=0, column=4, **pad)
        self.btn_login = ttk.Button(lf, text="🔑 登入", command=self._login)
        self.btn_login.grid(row=0, column=5, **pad)
        self.lbl_login = ttk.Label(lf, text="● 未登入", foreground="#c44")
        self.lbl_login.grid(row=0, column=6, **pad)
        self.btn_persona = ttk.Button(lf, text="✅ 我已完成辨識，繼續登入", command=self._complete_persona)
        # 預設不顯示，需要生物辨識時才出現
        self._persona_grid = {"row": 1, "column": 0, "columnspan": 7, "sticky": "w", **pad}
        e, p = load_creds()
        if e:
            self.e_email.insert(0, e)
        if p:
            self.e_pw.insert(0, p)

        # MeowAlpha DB 路徑
        df = ttk.Frame(self.root)
        df.pack(fill="x", **pad)
        ttk.Label(df, text="MeowAlpha 候選庫：").pack(side="left")
        self.lbl_db = ttk.Label(df, text=self.meow_path, foreground="#888")
        self.lbl_db.pack(side="left")
        ttk.Button(df, text="選擇…", command=self._pick_db).pack(side="left", padx=6)

        # 工具列
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", **pad)
        self.btn_sync = ttk.Button(bar, text="🔁 讀取候選＋同步狀態", command=self._load_sync, state="disabled")
        self.btn_sync.pack(side="left", padx=3)
        self.btn_pick = ttk.Button(bar, text="🎯 今日精選 4 個", command=self._pick4)
        self.btn_pick.pack(side="left", padx=3)
        self.btn_submit = ttk.Button(bar, text="📤 提交選取", command=self._submit, state="disabled")
        self.btn_submit.pack(side="left", padx=3)
        ttk.Button(bar, text="✓ 標記已提交", command=self._mark).pack(side="left", padx=3)
        ttk.Button(bar, text="🌐 開啟網頁", command=self._open).pack(side="left", padx=3)
        ttk.Button(bar, text="💾 匯出未交清單", command=self._export).pack(side="left", padx=3)
        self.lbl_count = ttk.Label(bar, text="", foreground="#888")
        self.lbl_count.pack(side="right")

        # 表格
        cols = ("done", "alpha_id", "sharpe", "fitness", "turnover", "field", "exp")
        self.tree = ttk.Treeview(self.root, columns=cols, show="headings", height=14)
        heads = {"done": "已提交", "alpha_id": "alpha_id", "sharpe": "sharpe", "fitness": "fitness",
                 "turnover": "turnover", "field": "field", "exp": "expression"}
        widths = {"done": 90, "alpha_id": 95, "sharpe": 60, "fitness": 60, "turnover": 66,
                  "field": 110, "exp": 320}
        for c in cols:
            self.tree.heading(c, text=heads[c], command=lambda cc=c: self._sort(cc))
            self.tree.column(c, width=widths[c], anchor="w")
        self.tree.tag_configure("submitted", foreground="#999")
        self.tree.tag_configure("pick", background="#264d3a")
        self.tree.pack(fill="both", expand=True, padx=5, pady=4)

        # log
        self.txt = scrolledtext.ScrolledText(self.root, height=6, state="disabled", font=("Menlo", 10))
        self.txt.pack(fill="x", padx=5, pady=(0, 6))
        for t, c in [("WARN", "#e07b00"), ("ERR", "#c44"), ("GOOD", "#1a8f3c")]:
            self.txt.tag_config(t, foreground=c)
        self._log("提示：先登入 → 按「🔁 讀取候選＋同步狀態」。之後每天按「🎯 今日精選 4 個」挑著交。")

    # ---------- 動作 ----------
    def _log(self, msg, tag=""):
        self.txt.config(state="normal")
        self.txt.insert("end", msg + "\n", tag)
        self.txt.see("end")
        self.txt.config(state="disabled")

    def _pick_db(self):
        p = filedialog.askopenfilename(title="選擇 MeowAlpha 的 .db",
                                       filetypes=[("SQLite DB", "*.db"), ("所有檔案", "*.*")])
        if p:
            self.meow_path = p
            self.lbl_db.config(text=p)
            save_db_path(p)

    def _login(self):
        email, pw = self.e_email.get().strip(), self.e_pw.get().strip()
        if not email or not pw:
            messagebox.showwarning("缺帳密", "請輸入帳號和密碼")
            return
        self.btn_login.config(state="disabled")
        self.btn_persona.grid_forget()
        self.lbl_login.config(text="● 登入中…", foreground="#888")

        def work():
            wq = WQSession(email, pw)
            try:
                status = wq.authenticate()
            except Exception as ex:
                self.q.put_nowait(("LOGIN_FAIL", str(ex)))
                return
            self.wq = wq  # 不論是否需要辨識，都保留同一條連線
            save_creds(email, pw) if self.remember.get() else clear_creds()
            if status == "ok":
                self.q.put_nowait(("LOGIN_OK", email))
            else:
                self.q.put_nowait(("PERSONA", wq.persona_url))
        threading.Thread(target=work, daemon=True).start()

    def _complete_persona(self):
        if not self.wq:
            return
        self.btn_persona.config(state="disabled")
        self.lbl_login.config(text="● 收尾中…", foreground="#888")

        def work():
            try:
                ok = self.wq.complete_persona()
            except Exception as ex:
                self.q.put_nowait(("LOGIN_FAIL", str(ex)))
                return
            if ok:
                self.q.put_nowait(("LOGIN_OK", self.e_email.get().strip()))
            else:
                self.q.put_nowait(("PERSONA_RETRY", ""))
        threading.Thread(target=work, daemon=True).start()

    def _load_sync(self):
        if not self.wq:
            messagebox.showwarning("尚未登入", "請先登入")
            return
        if self.busy:
            return
        self.cands = read_meow_candidates(self.meow_path)
        if not self.cands:
            messagebox.showinfo("沒讀到候選",
                                f"在這個檔找不到 gold_bag/alpha_result：\n{self.meow_path}\n"
                                "請確認路徑是 MeowAlpha 的 results.db。")
            return
        self._refresh()
        self.busy = True
        self.btn_sync.config(state="disabled")
        smap = self.tracker.status_map()
        todo = [c["alpha_id"] for c in self.cands]
        self._log(f"讀到 {len(self.cands)} 個候選，開始向伺服器同步 {len(todo)} 個的狀態…")

        def work():
            marked, unmarked = 0, 0
            for i, aid in enumerate(todo):
                flag, date = fetch_submitted(self.wq, aid)
                was_local = bool(smap.get(aid, (0, 0))[0])
                if flag is True:
                    self.tracker.mark(aid, True, when=date or "1970-01-01T00:00:00")
                    if not was_local:
                        marked += 1
                elif flag is False and was_local:
                    self.tracker.mark(aid, False)
                    unmarked += 1
                if i and i % 20 == 0:
                    self.q.put_nowait(("LOG", f"…已查 {i}/{len(todo)}"))
                time.sleep(0.3)
            self.q.put_nowait(("SYNC_DONE", marked, unmarked))
        threading.Thread(target=work, daemon=True).start()

    def _rows(self):
        """組合候選 + 已提交狀態，未交在上、已交在下。"""
        smap = self.tracker.status_map()
        rows = []
        for c in self.cands:
            sub, at = smap.get(c["alpha_id"], (0, None))
            rows.append((bool(sub), at, c))
        rows.sort(key=lambda x: (x[0], -(x[2]["sharpe"] or 0)))  # 未交優先，再按 sharpe
        return rows

    def _refresh(self):
        self.tree.delete(*self.tree.get_children())
        sub_n = 0
        for sub, at, c in self._rows():
            done = ("✓ " + (at[:10] if at and at[:4] != "1970" else "")) if sub else ""
            tags = ("submitted",) if sub else ()
            self.tree.insert("", "end", tags=tags, values=(
                done, c["alpha_id"], _f(c["sharpe"]), _f(c["fitness"]), _f(c["turnover"]),
                guess_field(c["exp"]), c["exp"][:70]))
            if sub:
                sub_n += 1
        total = len(self.cands)
        self.lbl_count.config(text=f"候選 {total}｜已交 {sub_n}｜未交 {total - sub_n}")

    def _aid(self, item):
        return self.tree.set(item, "alpha_id")

    def _pick4(self):
        # 從未交裡挑 4 個不同 field
        smap = self.tracker.status_map()
        un = [c for c in self.cands if not smap.get(c["alpha_id"], (0, 0))[0]]
        un.sort(key=lambda c: -(c["sharpe"] or 0))
        picked, used = [], set()
        for c in un:
            f = guess_field(c["exp"])
            if f not in used:
                picked.append(c["alpha_id"])
                used.add(f)
            if len(picked) == 4:
                break
        for c in un:  # 不夠就補
            if len(picked) >= 4:
                break
            if c["alpha_id"] not in picked:
                picked.append(c["alpha_id"])
        if not picked:
            messagebox.showinfo("沒得挑", "目前沒有未提交的候選了。")
            return
        targets = [it for it in self.tree.get_children() if self._aid(it) in picked]
        for it in self.tree.get_children():
            tg = set(self.tree.item(it, "tags"))
            tg.discard("pick")
            self.tree.item(it, tags=tuple(tg))
        for it in targets:
            tg = set(self.tree.item(it, "tags"))
            tg.add("pick")
            self.tree.item(it, tags=tuple(tg))
        if targets:
            self.tree.selection_set(targets)
            self.tree.see(targets[0])
        self._log("🎯 今日精選（已高亮）：" + "、".join(picked), "GOOD")

    def _submit(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("選一個", "請先選一列（可多選）")
            return
        aids = [self._aid(it) for it in sel]
        already = [a for a in aids if self.tracker.is_submitted(a)]
        if already and not messagebox.askyesno(
                "已提交過",
                f"以下紀錄上已交過，仍要再送？\n" + "、".join(already)):
            return
        if len(aids) == 1:
            prompt = f"提交 {aids[0]}？\n（須伺服器確認後才會打勾）"
        else:
            prompt = f"提交這 {len(aids)} 個？\n" + "、".join(aids) + "\n（須伺服器確認後才會打勾）"
        if not messagebox.askyesno("確認提交", prompt):
            return
        self.btn_submit.config(state="disabled")

        def work():
            ok, fail = [], []
            for aid in aids:
                try:
                    success, result = submit_and_verify(self.wq, aid)
                    if success:
                        self.tracker.mark(aid, True, when=result or "1970-01-01T00:00:00")
                        ok.append(aid)
                    else:
                        fail.append(f"{aid}: {result}")
                except Exception as ex:
                    fail.append(f"{aid}: {ex}")
                time.sleep(0.5)
            self.q.put_nowait(("SUBMIT_BATCH", ok, fail))
        threading.Thread(target=work, daemon=True).start()

    def _mark(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("選一個", "請先選要標記的列（可多選）")
            return
        for it in sel:
            self.tracker.mark(self._aid(it), True)
        self._refresh()

    def _open(self):
        sel = self.tree.selection()
        if sel:
            webbrowser.open(f"{PLATFORM}/alpha/{self._aid(sel[0])}")

    def _export(self):
        smap = self.tracker.status_map()
        un = [c for c in self.cands if not smap.get(c["alpha_id"], (0, 0))[0]]
        if not un:
            messagebox.showinfo("沒有未交", "目前沒有未提交的候選。")
            return
        path = APP_DIR / "未交清單.csv"
        with open(path, "w", newline="", encoding="utf-8") as fp:
            w = csv.writer(fp)
            w.writerow(["alpha_id", "sharpe", "fitness", "turnover", "field", "expression", "連結"])
            for c in sorted(un, key=lambda x: -(x["sharpe"] or 0)):
                w.writerow([c["alpha_id"], c["sharpe"], c["fitness"], c["turnover"],
                            guess_field(c["exp"]), c["exp"], f"{PLATFORM}/alpha/{c['alpha_id']}"])
        messagebox.showinfo("已匯出", f"{path}")

    def _sort(self, col):
        items = [(self.tree.set(k, col), k) for k in self.tree.get_children("")]

        def conv(v):
            try:
                return float(v)
            except (ValueError, TypeError):
                return v
        items.sort(key=lambda x: conv(x[0]), reverse=True)
        for i, (_, k) in enumerate(items):
            self.tree.move(k, "", i)

    # ---------- 週期 ----------
    def _drain(self):
        try:
            while True:
                kind, msg = self.q.get_nowait()
                if kind == "LOGIN_OK":
                    self.lbl_login.config(text=f"● 已登入：{msg}", foreground="#1a8f3c")
                    self.btn_login.config(state="normal")
                    self.btn_persona.grid_forget()
                    self.btn_sync.config(state="normal")
                    self.btn_submit.config(state="normal")
                    self._log("登入成功。按「🔁 讀取候選＋同步狀態」把資料抓進來。", "GOOD")
                elif kind == "LOGIN_FAIL":
                    self.lbl_login.config(text="● 登入失敗", foreground="#c44")
                    self.btn_login.config(state="normal")
                    self.btn_persona.config(state="normal")
                    messagebox.showerror("登入失敗", msg)
                elif kind == "PERSONA":
                    self.lbl_login.config(text="● 等待生物辨識", foreground="#e07b00")
                    self.btn_login.config(state="normal")
                    self.btn_persona.config(state="normal")
                    self.btn_persona.grid(**self._persona_grid)
                    self._log("① 到下面網址用瀏覽器完成臉部辨識（已複製到剪貼簿、也幫你開了）：", "WARN")
                    self._log(msg, "WARN")
                    self._log("② 完成後回來按「✅ 我已完成辨識，繼續登入」。別按「登入」重來！", "WARN")
                    try:
                        self.root.clipboard_clear()
                        self.root.clipboard_append(msg)
                        webbrowser.open(msg)
                    except Exception:
                        pass
                elif kind == "PERSONA_RETRY":
                    self.btn_persona.config(state="normal")
                    self.lbl_login.config(text="● 辨識尚未完成", foreground="#e07b00")
                    messagebox.showwarning("還沒完成",
                                           "伺服器顯示生物辨識還沒做完。\n"
                                           "請在瀏覽器把臉部辨識整個跑完，再按一次「✅ 我已完成辨識」。")
                elif kind == "SYNC_DONE":
                    self.busy = False
                    self.btn_sync.config(state="normal")
                    self._refresh()
                    marked, unmarked = msg
                    parts = [f"新標記 {marked} 個"]
                    if unmarked:
                        parts.append(f"移除 {unmarked} 個假陽性")
                    self._log(f"🔁 同步完成：{'，'.join(parts)}。", "GOOD")
                elif kind == "SUBMIT_BATCH":
                    self.btn_submit.config(state="normal")
                    self._refresh()
                    ok, fail = msg
                    if ok:
                        self._log(f"📤 已提交（伺服器確認）：{'、'.join(ok)}", "GOOD")
                    if fail:
                        self._log("📤 提交失敗：\n" + "\n".join(fail), "ERR")
                        title = "部分提交失敗" if ok else "提交失敗"
                        messagebox.showerror(title, "\n".join(fail))
                elif kind == "SUBMIT_FAIL":
                    self.btn_submit.config(state="normal")
                    messagebox.showerror("提交失敗", msg)
                elif kind == "LOG":
                    self._log(msg)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _tick(self):
        n = self.tracker.submitted_today()
        self.lbl_today.config(text=f"今日已交 {n} / 4",
                              foreground="#1a8f3c" if n >= 4 else "#e0a800")
        if self.wq:
            rem = self.wq.jwt_remaining()
            if rem is not None:
                mm = int(rem // 60)
                col = "#cc0000" if rem <= 0 else "#e07b00" if rem < 600 else "#1a8f3c"
                self.lbl_jwt.config(text=("JWT 過期" if rem <= 0 else f"JWT {mm//60}h{mm%60:02d}m"),
                                    foreground=col)
        self.root.after(1000, self._tick)


def _f(v):
    try:
        return f"{float(v):.3f}"
    except (ValueError, TypeError):
        return ""


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
