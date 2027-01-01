#!/usr/bin/env python3
"""Rebuild the after-close report from TWSE / TPEx official files.

Writes data/close.json, data/etf.json and data/etf_div.json.
Market, sectors and ETFs are expected after ~14:30 Taipei.
機構買賣超 (T86 / BFI82U) often appears later; a run before that
still publishes the rest and leaves inst.ready false.

CLOSE_PUSH=1 commits those JSON files to main (used by the live loop).
The close workflow commits them itself.
"""
import datetime, hashlib, json, os, re, shutil, subprocess, sys, time, urllib.request

TZ = datetime.timezone(datetime.timedelta(hours=8))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = {"User-Agent": "Mozilla/5.0"}
ETFS = ["0050", "0056", "00878", "00919", "00981A"]
# TWSE 產業別代號 (t187ap03).
IND_NAME = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織", "05": "電機機械", "06": "電器電纜",
    "08": "玻璃陶瓷", "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造",
    "15": "航運", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨", "19": "綜合", "20": "其他",
    "21": "化學", "22": "生技醫療", "23": "油電燃氣", "24": "半導體", "25": "電腦及周邊", "26": "光電",
    "27": "通信網路", "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子",
    "32": "文化創意", "33": "農業科技", "34": "電子商務", "35": "綠能環保", "36": "數位雲端",
    "37": "運動休閒", "38": "居家生活", "91": "存託憑證",
}
# Combined indexes that double-count the narrower 類指數.
SKIP_SECTOR = {"化學生技醫療類指數", "電子工業類指數", "水泥窯製類指數", "塑膠化工類指數"}
MIN_TURNOVER = 3e8  # 3 億元


def fnum(x):
    if x in (None, "", "--", "---", "X", "null"):
        return None
    s = str(x).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def sign_of(cell):
    return -1 if "-" in str(cell) else 1


def signed_mag(sign_cell, num_cell):
    """漲跌點數 is often an unsigned magnitude plus an HTML sign cell.
    漲跌百分比 is already signed ('-1.81', '2.83'). Use the sign that is
    actually printed on the number, and the sign cell only when it is not.
    """
    n = fnum(num_cell)
    if n is None:
        return None
    raw = str(num_cell)
    if "-" in raw or "+" in raw:
        return n
    return sign_of(sign_cell) * abs(n)


def get(url):
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(2 + i * 2)
    raise last


def taipei_today():
    return datetime.datetime.now(TZ)


def ymd(d=None):
    d = d or taipei_today()
    return d.strftime("%Y%m%d")


def label(day):
    return "%s/%s" % (day[4:6].lstrip("0") or day[4:6], day[6:8].lstrip("0") or day[6:8])


def prev_weekday(day):
    d = datetime.datetime.strptime(day, "%Y%m%d")
    d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d.strftime("%Y%m%d")


def load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


def mi_index(day):
    url = ("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date=%s&type=ALLBUT0999" % day)
    d = get(url)
    if d.get("stat") != "OK" or str(d.get("date") or "") != day:
        raise RuntimeError("MI_INDEX %s %s" % (d.get("date"), d.get("stat")))
    return d


def table(d, pred):
    for t in d.get("tables") or []:
        if pred(t.get("title") or "", t.get("fields") or []):
            return t
    return None


def parse_sectors(d):
    t = table(d, lambda title, fields: fields[:1] == ["指數"] and "收盤指數" in fields)
    out = []
    if not t:
        return out
    for row in t["data"]:
        name = row[0]
        if not name.endswith("類指數") or name in SKIP_SECTOR:
            continue
        if name.startswith("未含") or "槓桿" in name or "反向" in name:
            continue
        last = fnum(row[1])
        chg = signed_mag(row[2], row[3])
        pct = signed_mag(row[2], row[4])
        if last is None or chg is None or pct is None:
            continue
        out.append({"name": name.replace("類指數", ""), "index": name, "last": last,
                    "chg": round(chg, 2), "pct": round(pct, 2)})
    return out


def parse_taiex(d):
    t = table(d, lambda title, fields: fields[:1] == ["指數"])
    for row in (t or {}).get("data") or []:
        if row[0] == "發行量加權股價指數":
            last = fnum(row[1])
            chg = signed_mag(row[2], row[3])
            pct = signed_mag(row[2], row[4])
            if last is None or chg is None or pct is None:
                break
            if (chg < 0 < pct) or (chg > 0 > pct):
                raise RuntimeError("TAIEX sign mismatch %s %s" % (chg, pct))
            return {"last": last, "chg": round(chg, 2), "pct": round(pct, 2)}
    raise RuntimeError("no TAIEX row")


def parse_value_yi(d):
    """成交金額 from 大盤統計資訊 總計(1~15), in 億元.

    FMTQIK's 成交金額 column can still be the earlier print when MI_INDEX
    already has the final 總計. The 總計 row is the figure the exchange posts
    next to that session's close.
    """
    t = table(d, lambda title, fields: "成交統計" in "".join(str(f) for f in fields) and "成交金額" in "".join(str(f) for f in fields))
    if not t:
        return None
    for row in t["data"]:
        label = str(row[0]).strip()
        if label.startswith("總計"):
            v = fnum(row[1])
            if v:
                return round(v / 1e8, 2)
    return None


def parse_fmtqik(payload):
    out = {}
    if not payload or payload.get("stat") != "OK":
        return out
    for row in payload.get("data") or []:
        parts = str(row[0]).split("/")
        if len(parts) != 3:
            continue
        try:
            key = "%04d%02d%02d" % (int(parts[0]) + 1911, int(parts[1]), int(parts[2]))
        except ValueError:
            continue
        out[key] = row
    return out


