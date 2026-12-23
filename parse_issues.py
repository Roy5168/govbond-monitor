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

還本付息用的資料（V1.5）：
  issues.csv 的 coupon 欄＝票面利率（%），tranches 欄＝每次發行的「發行日:實際發行額（億元）」（首次＋各次增額）。
  開放資料常晚好幾週才收錄增額（115甲9 於 2026-12-10 增額 250 億元，12-23 仍未收錄），
  所以新聞稿有、開放資料沒有的發行會先用新聞稿的金額補上，開放資料收錄後自動改用開放資料。
  data/debt_service.csv＝央行「中央公債還本付息概況表」逐月實際數，只用來核對本工具的推算。
  data/legacy_issues.csv＝標售表起始（94 年）以前發行、至今未到期的券，由原始新聞稿人工建檔。
"""
from __future__ import annotations

import csv
import io
import math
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
DEBT_URL = ("https://www.cbc.gov.tw/public/data/OpenData/"
            "%E5%9C%8B%E5%BA%AB%E5%B1%80/%E5%82%B5%E5%88%B8%E7%A7%91/TB11.CSV")   # 中央公債還本付息概況表
DEBT_OUT = HERE / "data" / "debt_service.csv"
DEBT_ROW = re.compile(r"^\s*(\d{2,3})年(\d{1,2})月\s*$")
# 開放資料的發行日誤植，且早於新聞稿 RSS 可回溯的範圍，逐筆查證後人工更正：{(期別, 是否增額): (誤植, 正確)}
# 2026-12-23 已把 111～115 年 93 篇開標結果新聞稿全部比對過，RSS 範圍以外只有這三筆錯
ISSUE_FIX = {
    ("111甲10", False): ("2022-10-12", "2022-10-17"),   # 誤植為標售日；央行新聞稿 111 年第 168 號 cp-302-155624
    ("111乙1", False): ("2021-01-10", "2022-01-10"),    # 年份誤植；央行新聞稿 cp-302-145248
    ("111甲7", True): ("2022-06-30", "2022-08-15"),     # 誤植為首次發行日；央行新聞稿 cp-302-153332
}
PRESS_RSS = "https://www.cbc.gov.tw/tw/rss-302-1.xml"
PRESS_CACHE = HERE / "data" / "issue_press.csv"
PRESS_TITLE = re.compile(r"(增額發行)?\s*(\d{2,3})年(甲|乙)類第(\d{1,2})期.*公債開標結果")
PRESS_TENOR = re.compile(r"(\d{1,2})\s*年期")
PRESS_AMT = re.compile(r"實際發行額[：:]\s*(?:新臺幣)?\s*([\d,]+(?:\.\d+)?)\s*億元")          # 第一個＝競標＋代售合計
PRESS_CPN = re.compile(r"票面利率[：:][^（]*?年息百分之\s*([\d.]+)")
PRESS_FIELDS = ["period", "reopen", "issue", "title", "url", "orig", "tenor", "amount", "coupon"]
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


def _num(v):
    """文字 → 數值；空白、非數字、NaN、無限大、負數都當成沒有資料。"""
    try:
        x = float(str(v).replace(",", ""))
    except ValueError:
        return None
    return x if math.isfinite(x) and x >= 0 else None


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
        amount = _num(r.get("實際發行額"))               # 億元；判斷是否為正常規模的指標券用
        coupon = _num(r.get("票面利率"))
        yield dict(code=code_of(yy, cls, seq), period=f"{yy}{cls}{seq}",
                   tenor=tenor,
                   day=iso_of(int(d.group(1)), int(d.group(2)), int(d.group(3))),
                   reopen="※" in mark, amount=amount, coupon=coupon)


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
                   day=iso_of(int(dy), int(dm), int(dd)), reopen="※" in mark, amount=None, coupon=None)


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


def _press_detail(text: str) -> dict:
    """開標結果新聞稿內文的實際發行額與票面利率；抓不到就留空（之後每次更新會再試）。"""
    a, c = PRESS_AMT.search(text), PRESS_CPN.search(text)
    a, c = _num(a.group(1)) if a else None, _num(c.group(1)) if c else None
    return {"amount": "" if a is None else f"{a:.10g}", "coupon": "" if c is None else f"{c:g}"}


def press_dates(quiet: bool = True) -> dict:
    """回傳 {(期別, 是否增額): [{day, tenor, amount, coupon}, …]}，已套用順延公告。

    開標結果新聞稿（開標當天發布）寫的是原訂發行日；遇天災順延時，央行電子公布欄會另發
    「「115甲9期」公債順延至…發行」公告（原訂 10/23 → 實際 10/27），後發的順延公告優先。
    快取 data/issue_press.csv（url 為鍵；順延公告的 orig 欄是原訂日），每次只抓 RSS 裡還沒解析過的。
    抓不到 RSS 時只用快取，不影響主流程。
    """
    cache = {}
    if PRESS_CACHE.exists():
        with PRESS_CACHE.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                for k in PRESS_FIELDS:
                    r[k] = r.get(k) or ""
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
                    try:
                        text = _page_text(link)
                    except Exception:            # noqa: BLE001 - 單篇讀不到，下次更新再試
                        continue
                    d = PRESS_ISSUE.search(text)
                    if not d:
                        continue
                    ty = PRESS_TENOR.search(title)
                    row = {"period": f"{m.group(2)}{m.group(3)}{m.group(4)}", "reopen": "1" if m.group(1) else "0",
                           "issue": iso_of(int(d.group(1)), int(d.group(2)), int(d.group(3))), "orig": "",
                           "tenor": ty.group(1) if ty else "", **_press_detail(text)}
                else:
                    m = BOARD_TITLE.search(title)
                    if not m:
                        continue
                    try:
                        d = BOARD_SHIFT.search(_page_text(link))
                    except Exception:            # noqa: BLE001
                        continue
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
    # 沒有金額或票面利率的列補抓；每次最多 10 篇、逐日輪替，連續失敗 3 次就停，避免拖慢每日更新
    todo = sorted((r for r in cache.values() if not r["orig"] and r["reopen"] != "" and not (r["amount"] and r["coupon"])),
                  key=lambda r: r["issue"], reverse=True)
    if len(todo) > 10:
        k = date.today().toordinal() * 10 % len(todo)
        todo = todo[k:] + todo[:k]
    miss = 0
    for r in todo[:10]:
        try:
            got = _press_detail(_page_text(r["url"]))
            miss = 0
        except Exception:                        # noqa: BLE001 - 下次更新再試
            miss += 1
            if miss >= 3:
                break
            continue
        ty = PRESS_TENOR.search(r["title"])
        new = {k: v for k, v in dict(got, tenor=ty.group(1) if ty else "").items() if v and v != r[k]}
        if new:
            r.update(new)
            added += 1
    if added:
        _replace(PRESS_CACHE, PRESS_FIELDS, ([r.get(k, "") for k in PRESS_FIELDS] for r in
                 sorted(cache.values(), key=lambda r: (r["issue"], r["period"], r["orig"]))))
        if not quiet:
            print(f"開標結果／順延公告：新增或補齊 {added} 篇（快取共 {len(cache)} 篇）")
    out: dict = {}
    shifts: dict = {}
    seq = lambda r: int((re.search(r"cp-\d+-(\d+)", r["url"]) or [0, 0])[1])
    for r in sorted(cache.values(), key=seq):      # 網址流水號由舊到新，更正稿排在原稿之後
        code = code_of(*PERIOD.match(r["period"]).groups()[1:])
        if r["orig"]:
            shifts[(code, r["orig"])] = r["issue"]
        else:
            out.setdefault((code, r["reopen"] == "1"), []).append(
                {"period": r["period"], "day": r["issue"], "orig": r["issue"],
                 "tenor": r["tenor"], "amount": r["amount"], "coupon": r["coupon"]})
    for (code, reopen), items in out.items():      # 順延公告優先；連續順延也一路套到底
        for it in items:
            d, seen = it["day"], set()
            while (code, d) in shifts and d not in seen:
                seen.add(d)
                d = shifts[(code, d)]
            it["day"] = d
        merged: list = []                          # 同一次發行若有兩篇公告（例如更正稿），以後發的為準
        for it in items:                           # 歷來同券兩次發行最短相隔 22 天，15 天內就是同一次
            same = next((m for m in merged if _days(m["day"], it["day"]) <= 15), None)
            if same is None:
                merged.append(it)
            else:
                same.update({k: v for k, v in it.items() if v})
        out[(code, reopen)] = merged
    return out


def _days(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _match(rs: list, cs: list) -> dict:
    """開放資料列與新聞稿的一對一配對 {列序: 新聞稿序}。

    日期相同的先鎖定；其餘在 15 天內的組合取「配對數最多」，同數量時金額相同者多、日期差小者優先。
    同一期最多兩三次增額，直接窮舉即可。
    """
    hit = {}
    for i, r in enumerate(rs):
        same = [j for j, c in enumerate(cs) if c["day"] == r["day"] and j not in hit.values()]
        if same:
            hit[i] = min(same, key=lambda j: _num(cs[j]["amount"]) != r["amount"])
    left = [i for i in range(len(rs)) if i not in hit]

    def best(k, used):
        if k == len(left):
            return (0, 0, 0), {}
        r, (score, got) = rs[left[k]], best(k + 1, used)
        for j, c in enumerate(cs):
            gap = min(_days(c["day"], r["day"]), _days(c["orig"], r["day"]))
            if j not in used and gap <= 15:
                (a, b, d), g = best(k + 1, used | {j})
                cand = (a + 1, b + (_num(c["amount"]) == r["amount"]), d - gap)
                if cand > score:
                    score, got = cand, {**g, left[k]: j}
        return score, got

    return {**hit, **best(0, frozenset(hit.values()))[1]}


def correct_with_press(rows, press: dict):
    """核對開放資料的每一列，並補上開放資料還沒收錄的發行。

    1. 人工查證過的誤植先更正（ISSUE_FIX）。
    2. 同券同類（首次／增額）的列與新聞稿一對一配對：日期相同者優先，其次金額相同、日期最近；
       差 15 天內視為同一次發行，日期以新聞稿為準，缺漏的金額與票面利率也由新聞稿補齊。
    3. 新聞稿有、開放資料沒有的發行才補一列。首次發行一期只有一次，開放資料已有首次發行列時
       絕不再補（日期差太多要人工查證後寫進 ISSUE_FIX），否則餘額會重複計入。
    """
    fixed = []
    correct_with_press.last = fixed
    tag = lambda r: f"{'※' if r['reopen'] else ''}{r['period']}"
    groups: dict = {}
    for r in rows:
        fix = ISSUE_FIX.get((r["period"], r["reopen"]))
        if fix and r["day"] == fix[0]:
            fixed.append(f"{tag(r)} {r['day']}→{fix[1]}（人工查證）")
            r = dict(r, day=fix[1], corrected=f"{'增額' if r['reopen'] else ''}發行日已查證更正（開放資料誤為 {fix[0]}）")
        groups.setdefault((r["code"], r["reopen"]), []).append(r)
    out = []
    for key in list(groups) + [k for k in press if k not in groups]:
        rs, cs = groups.get(key, []), press.get(key, [])
        hit = _match(rs, cs)
        used = set(hit.values())
        for i, r in enumerate(rs):
            if i in hit:
                c, r = cs[hit[i]], dict(r)
                if c["day"] != r["day"]:
                    fixed.append(f"{tag(r)} {r['day']}→{c['day']}")
                    r["corrected"] = f"{'增額' if r['reopen'] else '發行日'}依開標結果新聞稿更正（開放資料誤為 {r['day']}）"
                    r["day"] = c["day"]
                for k in ("amount", "coupon"):
                    if r[k] is None:
                        r[k] = _num(c[k])
            out.append(r)
        code, reopen = key
        for j, c in enumerate(cs):
            if j in used:
                continue
            label = f"{'※' if reopen else ''}{c['period']} {c['day']}"
            if rs and not reopen:
                fixed.append(f"{label} 與開放資料的首次發行日 {rs[0]['day']} 差太多，沒有採用，請人工查證")
            elif c["tenor"] and (reopen or c["amount"]):
                # 增額讀不到金額時留空值，頁面會標示；首次發行額不明則先不收，以免小額專案券被當成指標券
                fixed.append(f"{label} {c['amount'] or '金額不明'} 億元（開放資料未收錄，依新聞稿補上）")
                out.append(dict(code=code, period=c["period"], tenor=int(c["tenor"]), day=c["day"], reopen=reopen,
                                amount=_num(c["amount"]), coupon=_num(c["coupon"]),
                                corrected=f"{'增額' if reopen else ''} {c['day']} 發行開放資料未收錄，依開標結果新聞稿補上".strip()))
    return out


def old_rows(path: Path = OUT) -> dict:
    """現有 issues.csv 的原始列（券號 → 列），用來判斷新抓的資料是否短少。"""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {r["code"]: r for r in csv.DictReader(f)}


def _tranches(r: dict) -> list:
    """issues.csv 的 tranches 欄 → [(發行日, 億元或 None), …]"""
    return [(d, _num(a)) for d, a in (x.split(":") for x in (r.get("tranches") or "").split(";") if ":" in x)]


def from_open_data(quiet: bool = True) -> dict:
    """抓開放資料並核對。內容異常（錯誤頁、欄名改了、檔案截斷）就拋錯，讓呼叫端沿用現有檔案。"""
    rows = list(rows_from_csv(fetch_csv()))
    if len(rows) < 300:                            # 2026-12 為 370 列，只會愈來愈多
        raise ValueError(f"開放資料只讀到 {len(rows)} 列，內容可能不完整")
    blank = sum(r["amount"] is None or r["coupon"] is None for r in rows)
    if blank > len(rows) * 0.05:
        raise ValueError(f"開放資料有 {blank} 列讀不到發行額或票面利率，欄名可能改了")
    issues = collect(correct_with_press(rows, press_dates(quiet)))
    known = lambda tr: len({t for t in tr if t[1] is not None})
    lost = sorted(c for c, r in old_rows().items()
                  if c not in issues or known(issues[c]["tranches"]) < known(_tranches(r))
                  or (_num(r.get("coupon")) is not None and issues[c]["coupon"] is None))
    if lost:                                       # 券不見了、某一期的增額變少，或原有的金額與利率變成空白
        raise ValueError(f"發行紀錄比現有檔案少（{'、'.join(lost[:5])}{'等' if len(lost) > 5 else ''}），請查證")
    return issues


def _replace(path: Path, header: list, rows):
    """寫到暫存檔再換上，中途失敗不會留下半個檔。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    tmp.replace(path)


