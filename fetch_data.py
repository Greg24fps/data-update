#!/usr/bin/env python3
"""
Fetch market closes, economic indicators and news headlines into plain CSV files.
Standard library only, so it needs no installs.

Writes (relative to DATA_DIR, default "data"):
  closes.csv      Date,Exchange,Region,Index,Close,Source      (matches the workbook's Data sheet)
  indicators.csv  Date,Series,Value,Source
  news.csv        Date,Source,Title,Link                        (headlines only, no article text)
  status.json     what worked and what failed on the last run

Environment variables (all optional):
  DATA_DIR  output folder (default "data")
  SINCE     earliest date to keep, YYYY-MM-DD (default 2025-12-31)

Also collects the 11 S&P sector funds (Select Sector SPDR ETFs) from Stooq, falling back to Yahoo
Finance if Stooq refuses. These sources are untested from GitHub's servers: status.json says which loaded.

Exit code is 1 only if every source failed, so the workflow shows a red mark.
"""
import csv, io, json, os, sys, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, date, timezone
from email.utils import parsedate_to_datetime

DATA_DIR = os.environ.get("DATA_DIR", "data")
SINCE = datetime.strptime(os.environ.get("SINCE", "2025-12-31"), "%Y-%m-%d").date()
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"
INDICES = {  # FRED id -> (index name, exchange tag, region)
    "SP500": ("S&P 500", "NYSE", "US"),
    "DJIA": ("Dow Jones Industrial Average", "NYSE", "US"),
    "NASDAQCOM": ("Nasdaq Composite", "Nasdaq", "US"),
}
SERIES = {"UNRATE": "Unemployment rate (%)",
          "T10Y2Y": "10-year minus 2-year Treasury spread (pp)",
          "DGS10": "10-year Treasury yield (%)"}
SECTORS = {"XLK": "Technology", "XLF": "Financials", "XLV": "Health Care",
           "XLY": "Consumer Discretionary", "XLP": "Consumer Staples", "XLE": "Energy",
           "XLI": "Industrials", "XLB": "Materials", "XLU": "Utilities",
           "XLRE": "Real Estate", "XLC": "Communication Services"}
STOOQ = "https://stooq.com/q/d/l/?s={}.us&i=d"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{}?range=2y&interval=1d"
FEEDS = {"NPR": "https://feeds.npr.org/1001/rss.xml",
         "Al Jazeera": "https://www.aljazeera.com/xml/rss/all.xml",
         "SCMP": "https://www.scmp.com/rss/91/feed"}

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (market-data-bot)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")

def parse_fred(text):
    if "<html" in text[:500].lower():
        raise ValueError("not a CSV (blocked or URL changed)")
    out = []
    rdr = csv.reader(io.StringIO(text))
    next(rdr)  # header
    for row in rdr:
        if len(row) < 2 or row[1].strip() in (".", ""):
            continue
        out.append((datetime.strptime(row[0], "%Y-%m-%d").date(), float(row[1])))
    if not out:
        raise ValueError("no data rows")
    return out

def parse_stooq(text):
    head = text[:300].lower()
    if "date" not in head or "close" not in head:
        raise ValueError("not a Stooq CSV (blocked, limit reached, or symbol unknown)")
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("Close") not in (None, ""):
            out.append((datetime.strptime(r["Date"], "%Y-%m-%d").date(), float(r["Close"])))
    if not out:
        raise ValueError("no data rows")
    return out

def parse_yahoo(text):
    res = json.loads(text)["chart"]["result"][0]
    closes = res["indicators"]["quote"][0]["close"]
    out = [(datetime.fromtimestamp(t, timezone.utc).date(), float(c))
           for t, c in zip(res["timestamp"], closes) if c is not None]
    if not out:
        raise ValueError("no data rows")
    return out

def sector_series(ticker):
    """Try Stooq, then Yahoo. Returns (source_label, [(date, close), ...])."""
    errors = []
    for label, url, parser in (("stooq", STOOQ.format(ticker.lower()), parse_stooq),
                               ("yahoo", YAHOO.format(ticker), parse_yahoo)):
        try:
            return f"{label}:{ticker}", parser(fetch(url))
        except Exception as e:
            errors.append(f"{label}: {e}")
        time.sleep(1)
    raise RuntimeError("; ".join(errors))

def parse_rss(text):
    root = ET.fromstring(text)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = it.findtext("pubDate")
        try:
            d = parsedate_to_datetime(pub).astimezone(timezone.utc).date() if pub else date.today()
        except Exception:
            d = date.today()
        if title and link:
            items.append((d, title, link))
    if not items:
        raise ValueError("no items")
    return items

def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