def load_sessions(day):
    """Trading dates from FMTQIK for this month and the month before.

    Weekday arithmetic counts 10/23 (typhoon) and 10/26 (make-up holiday) as
    sessions. The exchange list is what '近 5 個交易日' and a late cron need.
    """
    rows = {}
    anchor = datetime.datetime.strptime(day, "%Y%m%d")
    months = [anchor, anchor.replace(day=1) - datetime.timedelta(days=1)]
    for m in months:
        stamp = m.strftime("%Y%m%d")
        try:
            payload = get("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date=%s" % stamp)
        except Exception as e:
            print("FMTQIK", stamp, e, file=sys.stderr)
            continue
        rows.update(parse_fmtqik(payload))
    return {"days": sorted(rows), "rows": rows}


def fmtqik_turnover(day, sessions=None):
    row = ((sessions or {}).get("rows") or {}).get(day)
    if row is None:
        try:
            payload = get("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date=%s" % day)
        except Exception:
            payload = None
        row = parse_fmtqik(payload).get(day) if payload else None
    if not row:
        return None
    v = fnum(row[2])
    return round(v / 1e8, 2) if v else None


def industry_in(industry, sector):
    """TWSE writes 週 in some index names and 周 in the industry table."""
    return industry.replace("週", "周") in sector.replace("週", "周")


def parse_quotes(d):
    t = table(d, lambda title, fields: "證券代號" in fields and "收盤價" in fields)
    rows = []
    if not t:
        return rows
    fields = t.get("fields") or []
    if len(fields) < 11 or "收盤" not in str(fields[8]) or "漲跌價差" not in str(fields[10]):
        raise RuntimeError("quote fields %s" % fields)
    for row in t["data"]:
        code = str(row[0]).strip()
        if not (code.isdigit() and len(code) == 4) or code.startswith("00"):
            continue
        last = fnum(row[8])
        diff = fnum(row[10])
        val = fnum(row[4])
        pe = fnum(row[15]) if len(row) > 15 else None
        if last is None or diff is None or not val:
            continue
        sgn = sign_of(row[9])
        chg = round(sgn * diff, 2)
        prev = last - chg
        if prev <= 0:
            continue
        rows.append({
            "code": code, "name": str(row[1]).strip(), "mkt": "上市",
            "last": last, "chg": chg, "pct": round(chg / prev * 100, 2),
            "prev": round(prev, 2), "value": val, "pe": pe if pe and pe > 0 else None,
        })
    return rows


def roc_compact(day):
    """20261106 -> 1151106, the Date field on TPEx open data."""
    return "%d%02d%02d" % (int(day[:4]) - 1911, int(day[4:6]), int(day[6:8]))


def tpex_quotes(day):
    """Mainboard closes for one session.

    The open file is the whole board, sometimes still stamped with the
    previous session in the afternoon. Ranking without that date pulls
    yesterday's movers, or nothing, and a listed-only top five gets saved.
    """
    try:
        data = get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")
    except Exception as e:
        raise RuntimeError("TPEx quotes failed: %s" % e)
    if isinstance(data, dict):
        data = data.get("data") or data.get("aaData") or []
    if not isinstance(data, list):
        raise RuntimeError("TPEx quotes payload %s" % type(data).__name__)
    want = roc_compact(day)
    by = {}
    seen_dates = set()
    for row in data:
        if not isinstance(row, dict):
            continue
        stamp = "".join(ch for ch in str(row.get("Date") or "") if ch.isdigit())
        if stamp:
            seen_dates.add(stamp)
        if stamp != want:
            continue
        code = str(row.get("SecuritiesCompanyCode") or "").strip()
        if not (code.isdigit() and len(code) == 4) or code.startswith("00"):
            continue
        last = fnum(row.get("Close"))
        chg = fnum(row.get("Change"))
        val = fnum(row.get("TransactionAmount"))
        if last is None or chg is None or not val:
            continue
        prev = last - chg
        if prev <= 0:
            continue
        by[code] = {
            "code": code, "name": str(row.get("CompanyName") or code).strip(), "mkt": "上櫃",
            "last": last, "chg": round(chg, 2), "pct": round(chg / prev * 100, 2),
            "prev": round(prev, 2), "value": val, "pe": None,
        }
    if not by:
        raise RuntimeError("TPEx quotes not for %s (saw %s)" % (want, ",".join(sorted(seen_dates)[:4])))
    return list(by.values())


def tpex_index():
    data = get("https://www.tpex.org.tw/openapi/v1/tpex_index")
    last = data[-1]
    close, chg = fnum(last["Close"]), fnum(last["Change"])
    prev = close - chg
    return {"date": str(last["Date"]), "last": close, "chg": round(chg, 2),
            "pct": round(chg / prev * 100, 2) if prev else None}