# ────────────────────────── 彙整並輸出 ──────────────────────────
def collect(rows):
    """同一期會有首次發行與多次增額；首次發行日取最早的非增額列。

    只找得到增額、找不到首次發行的期別不收（用增額日當發行日會排錯付息日與到期日）。
    某次發行缺金額時保留空值，頁面會標示該期資料不完整，不會默默少算。
    """
    rows = list(rows)
    has_first = {r["code"] for r in rows if not r["reopen"]}
    issues: dict[str, dict] = {}
    for r in rows:
        if r["code"] not in has_first:
            continue
        e = issues.setdefault(r["code"], {"period": r["period"], "tenor": r["tenor"], "issue": "", "reopens": [],
                                          "fix": "", "amount": None, "coupon": None, "tranches": []})
        if r.get("corrected"):
            e["fix"] += r["corrected"] + "；"
        if r["coupon"] is not None and (e["coupon"] is None or not r["reopen"]):
            e["coupon"] = r["coupon"]                   # 增額的票面利率與首次發行相同
        e["tranches"].append((r["day"], r["amount"]))
        if r["reopen"]:
            e["reopens"].append(r["day"])
        elif not e["issue"] or r["day"] < e["issue"]:
            e.update(issue=r["day"], amount=r["amount"], tenor=r["tenor"])   # amount＝首次發行額（不含增額）
    return issues