def check_closes(rows, warnings):
    by = {}
    for r in rows:
        by.setdefault(r["Index"], []).append((r["Date"], float(r["Close"])))
    for idx, lst in by.items():
        lst.sort()
        for (d0, c0), (d1, c1) in zip(lst, lst[1:]):
            gap = (datetime.strptime(d1, "%Y-%m-%d") - datetime.strptime(d0, "%Y-%m-%d")).days
            if gap > 5:
                warnings.append(f"{idx}: {gap}-day gap {d0} to {d1}")
            if c0 <= 0 or c1 <= 0:
                warnings.append(f"{idx}: non-positive close near {d1}")
            elif abs(c1 / c0 - 1) > 0.07:
                warnings.append(f"{idx}: move of {c1 / c0 - 1:+.1%} on {d1}")

def main():
    status, warnings = {"run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sources": {}}, []
    ok = 0
    # --- index closes
    path = os.path.join(DATA_DIR, "closes.csv")
    closes = {(r["Index"], r["Date"]): r for r in read_csv(path)}
    changed = 0
    for sid, (name, exch, reg) in INDICES.items():
        try:
            pts = [(d, v) for d, v in parse_fred(fetch(FRED.format(sid))) if d >= SINCE]
            for d, v in pts:
                key = (name, d.isoformat())
                new = {"Date": d.isoformat(), "Exchange": exch, "Region": reg, "Index": name,
                       "Close": f"{v:.2f}", "Source": f"FRED:{sid}"}
                if key in closes and float(closes[key]["Close"]) != v:
                    warnings.append(f"{name} {d}: revised {closes[key]['Close']} -> {v:.2f}")
                if key not in closes or float(closes[key]["Close"]) != v:
                    changed += 1
                closes[key] = new
            status["sources"][sid] = f"ok, {len(pts)} rows, newest {pts[-1][0]}"
            ok += 1
        except Exception as e:
            status["sources"][sid] = f"FAILED: {e}"
    for tick, label in SECTORS.items():
        name = f"{label} ({tick})"
        try:
            src, series = sector_series(tick)
            pts = [(d, v) for d, v in series if d >= SINCE]
            for d, v in pts:
                key = (name, d.isoformat())
                if key not in closes or float(closes[key]["Close"]) != v:
                    changed += 1
                closes[key] = {"Date": d.isoformat(), "Exchange": "NYSE Arca", "Region": "US", "Index": name,
                               "Close": f"{v:.2f}", "Source": src}
            status["sources"][tick] = f"ok via {src.split(':')[0]}, {len(pts)} rows, newest {pts[-1][0]}"
            ok += 1
        except Exception as e:
            status["sources"][tick] = f"FAILED: {e}"
    rows = sorted(closes.values(), key=lambda r: (r["Index"], r["Date"]))
    check_closes(rows, warnings)
    write_csv(path, ["Date", "Exchange", "Region", "Index", "Close", "Source"], rows)
    # --- indicators
    path = os.path.join(DATA_DIR, "indicators.csv")
    inds = {(r["Series"], r["Date"]): r for r in read_csv(path)}
    for sid, label in SERIES.items():
        try:
            pts = [(d, v) for d, v in parse_fred(fetch(FRED.format(sid))) if d >= SINCE]
            for d, v in pts:
                inds[(sid, d.isoformat())] = {"Date": d.isoformat(), "Series": sid, "Value": f"{v:g}", "Source": f"FRED:{sid}"}
            status["sources"][sid] = f"ok, {len(pts)} rows, newest {pts[-1][0]}"
            ok += 1
        except Exception as e:
            status["sources"][sid] = f"FAILED: {e}"
    write_csv(path, ["Date", "Series", "Value", "Source"], sorted(inds.values(), key=lambda r: (r["Series"], r["Date"])))
    # --- news headlines
    path = os.path.join(DATA_DIR, "news.csv")
    news = {r["Link"]: r for r in read_csv(path)}
    for name, url in FEEDS.items():
        try:
            items = parse_rss(fetch(url))
            for d, title, link in items:
                news.setdefault(link, {"Date": d.isoformat(), "Source": name, "Title": title, "Link": link})
            status["sources"][name] = f"ok, {len(items)} items"
            ok += 1
        except Exception as e:
            status["sources"][name] = f"FAILED: {e}"
    write_csv(path, ["Date", "Source", "Title", "Link"], sorted(news.values(), key=lambda r: (r["Date"], r["Source"], r["Title"])))
    status["warnings"] = warnings
    status["rows_changed_in_closes"] = changed
    with open(os.path.join(DATA_DIR, "status.json"), "w") as f:
        json.dump(status, f, indent=2)
    print(json.dumps(status, indent=2))
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