def industries():
    m = {}
    try:
        for row in get("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            m[str(row.get("公司代號"))] = IND_NAME.get(str(row.get("產業別") or "").zfill(2), "")
    except Exception as e:
        print("industry failed", e, file=sys.stderr)
    return m


def hist_closes(code, mkt):
    if mkt == "上市":
        d = get("https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date=%s&stockNo=%s" % (ymd(), code))
        if d.get("stat") != "OK":
            return []
        return [fnum(r[6]) for r in d.get("data") or [] if fnum(r[6])]
    sym = "%s.TWO" % code
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s?range=1mo&interval=1d" % sym
    r = get(url)["chart"]["result"][0]
    return [float(c) for c in (r["indicators"]["quote"][0].get("close") or []) if c]


def five_day(code, mkt):
    try:
        closes = hist_closes(code, mkt)
    except Exception as e:
        print("5d", code, e, file=sys.stderr)
        return None
    if len(closes) < 6 or not closes[-6]:
        return None
    return round((closes[-1] / closes[-6] - 1) * 100, 2)


def sector_levels(day):
    d = get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date=%s&type=IND" % day)
    if d.get("stat") != "OK" or str(d.get("date") or "") != day:
        return {}
    return {s["index"]: s["last"] for s in parse_sectors(d)}


def bfi(day):
    d = get("https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json&dayDate=%s" % day)
    if d.get("stat") != "OK" or str(d.get("date") or "") != day:
        raise RuntimeError("BFI82U %s" % d.get("stat"))
    fields = d.get("fields") or []
    net_i = 3
    for i, name in enumerate(fields):
        if "差額" in str(name):
            net_i = i
            break
    out = {}
    for row in d["data"]:
        out[str(row[0]).strip()] = fnum(row[net_i])
    totals = {
        "foreign": out.get("外資及陸資(不含外資自營商)"),
        "trust": out.get("投信"),
        "dealer_own": out.get("自營商(自行買賣)"),
        "dealer_hedge": out.get("自營商(避險)"),
        "total": out.get("合計"),
    }
    parts = [totals[k] for k in ("foreign", "trust", "dealer_own", "dealer_hedge")]
    if totals["total"] is not None and all(v is not None for v in parts):
        # 外資自營商 is excluded from 合計. A first print that does not add up
        # is incomplete; a later BFI82U revision is what the close file must keep.
        if abs(sum(parts) - totals["total"]) > 1:
            raise RuntimeError("BFI82U rows do not add up to 合計")
    return totals


def t86_top(day, quotes):
    d = get("https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date=%s&selectType=ALL" % day)
    if d.get("stat") != "OK" or str(d.get("date") or "") != day or not d.get("data"):
        raise RuntimeError("T86 %s %s" % (d.get("date"), d.get("stat")))
    fields = [str(f) for f in (d.get("fields") or [])]

    def find_col(pred, default):
        for i, name in enumerate(fields):
            if pred(name):
                return i
        return default

    fi = find_col(lambda n: "外陸資買賣超" in n and "不含外資自營商" in n, 4)
    ti = find_col(lambda n: "投信買賣超" in n and "買進" not in n and "賣出" not in n, 10)
    by = {q["code"]: q for q in quotes if q["mkt"] == "上市"}
    foreign, trust = [], []
    for row in d["data"]:
        code = str(row[0]).strip()
        q = by.get(code)
        if not q:
            continue
        name = str(row[1]).strip() or q["name"]
        for bucket, idx in ((foreign, fi), (trust, ti)):
            shares = fnum(row[idx])
            if not shares:
                continue
            amt = shares * q["last"] / 1e8
            if amt <= 0:
                continue
            bucket.append({"code": code, "name": name, "amt_yi": round(amt, 2),
                           "close": q["last"], "pct": q["pct"]})
    foreign.sort(key=lambda r: -r["amt_yi"])
    trust.sort(key=lambda r: -r["amt_yi"])
    return foreign[:5], trust[:5]


def yi(v):
    return None if v is None else round(v / 1e8, 2)


def inst_block(day, quotes):
    totals = bfi(day)
    foreign, trust = t86_top(day, quotes)
    if totals.get("foreign") is None or totals.get("trust") is None or totals.get("total") is None:
        raise RuntimeError("BFI82U missing a total")
    if totals.get("dealer_own") is None or totals.get("dealer_hedge") is None:
        raise RuntimeError("BFI82U missing dealer rows")
    if not foreign or not trust:
        raise RuntimeError("T86 top lists empty")
    return {
        "ready": True, "date": day,
        "foreign_yi": yi(totals["foreign"]), "trust_yi": yi(totals["trust"]),
        "dealer_own_yi": yi(totals["dealer_own"]), "dealer_hedge_yi": yi(totals["dealer_hedge"]),
        "total_yi": yi(totals["total"]),
        "foreign": foreign, "trust": trust,
    }


def inst_complete(inst):
    if not inst or not inst.get("ready") or not inst.get("date"):
        return False
    for key in ("foreign_yi", "trust_yi", "dealer_own_yi", "dealer_hedge_yi", "total_yi"):
        if inst.get(key) is None:
            return False
    return bool(inst.get("foreign")) and bool(inst.get("trust"))


def announced_cash(cell):
    """TWT48U 現金股利. None while the cell still says the amount is unpublished."""
    text = re.sub(r"<[^>]+>", "", str(cell or ""))
    if "待公告" in text:
        return None
    n = fnum(text)
    if n is None or n <= 0:
        return None
    return float(format(n, "f").rstrip("0").rstrip("."))


def roc_text_to_iso(text):
    m = re.search(r"(\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日", str(text or ""))
    if not m:
        return None
    return "%04d-%02d-%02d" % (int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))


def md_short(iso):
    parts = str(iso or "").split("-")
    if len(parts) < 3:
        return ""
    return "%d/%d" % (int(parts[1]), int(parts[2]))