def write(issues: dict, out: Path, source: str, updated: str):
    num = lambda v, f="g": "" if v is None else format(v, f)
    _replace(out, ["code", "period", "tenor", "issue", "reopens", "amount", "updated", "source", "coupon", "tranches"],
             ([c, e["period"], e["tenor"], e["issue"], ";".join(sorted(e["reopens"])), num(e["amount"]), updated,
               source + ("；" + e["fix"].rstrip("；") if e["fix"] else ""), num(e["coupon"]),
               ";".join(f"{d}:{num(a, '.10g')}" for d, a in sorted(e["tranches"], key=lambda t: t[0]))]
              for c, e in sorted(issues.items())))


# ────────────────────── 核對用：央行「中央公債還本付息概況表」 ──────────────────────
def refresh_debt(quiet: bool = True) -> bool:
    """逐月實際還本、付息（億元）→ data/debt_service.csv；抓不到或格式不對就沿用舊檔。"""
    try:
        req = urllib.request.Request(DEBT_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8-sig", errors="replace")
        rows = {}
        for r in csv.reader(io.StringIO(text)):
            m = DEBT_ROW.match(r[0]) if r else None
            if m and len(r) >= 3 and 1 <= int(m.group(2)) <= 12:
                rows[f"{1911 + int(m.group(1))}-{int(m.group(2)):02d}"] = (float(r[1].replace(",", "")), float(r[2].replace(",", "")))
        if len(rows) < 12 or not all(math.isfinite(v) and v >= 0 for r in rows.values() for v in r):
            raise ValueError(f"讀到 {len(rows)} 個月，格式可能改了")
        if DEBT_OUT.exists():
            with DEBT_OUT.open(encoding="utf-8-sig", newline="") as f:
                lost = {r["ym"] for r in csv.DictReader(f)} - set(rows)
            if lost:
                raise ValueError(f"比現有檔案少 {len(lost)} 個月（{max(lost)} 等）")
        _replace(DEBT_OUT, ["ym", "principal", "interest"],
                 ([ym, f"{p:.10g}", f"{i:.10g}"] for ym, (p, i) in sorted(rows.items())))
        if not quiet:
            print(f"還本付息概況表：{len(rows)} 個月，至 {max(rows)}")
        return True
    except Exception as e:                                   # noqa: BLE001 - 只用來核對，失敗不擋更新
        print(f"（中央公債還本付息概況表更新失敗，沿用現有檔案：{e}）")
        return False


def keep_verified(issues: dict, old: dict):
    """PDF 沒有金額與票面利率：以現有檔案為底，已知的值都保留，只補上缺的金額與 PDF 新出現的發行。"""
    for code, r in old.items():
        tr, new = _tranches(r), issues.get(code)
        if not tr and new:                         # 舊格式的檔案沒有各次發行額，沒有可以保留的
            continue
        e = {"period": r["period"], "tenor": int(r["tenor"]), "issue": r["issue"], "fix": "",
             "reopens": [x for x in (r.get("reopens") or "").split(";") if x],
             "amount": _num(r.get("amount")), "coupon": _num(r.get("coupon")), "tranches": tr}
        if new:
            e["coupon"] = new["coupon"] if e["coupon"] is None else e["coupon"]
            e["amount"] = new["amount"] if e["amount"] is None else e["amount"]
            for d, a in new["tranches"]:
                near = [k for k, t in enumerate(tr) if _days(d, t[0]) <= 15]
                if not near and d != new["issue"]:
                    tr.append((d, a))
                    e["reopens"].append(d)
                elif a is not None:
                    for k in near:
                        if tr[k][1] is None:
                            tr[k] = (tr[k][0], a)
                            break
        issues[code] = e


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    src = Path(args[0]).expanduser() if args and args[0].lower().endswith(".pdf") else None
    out = Path(args[1]).expanduser() if len(args) > 1 else OUT

    if src:
        text = pdf_text(src)
        # PDF 只讀日期與年期；發行額與票面利率由新聞稿和現有檔案補回，否則還本付息與指標券門檻會失效
        issues = collect(correct_with_press(rows_from_pdf(text), press_dates(quiet=False)))
        keep_verified(issues, old_rows(out))
        m = PDF_UPDATED.search(text)
        updated = iso_of(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else ""
        source = f"標售概況表 PDF（{src.name}）"
    else:
        issues = from_open_data(quiet=False)
        updated = date.today().isoformat()
        source = "中央銀行開放資料 Bond-Auction-Results.csv"
        for x in getattr(correct_with_press, "last", []):
            print(f"更正／補上：{x}")
        refresh_debt(quiet=False)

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
    refresh_debt(quiet)
    try:
        issues = from_open_data(quiet)
        if not quiet:
            for x in getattr(correct_with_press, "last", []):
                print(f"更正／補上：{x}")
        write(issues, OUT, "中央銀行開放資料 Bond-Auction-Results.csv", date.today().isoformat())
        if not quiet:
            print(f"官方發行資料已更新：{len(issues)} 期")
        return issues
    except Exception as e:                                   # noqa: BLE001 - 沒網路就沿用舊檔
        print(f"（官方發行資料更新失敗，沿用現有 {OUT.name}：{e}）")
        return None


if __name__ == "__main__":
    main(sys.argv[1:])
