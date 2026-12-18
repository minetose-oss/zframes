"""Fetch non-Yahoo daily OHLCV and compute technical status; fail closed on gaps.
Provider: Stooq daily CSV (availability is not guaranteed for every symbol).
"""
import csv, io, json, os, urllib.request
import pandas as pd
import exchange_calendars as xcals
from risk29_engine.market_calendar import completed_session
from datetime import datetime, timezone
from pathlib import Path
from decision_validation import technical, health

ROOT=Path(__file__).resolve().parent
OUTPUT=ROOT/"semiconductor-latest.json"

def fetch_stooq(symbol, expected):
    url="https://stooq.com/q/d/l/?s="+symbol.lower()+".us&i=d"
    request=urllib.request.Request(url,headers={"User-Agent":"Risk29-DataMonitor/1.0"})
    with urllib.request.urlopen(request,timeout=25) as response:
        body=response.read(3000000).decode("utf-8-sig")
    records=list(csv.DictReader(io.StringIO(body)))
    if not records or not {"Date","Close","Volume"}.issubset(records[0]): raise ValueError("provider unavailable or invalid CSV")
    # Require 220 consecutive completed trading sessions, not merely 220 rows.
    cal = xcals.get_calendar("XNYS")
    end = pd.Timestamp(expected)
    wanted = set(x.date().isoformat() for x in cal.sessions_in_range(cal.session_offset(end, -219), end))
    dates = [r["Date"] for r in records]
    if len(dates) != len(set(dates)) or not wanted.issubset(dates):
        raise ValueError("expected trading-session OHLCV coverage incomplete")
    records = [r for r in records if r["Date"] in wanted]
    path=ROOT/("_"+symbol.lower()+"_prices.csv")
    with path.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=["date","close","volume"])
        writer.writeheader()
        for row in records: writer.writerow({"date":row["Date"],"close":row["Close"],"volume":row["Volume"]})
    try: return technical(path,symbol)
    finally: path.unlink(missing_ok=True)

def run():
    now=datetime.now(timezone.utc)
    expected=completed_session(now).isoformat()
    result={"generatedAt":now.isoformat(),"expectedSession":expected,"provider":"Stooq","providerType":"daily historical OHLCV","symbols":{},"overall":"TECHNICAL DATA GAP"}
    for symbol in ("SMH","SOXX"):
        try:
            value=fetch_stooq(symbol, expected)
            if value.get("cutoff") != expected:
                value={"symbol":symbol,"status":"TECHNICAL DATA GAP","reason":"latest completed market session missing","cutoff":value.get("cutoff")}
            result["symbols"][symbol]=value
        except Exception as e:
            result["symbols"][symbol]={"status":"TECHNICAL DATA GAP","reason":str(e)[:180]}
    if all(v.get("sessions",0)>=220 for v in result["symbols"].values()):
        result["overall"]="CALCULATED — breadth and leaders not independently verified"
    OUTPUT.write_text(json.dumps(result,indent=2,ensure_ascii=False)+"\n")
    print(json.dumps(result,ensure_ascii=False))
    return result

if __name__=="__main__": run()