def apply_twt48(div, today):
    """Promote an ETF once TWT48U lists its ex-date.

    The preview table often prints the ex-date days before 現金股利. On
    2026-12-31 0056 was already on the table for 2027-01-22 with
    待公告實際收益分配金額, and waiting for the cash amount left next as
    未公告，預估 2027年1月. Write the announced ex-date immediately, keep
    the amount empty until TWT48U prints a number, and do not downgrade a
    confirmed amount if a later read is empty.
    """
    payload = get("https://www.twse.com.tw/rwd/zh/exRight/TWT48U?response=json")
    if payload.get("stat") != "OK":
        raise RuntimeError("TWT48U %s" % payload.get("stat"))
    fields = [str(f) for f in (payload.get("fields") or [])]

    def col(pred, default):
        for i, name in enumerate(fields):
            if pred(name):
                return i
        return default

    ex_i = col(lambda n: "除權除息日期" in n, 0)
    code_i = col(lambda n: n.strip() in ("股票代號", "證券代號"), 1)
    cash_i = col(lambda n: "現金股利" in n, 7)
    items = div.setdefault("items", {})
    found = {}
    for row in payload.get("data") or []:
        code = str(row[code_i]).strip()
        if code not in ETFS:
            continue
        found[code] = (announced_cash(row[cash_i]), roc_text_to_iso(row[ex_i]))
    changed = False
    notes = []
    for code in ETFS:
        item = items.get(code)
        if not item:
            continue
        nxt = item.setdefault("next", {})
        hit = found.get(code)
        if not hit:
            notes.append("%s 不在預告表" % code)
            continue
        amt, ex = hit
        last = item.get("last") or {}
        # This ex-date already moved to 上次. TWT48U has no pay column and can
        # still list the row on the ex-date, which would put it back on next
        # without the pay date the roll just stored.
        if (
            ex
            and last.get("ex") == ex
            and ex.replace("-", "") <= today
            and nxt.get("status") != "ann"
        ):
            notes.append("%s 已除息（除息 %s），發放日留在上次" % (code, md_short(ex)))
            continue
        if amt is None:
            if not ex:
                notes.append("%s 在預告表但沒有除息日" % code)
                continue
            # A later empty cash cell must not wipe an amount already stored
            # for this same ex-date.
            if nxt.get("status") == "ann" and nxt.get("amt") is not None and nxt.get("ex") == ex:
                notes.append("%s 現金股利 %s 元已公告（除息 %s）" % (code, nxt.get("amt"), md_short(ex)))
                continue
            label = str(nxt.get("label") or "")
            same = (
                nxt.get("status") == "ann"
                and nxt.get("ex") == ex
                and nxt.get("amt") is None
                and "待公告" in label
                and "預估" not in label
            )
            if not same:
                nxt["status"] = "ann"
                nxt["ex"] = ex
                nxt["month"] = ex[:7]
                nxt.pop("amt", None)
                nxt.pop("pay", None)
                nxt["label"] = "除息 %s　金額待公告" % md_short(ex)
                changed = True
                print("dividend ex-date announced", code, ex, "amount pending", flush=True)
            notes.append("%s 除息日 %s 已公告，現金股利仍待公告" % (code, md_short(ex)))
            continue
        label = str(nxt.get("label") or "")
        # status/amt can already match while an older label still says 預估.
        # nextNote() treats that word as an estimate and hides the 已公告 tag.
        stale_label = ("預估" in label) or ("待公告" in label)
        same = (
            nxt.get("status") == "ann"
            and nxt.get("amt") == amt
            and (not ex or nxt.get("ex") == ex)
            and not stale_label
        )
        if not same:
            nxt["status"] = "ann"
            nxt["amt"] = amt
            if ex:
                nxt["ex"] = ex
                nxt["month"] = ex[:7]
            if not nxt.get("pay") and last.get("ex") == ex and last.get("pay"):
                nxt["pay"] = last["pay"]
            bits = []
            if nxt.get("ex"):
                bits.append("除息 " + md_short(nxt["ex"]))
            if nxt.get("pay"):
                bits.append("發放 " + md_short(nxt["pay"]))
            bits.append("%s元" % amt)
            nxt["label"] = "　".join(bits)
            changed = True
            print("dividend announced", code, amt, nxt.get("ex"), flush=True)
        notes.append("%s 現金股利 %s 元已公告（除息 %s）" % (code, amt, md_short(nxt.get("ex") or ex)))
    if changed:
        div["updated"] = "%s-%s-%s" % (today[:4], today[4:6], today[6:8])
        div["src"] = "TWSE TWT48U（%s 核對）：%s。已公告除息日寫入 next；金額未出爐時標待公告，不填估計值。" % (
            "%s-%s-%s" % (today[:4], today[4:6], today[6:8]),
            "；".join(notes),
        )
    return div, changed


def refresh_inst_totals(report, day):
    """Replace BFI82U 合計 after the first print.

    On 2026-12-30 the 16:14 file stored 投信 +14.92 and 三大法人 -85.44.
    The later BFI82U revision was +19.60 and -80.76. already_done used to
    skip every later read, so the first print stayed on the page.
    """
    inst = report.get("inst") or {}
    if not inst_complete(inst) or str(inst.get("date") or "") != day:
        return False
    try:
        totals = bfi(day)
    except Exception as e:
        print("inst refresh failed:", e, file=sys.stderr)
        return False
    mapping = (
        ("foreign_yi", "foreign"),
        ("trust_yi", "trust"),
        ("dealer_own_yi", "dealer_own"),
        ("dealer_hedge_yi", "dealer_hedge"),
        ("total_yi", "total"),
    )
    changed = False
    for yi_key, src in mapping:
        nxt = yi(totals.get(src))
        if nxt is None:
            print("inst refresh missing", src, file=sys.stderr)
            return False
        if inst.get(yi_key) != nxt:
            print("inst", yi_key, inst.get(yi_key), "->", nxt, flush=True)
            inst[yi_key] = nxt
            changed = True
    if changed:
        report["inst"] = inst
    return changed


