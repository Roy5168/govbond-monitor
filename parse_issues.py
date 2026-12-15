#!/usr/bin/env python3
"""取得各期公債的官方發行日與年期，寫進 data/issues.csv。

預設來源是中央銀行開放資料的「中央公債標售概況表」CSV，每有新券標售就會更新：
    https://www.cbc.gov.tw/public/data/OpenData/國庫局/債券科/Bond-Auction-Results.csv
連不到網路時，也可以改吃財政部「中央公債標售概況表」PDF（欄位相同）。

用法：
    python3 parse_issues.py                    # 抓官方 CSV（建議）
    python3 parse_issues.py 標售概況表.pdf      # 改用本機 PDF
    python3 parse_issues.py 來源 輸出.csv       # 指定輸出位置

期別對照券號：A ＋ 民國年後兩碼 ＋ 類別（甲=1、乙=2）＋ 序號兩碼，例如 115甲8 → A15108。
期別前的 ※ 是增額發行（不改首次發行日，只記最近一次增額）；Δ／△ 是可分割公債。

開放資料 CSV 偶有誤植（2026-12-01 查到：115甲10 把標售日 11/4 寫成發行日、實為 11/9），
所以另用央行「公債開標結果」新聞稿（RSS 可回溯約兩年）逐期核對，兩者不同時以新聞稿為準。
開標結果新聞稿寫的是「原訂」發行日：遇颱風等天災停止上班時，央行會在電子公布欄另發
「「115甲9期」公債順延至115年10月27日發行」這類公告，後發的順延公告優先（115甲9 原訂 10/23、
實際 10/27 發行）。兩種公告的解析結果都快取在 data/issue_press.csv（順延公告的 orig 欄為原訂日），
每次只抓新出現的幾篇。
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "data" / "issues.csv"
CSV_URL = ("https://www.cbc.gov.tw/public/data/OpenData/"
           "%E5%9C%8B%E5%BA%AB%E5%B1%80/%E5%82%B5%E5%88%B8%E7%A7%91/Bond-Auction-Results.csv")
PRESS_RSS = "https://www.cbc.gov.tw/tw/rss-302-1.xml"
PRESS_CACHE = HERE / "data" / "issue_press.csv"
PRESS_TITLE = re.compile(r"(增額發行)?\s*(\d{2,3})年(甲|乙)類第(\d{1,2})期.*公債開標結果")
PRESS_ISSUE = re.compile(r"發行日期[：:]\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
BOARD_RSS = "https://www.cbc.gov.tw/tw/rss-459-1.xml"            # 電子公布欄：發行日順延公告
BOARD_TITLE = re.compile(r"「(\d{2,3})(甲|乙)(\d{1,2})期」.*公債.*順延")
BOARD_SHIFT = re.compile(r"原訂\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*發行.*?"
                         r"順延至\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*發行")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

PERIOD = re.compile(r"^([※Δ△\s]*)(\d{2,3})([甲乙])(\d{1,2})$")
ROC_DATE = re.compile(r"^(\d{2,3})[.\-/](\d{1,2})[.\-/](\d{1,2})$")
PDF_ROW = re.compile(r"^\s*([※Δ△]*)\s*(\d{2,3})([甲乙])(\d{1,2})\s+"
                     r"(\d{2,3})\.(\d{2})\.(\d{2})\s+(\d{1,2})\s", re.M)
PDF_UPDATED = re.compile(r"更新日期：(\d{2,3})年(\d{1,2})月(\d{1,2})日")


def code_of(roc_year: str, cls: str, seq: str) -> str:
    return f"A{int(roc_year) % 100:02d}{1 if cls == '甲' else 2}{int(seq):02d}"


def iso_of(roc_y: int, m: int, d: int) -> str:
    return f"{1911 + roc_y}-{m:02d}-{d:02d}"


# ────────────────────────── 來源：央行開放資料 CSV ──────────────────────────
def rows_from_csv(blob: bytes):
    text = blob.decode("utf-8-sig", errors="replace")
    for r in csv.DictReader(io.StringIO(text)):
        p = PERIOD.match((r.get("期別") or "").strip())
        d = ROC_DATE.match((r.get("發行日期") or "").strip())
        if not p or not d:
            continue
        mark, yy, cls, seq = p.groups()
        try:
            tenor = int(float(r.get("年期") or 0))
        except ValueError:
            continue
        if not tenor:
            continue
        try:
            amount = float(r.get("實際發行額") or "")      # 億元；判斷是否為正常規模的指標券用
        except ValueError:
            amount = None
        yield dict(code=code_of(yy, cls, seq), period=f"{yy}{cls}{seq}",
                   tenor=tenor,
                   day=iso_of(int(d.group(1)), int(d.group(2)), int(d.group(3))),
                   reopen="※" in mark, amount=amount)


def fetch_csv() -> bytes:
    req = urllib.request.Request(CSV_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


# ────────────────────────── 來源：標售概況表 PDF ──────────────────────────
def pdf_text(pdf: Path) -> str:
    if shutil.which("pdftotext"):
        return subprocess.run(["pdftotext", "-layout", str(pdf), "-"],
                              capture_output=True, text=True, check=True).stdout
    try:
        import pdfplumber
    except ImportError:
        sys.exit("需要 pdftotext（brew install poppler）或 Python 套件 pdfplumber")
    with pdfplumber.open(pdf) as doc:
        return "\n".join(p.extract_text() or "" for p in doc.pages)


def rows_from_pdf(text: str):
    for mark, yy, cls, seq, dy, dm, dd, tenor in PDF_ROW.findall(text):
        yield dict(code=code_of(yy, cls, seq), period=f"{yy}{cls}{seq}", tenor=int(tenor),
                   day=iso_of(int(dy), int(dm), int(dd)), reopen="※" in mark)


# ─────────────────── 核對：央行「公債開標結果」新聞稿 ───────────────────
def _get(url: str, timeout=30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _items(rss: str):
    for item in re.findall(r"<item>(.*?)</item>", rss, re.S):
        title = re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(r"<title>(.*?)</title>", item, re.S) or [None, ""])[1]).strip()
        link = (re.search(r"<link>(.*?)</link>", item, re.S) or [None, ""])[1].strip()
        yield title, link


def _page_text(url: str) -> str:
    return re.sub(r"[\s　]+", " ", re.sub(r"<[^>]+>", " ", _get(url)))


def press_dates(quiet: bool = True) -> dict:
    """回傳 {(期別, 是否增額): [發行日, …]}，已套用順延公告。

    開標結果新聞稿（開標當天發布）寫的是原訂發行日；遇天災順延時，央行電子公布欄會另發
    「「115甲9期」公債順延至…發行」公告（原訂 10/23 → 實際 10/27），後發的順延公告優先。
    快取 data/issue_press.csv（url 為鍵；順延公告的 orig 欄是原訂日），每次只抓 RSS 裡還沒解析過的。
    抓不到 RSS 時只用快取，不影響主流程。
    """
    cache = {}
    if PRESS_CACHE.exists():
        with PRESS_CACHE.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                r["orig"] = r.get("orig") or ""
                cache[r["url"]] = r
    added = 0
    for rss_url, kind in ((PRESS_RSS, "result"), (BOARD_RSS, "shift")):
        try:
            for title, link in _items(_get(rss_url)):
                if not link or link in cache:
                    continue
                if kind == "result":
                    m = PRESS_TITLE.search(title)
                    if not m:
                        continue
                    d = PRESS_ISSUE.search(_page_text(link))
                    if not d:
                        continue
                    row = {"period": f"{m.group(2)}{m.group(3)}{m.group(4)}", "reopen": "1" if m.group(1) else "0",
                           "issue": iso_of(int(d.group(1)), int(d.group(2)), int(d.group(3))), "orig": ""}
                else:
                    m = BOARD_TITLE.search(title)
                    if not m:
                        continue
                    d = BOARD_SHIFT.search(_page_text(link))
                    if not d:
                        continue
                    row = {"period": f"{m.group(1)}{m.group(2)}{m.group(3)}", "reopen": "",
                           "issue": iso_of(int(d.group(4)), int(d.group(5)), int(d.group(6))),
                           "orig": iso_of(int(d.group(1)), int(d.group(2)), int(d.group(3)))}
                cache[link] = dict(row, title=title, url=link)
                added += 1
        except Exception as e:                   # noqa: BLE001 - 核對來源失敗不能擋住更新
            if not quiet:
                print(f"{'開標結果新聞稿' if kind == 'result' else '電子公布欄順延公告'}抓取失敗（{e}），沿用快取")
    if added:
        PRESS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with PRESS_CACHE.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["period", "reopen", "issue", "title", "url", "orig"])
            w.writeheader()
            for r in sorted(cache.values(), key=lambda r: (r["issue"], r["period"], r["orig"])):
                w.writerow({k: r.get(k, "") for k in w.fieldnames})
        if not quiet:
            print(f"開標結果／順延公告：新增 {added} 篇（快取共 {len(cache)} 篇）")
    out: dict = {}
    shifts: dict = {}
    for r in cache.values():
        if r["orig"]:
            shifts[(r["period"], r["orig"])] = r["issue"]
        else:
            out.setdefault((r["period"], r["reopen"] == "1"), []).append(r["issue"])
    for (period, _), days in out.items():          # 順延公告優先；連續順延也一路套到底
        for i, d in enumerate(days):
            seen = set()
            while (period, d) in shifts and d not in seen:
                seen.add(d)
                d = shifts[(period, d)]
            days[i] = d
    return out


def correct_with_press(rows, press: dict):
    """CSV 每一列的發行日與同期同類（首次／增額）新聞稿比對；差 15 天內視為同一次發行，以新聞稿為準。"""
    fixed = []
    for r in rows:
        cands = press.get((r["period"], r["reopen"]), [])
        if cands:
            best = min(cands, key=lambda d: abs(date.fromisoformat(d) - date.fromisoformat(r["day"])))
            gap = abs((date.fromisoformat(best) - date.fromisoformat(r["day"])).days)
            if 0 < gap <= 15:
                fixed.append(f"{'※' if r['reopen'] else ''}{r['period']} {r['day']}→{best}")
                r = dict(r, day=best, corrected=r["day"])
        yield r
    correct_with_press.last = fixed


# ────────────────────────── 彙整並輸出 ──────────────────────────
def collect(rows):
    """同一期會有首次發行與多次增額；首次發行日取最早的非增額列。"""
    issues: dict[str, dict] = {}
    for r in rows:
        e = issues.setdefault(r["code"], {"period": r["period"], "tenor": r["tenor"],
                                          "issue": r["day"], "reopens": [], "fix": "", "amount": None})
        if r.get("corrected"):
            e["fix"] += f"{'增額' if r['reopen'] else '發行日'}依開標結果新聞稿更正（開放資料誤為 {r['corrected']}）；"
        if r["reopen"]:
            e["reopens"].append(r["day"])
        else:
            if r["day"] <= e["issue"] or e["amount"] is None:
                e["issue"] = min(e["issue"], r["day"])
                e["amount"] = r.get("amount")           # 首次發行額（不含增額）
            e["tenor"] = r["tenor"]
    return issues


def write(issues: dict, out: Path, source: str, updated: str):
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "period", "tenor", "issue", "reopens", "amount", "updated", "source"])
        for code in sorted(issues):
            e = issues[code]
            amt = e.get("amount")
            w.writerow([code, e["period"], e["tenor"], e["issue"],
                        ";".join(sorted(e["reopens"])), "" if amt is None else f"{amt:g}", updated,
                        source + ("；" + e["fix"].rstrip("；") if e.get("fix") else "")])


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    src = Path(args[0]).expanduser() if args and args[0].lower().endswith(".pdf") else None
    out = Path(args[1]).expanduser() if len(args) > 1 else OUT

    if src:
        issues = collect(rows_from_pdf(pdf_text(src)))
        m = PDF_UPDATED.search(pdf_text(src))
        updated = iso_of(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else ""
        source = f"標售概況表 PDF（{src.name}）"
    else:
        issues = collect(correct_with_press(rows_from_csv(fetch_csv()), press_dates(quiet=False)))
        updated = date.today().isoformat()
        source = "中央銀行開放資料 Bond-Auction-Results.csv"
        for x in getattr(correct_with_press, "last", []):
            print(f"依開標結果新聞稿更正：{x}")

    if not issues:
        sys.exit("來源中找不到「期別＋發行日期＋年期」的資料列，格式可能改了")

    latest = max(e["issue"] for e in issues.values())
    write(issues, out, source, updated)
    print(f"來源：{source}")
    print(f"輸出：{out}（{len(issues)} 期，發行日 "
          f"{min(e['issue'] for e in issues.values())} ～ {latest}）")
    print(f"最新一期：" + "、".join(
        f"{e['period']}（{c}）{e['issue']}"
        for c, e in sorted(issues.items(), key=lambda kv: kv[1]["issue"])[-3:]))
    print(f"增額發行紀錄 {sum(len(e['reopens']) for e in issues.values())} 筆")
    return issues


def refresh(quiet: bool = True):
    """給 update.py 呼叫：抓最新官方資料，失敗就沿用現有檔案。"""
    try:
        issues = collect(correct_with_press(rows_from_csv(fetch_csv()), press_dates(quiet)))
        if not issues:
            raise ValueError("來源沒有可用資料列")
        if not quiet:
            for x in getattr(correct_with_press, "last", []):
                print(f"依開標結果新聞稿更正：{x}")
        write(issues, OUT, "中央銀行開放資料 Bond-Auction-Results.csv", date.today().isoformat())
        if not quiet:
            print(f"官方發行資料已更新：{len(issues)} 期")
        return issues
    except Exception as e:                                   # noqa: BLE001 - 沒網路就沿用舊檔
        print(f"（官方發行資料更新失敗，沿用現有 {OUT.name}：{e}）")
        return None


if __name__ == "__main__":
    main(sys.argv[1:])