def refresh_inst_lists(report, day):
    """Recompute T86 top-five buy amounts after the first print.

    Buy amount is T86 買賣超股數 times the MI_INDEX close. On 2026-12-31 the
    first file stored 2881 富邦金 at 27.37 億. The later T86 print was
    21,414,107 shares, which is 27.20 億 at the 127.00 close. Refreshing
    only BFI82U totals left that stock amount on the old share count.
    """
    inst = report.get("inst") or {}
    if not inst_complete(inst) or str(inst.get("date") or "") != day:
        return False
    try:
        quotes = parse_quotes(mi_index(day))
        foreign, trust = t86_top(day, quotes)
    except Exception as e:
        print("inst list refresh failed:", e, file=sys.stderr)
        return False
    if not foreign or not trust:
        print("inst list refresh empty", file=sys.stderr)
        return False
    changed = False
    if inst.get("foreign") != foreign:
        print("inst foreign top", [r.get("code") for r in inst.get("foreign") or []],
              "->", [r.get("code") for r in foreign], flush=True)
        inst["foreign"] = foreign
        changed = True
    if inst.get("trust") != trust:
        old = {r.get("code"): r.get("amt_yi") for r in inst.get("trust") or []}
        new = {r.get("code"): r.get("amt_yi") for r in trust}
        print("inst trust top", old, "->", new, flush=True)
        inst["trust"] = trust
        changed = True
    if changed:
        report["inst"] = inst
    return changed


def refresh_confirmed(report, day):
    """Update fields that the exchange revises after the first close file.

    Turnover is the MI_INDEX 總計(1~15). Dividends come from TWT48U.
    法人合計 comes from BFI82U, which is often revised after the first print.
    T86 top-five buy amounts are recomputed from the latest share counts.
    盤勢指數, 強勢, and 族群 stay unchanged.
    """
    changed = False
    div_path = os.path.join(ROOT, "data", "etf_div.json")
    div = load_json(div_path) or {"items": {}}
    try:
        div, div_changed = apply_twt48(div, day)
    except Exception as e:
        print("dividend refresh failed:", e, file=sys.stderr)
        div_changed = False
    if div_changed:
        save_json(div_path, div)
        report["div"] = div.get("items") or {}
        changed = True
    try:
        value = parse_value_yi(mi_index(day))
    except Exception as e:
        print("turnover refresh failed:", e, file=sys.stderr)
        value = None
    taiex = (report.get("market") or {}).get("taiex") or {}
    if value is not None and taiex.get("value_yi") != value:
        print("turnover", taiex.get("value_yi"), "->", value, flush=True)
        taiex["value_yi"] = value
        summary = report.get("summary") or ""
        report["summary"] = re.sub(
            r"成交值 [0-9,]+(?:\.[0-9]+)? 億元",
            "成交值 %s 億元" % fmt_num(value, 2),
            summary,
            count=1,
        )
        changed = True
    if refresh_inst_totals(report, day):
        changed = True
    if refresh_inst_lists(report, day):
        changed = True
    if changed:
        report["updated"] = taipei_today().isoformat(timespec="seconds")
    return changed


def roll_div(div, today):
    """After an announced ex-date, that dividend becomes 上次 and the next slot is an estimate.

    A later TWT48U read has the amount and ex-date but no pay date. If that row
    is rolled again, keep the pay date already known for the same ex-date.
    """
    items = div.get("items") or {}
    changed = False
    for code, item in items.items():
        nxt = item.get("next") or {}
        ex = nxt.get("ex") or ""
        if nxt.get("status") == "ann" and ex and ex.replace("-", "") <= today:
            prev = item.get("last") or {}
            pay = nxt.get("pay")
            if not pay and prev.get("ex") == ex:
                pay = prev.get("pay")
            item["last"] = {"ex": ex, "pay": pay, "amt": nxt.get("amt")}
            item["next"] = estimate_next(item.get("freq") or "", ex)
            changed = True
            print("rolled dividend", code, "last", item["last"]["ex"], "pay", pay, "next", item["next"].get("label"))
    div["updated"] = "%s-%s-%s" % (today[:4], today[4:6], today[6:8])
    return div, changed


def estimate_next(freq, ex):
    """Next typical month after an ex-date, from the cadence written in freq. No new announcement."""
    year, month, _day = (int(x) for x in ex.split("-"))
    months = []
    if "1/4/7/10" in freq:
        months = [1, 4, 7, 10]
    elif "2/5/8/11" in freq:
        months = [2, 5, 8, 11]
    elif "3/6/9/12" in freq:
        months = [3, 6, 9, 12]
    elif "1月、7月" in freq or "1月,7月" in freq:
        months = [1, 7]
    if not months:
        month += 3
        if month > 12:
            year, month = year + 1, month - 12
    else:
        later = [m for m in months if m > month]
        if later:
            month = later[0]
        else:
            year, month = year + 1, months[0]
    label_s = "未公告，預估 %d年%d月" % (year, month)
    return {"status": "est", "month": "%04d-%02d" % (year, month), "label": label_s}


def build(day, sessions=None):
    sessions = sessions or {"days": [], "rows": {}}
    d = mi_index(day)
    taiex = parse_taiex(d)
    value = parse_value_yi(d)
    if value is None:
        value = fmtqik_turnover(day, sessions)
    sectors = parse_sectors(d)
    quotes = parse_quotes(d)
    quotes.extend(tpex_quotes(day))
    otc = tpex_index()
    if otc["date"] != day:
        raise RuntimeError("TPEx index date %s" % otc["date"])
    ind = industries()
    ranked = [q for q in quotes if q["value"] >= MIN_TURNOVER]
    ranked.sort(key=lambda q: (-q["pct"], -q["value"]))
    strong = []
    for q in ranked[:5]:
        time.sleep(0.3)
        d5 = five_day(q["code"], q["mkt"])
        strong.append({
            "code": q["code"], "name": q["name"], "mkt": q["mkt"],
            "last": q["last"], "chg": q["chg"], "pct": q["pct"],
            "limit_up": q["pct"] >= 9.5,
            "d5": d5, "industry": ind.get(q["code"]) or q["mkt"],
            "pe": q["pe"], "value_yi": round(q["value"] / 1e8, 2),
        })
    # Month-to-date and five-session sector moves from index levels, not from a story.
    base_day = prev_month_end(day, sessions)
    week_day = sessions_ago(day, 5, sessions)
    base_lv, week_lv = {}, {}
    try:
        time.sleep(0.4)
        base_lv = sector_levels(base_day)
    except Exception as e:
        print("sector base failed", e, file=sys.stderr)
    try:
        time.sleep(0.4)
        if week_day:
            week_lv = sector_levels(week_day)
    except Exception as e:
        print("sector week failed", e, file=sys.stderr)
    sector_rows = []
    for s in sectors:
        row = dict(s)
        old = base_lv.get(s["index"])
        wk = week_lv.get(s["index"])
        row["mtd"] = round((s["last"] / old - 1) * 100, 2) if old else None
        row["week"] = round((s["last"] / wk - 1) * 100, 2) if wk else None
        leaders = [q for q in quotes if ind.get(q["code"]) and industry_in(ind[q["code"]], s["name"]) and q["value"] >= 1e8]
        leaders.sort(key=lambda q: -q["pct"])
        row["leaders"] = [{"name": q["name"], "code": q["code"], "pct": q["pct"]} for q in leaders[:3]]
        sector_rows.append(row)
    today_up = sorted(sector_rows, key=lambda r: -r["pct"])[:5]
    mtd_rows = [r for r in sector_rows if r["mtd"] is not None]
    mtd_up = sorted(mtd_rows, key=lambda r: -r["mtd"])[:3]
    mtd_dn = sorted(mtd_rows, key=lambda r: r["mtd"])[:4]
    inst = {"ready": False, "date": None}
    try:
        time.sleep(0.4)
        inst = inst_block(day, quotes)
    except Exception as e:
        print("inst not ready:", e, file=sys.stderr)
    prev = load_json(os.path.join(ROOT, "data", "close.json")) or {}
    if not inst.get("ready") and prev.get("date") == day and (prev.get("inst") or {}).get("ready"):
        inst = prev["inst"]
    etf = {}
    by = {q["code"]: q for q in quotes}
    for code in ETFS:
        q = by.get(code)
        if not q:
            # ETFs were excluded from the gainer universe (00*). Read them from the raw table via a second pass.
            continue
        etf[code] = q
    etf = etf_from_table(d, etf)
    worst = sorted(sector_rows, key=lambda r: r["pct"])[0]
    best = today_up[0]
    best_word = "漲幅最大" if best["pct"] > 0 else "跌幅最小"
    worst_word = "跌幅最大" if worst["pct"] < 0 else "漲幅最小"
    summary = "加權收 %s，%s %s 點（%s%%），成交值 %s 億元。櫃買收 %s，%s %s 點（%s%%）。%s類股為%s %s%%，%s為%s %s%%。" % (
        fmt_num(taiex["last"], 2), "漲" if taiex["chg"] >= 0 else "跌", fmt_num(abs(taiex["chg"]), 2), usigned(taiex["pct"]),
        fmt_num(value or 0, 2),
        fmt_num(otc["last"], 2), "漲" if otc["chg"] >= 0 else "跌", fmt_num(abs(otc["chg"]), 2), usigned(otc["pct"]),
        best_word, best["name"], usigned(best["pct"]), worst_word, worst["name"], usigned(worst["pct"]),
    )
    report = {
        "updated": taipei_today().isoformat(timespec="seconds"),
        "date": day,
        "label": label(day),
        "us_label": label(prev_weekday(day)),
        "us_date": prev_weekday(day),
        "summary": summary,
        "market": {
            "taiex": {"name": "加權指數", "date": day, "last": taiex["last"], "chg": taiex["chg"], "pct": taiex["pct"], "value_yi": value},
            "otc": {"name": "櫃買指數", "date": otc["date"], "last": otc["last"], "chg": otc["chg"], "pct": otc["pct"]},
        },
        "strong": {
            "date": day,
            "method": "上市與上櫃普通股（4 碼，不含 ETF），成交金額 3 億元以上，依漲跌幅由高到低取前五。漲幅 9.5% 以上標示漲停。",
            "items": strong,
        },
        "sectors": {
            "date": day,
            "base": base_day,
            "week": week_day,
            "today": [{"name": r["name"], "pct": r["pct"], "last": r["last"], "leaders": r["leaders"]} for r in today_up],
            "mtd": [{"name": r["name"], "pct": r["mtd"], "week": r["week"], "last": r["last"]} for r in mtd_up],
            "weak": [{"name": r["name"], "pct": r["mtd"], "week": r["week"], "last": r["last"]} for r in mtd_dn],
        },
        "inst": inst,
        "etf": {c: {"name": etf[c]["name"], "last": etf[c]["last"], "prev": etf[c]["prev"],
                    "chg": etf[c]["chg"], "pct": etf[c]["pct"]} for c in ETFS if c in etf},
    }
    return report


def prev_month_end(day, sessions=None):
    days = (sessions or {}).get("days") or []
    month = day[:6]
    prior = [d for d in days if d[:6] < month]
    if prior:
        return prior[-1]
    d = datetime.datetime.strptime(day, "%Y%m%d").replace(day=1) - datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d.strftime("%Y%m%d")


def sessions_ago(day, n, sessions=None):
    """Close of the session n trading days before `day`.

    FMTQIK dates skip closures. Weekdays are only a fallback when that
    calendar did not load, and can count a holiday as a session.
    """
    days = (sessions or {}).get("days") or []
    prior = [d for d in days if d < day]
    if len(prior) >= n:
        return prior[-n]
    d = datetime.datetime.strptime(day, "%Y%m%d")
    left = n
    while left:
        d -= datetime.timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d.strftime("%Y%m%d")


def candidate_days(day, sessions):
    """Newest first: the calendar day, the last real session, then weekdays.

    GitHub has been delivering the close cron 5–7 hours late. A slot scheduled
    for the afternoon can start after midnight, when `ymd()` is already the
    next date and MI_INDEX has nothing for it.
    """
    out = []

    def add(s):
        if s and s not in out:
            out.append(s)

    add(day)
    days = (sessions or {}).get("days") or []
    prior = [d for d in days if d < day]
    if prior:
        add(prior[-1])
    d = datetime.datetime.strptime(day, "%Y%m%d")
    for _ in range(6):
        d -= datetime.timedelta(days=1)
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
        add(d.strftime("%Y%m%d"))
    return out


def etf_from_table(d, found):
    t = table(d, lambda title, fields: "證券代號" in fields and "收盤價" in fields)
    if not t:
        return found
    want = set(ETFS) - set(found)
    for row in t["data"]:
        code = str(row[0]).strip()
        if code not in want:
            continue
        last, diff = fnum(row[8]), fnum(row[10])
        if last is None or diff is None:
            continue
        chg = round(sign_of(row[9]) * diff, 2)
        found[code] = {"code": code, "name": str(row[1]).strip(), "last": last, "chg": chg,
                       "prev": round(last - chg, 4), "pct": round(chg / (last - chg) * 100, 2) if last != chg else None}
    return found


def fmt_num(n, d):
    return format(abs(float(n)), ",.%df" % d)


def usigned(n, d=2):
    n = float(n)
    sign = "+" if n > 0 else ("−" if n < 0 else "")
    return sign + format(abs(n), ".%df" % d)


def write_outputs(report, day):
    data = os.path.join(ROOT, "data")
    save_json(os.path.join(data, "close.json"), report)
    out = os.environ.get("OUT_DIR")
    if out:
        save_json(os.path.join(out, "close.json"), report)
    quotes = {}
    for code, q in report["etf"].items():
        quotes[code] = {"name": q["name"], "last": q["last"], "prev": q["prev"], "chg": q["chg"], "pct": q["pct"],
                        "date": day, "time": "13:30:00", "src": "twse-close"}
    etf_doc = {"updated": report["updated"], "codes": ETFS, "quotes": quotes}
    save_json(os.path.join(data, "etf.json"), etf_doc)
    div_path = os.path.join(data, "etf_div.json")
    div = load_json(div_path) or {"items": {}}
    div, div_changed = roll_div(div, day)
    if div_changed:
        save_json(div_path, div)
    report["div"] = div.get("items") or {}
    save_json(os.path.join(data, "close.json"), report)
    if out:
        save_json(os.path.join(out, "close.json"), report)
    print("close", day, "taiex", report["market"]["taiex"]["last"], "inst", report["inst"].get("ready"),
          "strong", [s["code"] for s in report["strong"]["items"]])


CLOSE_FILES = ["data/close.json", "data/etf.json", "data/etf_div.json"]
PUSH_MARKER = "/tmp/mkt-close-pushed"


def close_digest():
    h = hashlib.sha256()
    for rel in CLOSE_FILES:
        path = os.path.join(ROOT, rel)
        if os.path.exists(path):
            with open(path, "rb") as f:
                h.update(f.read())
    return h.hexdigest()


def push_marked():
    try:
        with open(PUSH_MARKER) as f:
            return f.read().strip() == close_digest()
    except Exception:
        return False


def mark_pushed():
    try:
        with open(PUSH_MARKER, "w") as f:
            f.write(close_digest())
    except Exception:
        pass


def push_main(day):
    """Commit the close files from a fresh clone.

    The live checkout is shallow and stays out for hours, so rebasing inside
    it is not a reliable way onto main. Returns False when the push did not
    land, so the next pass retries instead of treating the local file as done.
    """
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "laskin77/market-dashboard")
    if not token:
        print("no token, skip close push", file=sys.stderr)
        return False
    url = "https://x-access-token:%s@github.com/%s.git" % (token, repo)
    work = "/tmp/mkt-close-push"
    shutil.rmtree(work, ignore_errors=True)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        subprocess.check_call(["git", "clone", "--depth", "20", "--branch", "main", url, work], env=env)
        for rel in CLOSE_FILES:
            shutil.copy(os.path.join(ROOT, rel), os.path.join(work, rel))
        subprocess.check_call(["git", "config", "user.email", "41898208+github-actions[bot]@users.noreply.github.com"], cwd=work)
        subprocess.check_call(["git", "config", "user.name", "github-actions[bot]"], cwd=work)
        subprocess.check_call(["git", "add", *CLOSE_FILES], cwd=work)
        if subprocess.call(["git", "diff", "--cached", "--quiet"], cwd=work) == 0:
            print("close unchanged")
            mark_pushed()
            return True
        stamp = "%s-%s-%s" % (day[:4], day[4:6], day[6:8])
        subprocess.check_call(["git", "commit", "-q", "-m", "data: close %s" % stamp], cwd=work)
        try:
            subprocess.check_call(["git", "push", url, "HEAD:main"], cwd=work, env=env)
        except subprocess.CalledProcessError:
            subprocess.check_call(["git", "fetch", "--depth", "20", url, "main"], cwd=work, env=env)
            subprocess.check_call(["git", "rebase", "FETCH_HEAD"], cwd=work, env=env)
            subprocess.check_call(["git", "push", url, "HEAD:main"], cwd=work, env=env)
    except Exception as e:
        print("close push failed:", e, file=sys.stderr)
        return False
    mark_pushed()
    print("close pushed", day)
    return True


def already_done(day):
    cur = load_json(os.path.join(ROOT, "data", "close.json"))
    if not cur or cur.get("date") != day or not cur.get("market"):
        return False
    # A file with 盤勢 but no 法人 is not done. T86/BFI82U often appear after
    # the 14:40 pass; the loop and the later crons must keep trying the same day.
    return inst_complete(cur.get("inst"))


def fill_inst(report, day):
    """Add T86/BFI82U onto today's close without rebuilding the other sections."""
    d = mi_index(day)
    quotes = parse_quotes(d)
    quotes.extend(tpex_quotes(day))
    report = json.loads(json.dumps(report))
    report["inst"] = inst_block(day, quotes)
    report["updated"] = taipei_today().isoformat(timespec="seconds")
    return report


def copy_out(cur):
    out = os.environ.get("OUT_DIR")
    if out and cur:
        save_json(os.path.join(out, "close.json"), cur)


def run_once():
    day = os.environ.get("CLOSE_DATE") or ymd()
    pinned = bool(os.environ.get("CLOSE_DATE"))
    sessions = {"days": [], "rows": {}}
    try:
        sessions = load_sessions(day)
    except Exception as e:
        print("session calendar failed", e, file=sys.stderr)
    days = [day] if pinned else candidate_days(day, sessions)
    for c in days:
        if already_done(c) and os.environ.get("CLOSE_FORCE") != "1":
            if c == day:
                cur = load_json(os.path.join(ROOT, "data", "close.json"))
                if cur and refresh_confirmed(cur, c):
                    write_outputs(cur, c)
                    print("close refreshed", c)
                    if os.environ.get("CLOSE_PUSH") == "1" and not push_main(c):
                        return 3
                    return 0
                print("close already complete", day)
                copy_out(cur)
                if os.environ.get("CLOSE_PUSH") == "1" and not push_marked():
                    if not push_main(c):
                        return 3
                return 0
            # Today never landed. The previous session's BFI82U is often revised
            # overnight, so refresh that file before reporting today as missing.
            cur = load_json(os.path.join(ROOT, "data", "close.json"))
            if cur and cur.get("date") == c and refresh_confirmed(cur, c):
                write_outputs(cur, c)
                print("close refreshed", c)
                if os.environ.get("CLOSE_PUSH") == "1" and not push_main(c):
                    return 3
            # Non-zero tells the night loop to start the standalone close workflow.
            print("close not ready:", day, file=sys.stderr)
            return 2
        cur = load_json(os.path.join(ROOT, "data", "close.json"))
        if cur and cur.get("date") == c and cur.get("market") and os.environ.get("CLOSE_FORCE") != "1":
            try:
                report = fill_inst(cur, c)
            except RuntimeError as e:
                print("inst not ready:", c, e, file=sys.stderr)
                if c == day:
                    return 2
                continue
            except Exception as e:
                print("inst fill failed:", e, file=sys.stderr)
                return 2
            write_outputs(report, c)
            if os.environ.get("CLOSE_PUSH") == "1" and not push_main(c):
                return 3
            return 0
        try:
            report = build(c, sessions)
        except RuntimeError as e:
            print("close not ready:", c, e, file=sys.stderr)
            continue
        except Exception as e:
            print("close build failed:", e, file=sys.stderr)
            return 2
        write_outputs(report, c)
        if os.environ.get("CLOSE_PUSH") == "1" and not push_main(c):
            return 3
        return 0
    return 2


def main():
    """One pass, or poll through the evening when CLOSE_WATCH=1.

    The day loop ends at 13:50, before T86 is published, and GitHub often
    never creates the 14:00–19:45 cron. A single dispatched run therefore
    keeps retrying until 21:05 Taipei. The first complete BFI82U print is
    not the end of the watch: later passes re-read 法人合計 in case the
    exchange revises 投信 or 三大法人.
    """
    if os.environ.get("CLOSE_WATCH") != "1":
        return run_once()
    while True:
        t = taipei_today()
        hm = t.hour * 60 + t.minute
        rc = run_once()
        cur = load_json(os.path.join(ROOT, "data", "close.json")) or {}
        if hm >= 21 * 60 + 5:
            print("close watch ended", rc, cur.get("date"), flush=True)
            if rc == 0 and cur.get("date") == ymd() and inst_complete(cur.get("inst")):
                return 0
            return rc
        print("close watch retry", rc, t.isoformat(timespec="seconds"), flush=True)
        time.sleep(600)


if __name__ == "__main__":
    sys.exit(main())
