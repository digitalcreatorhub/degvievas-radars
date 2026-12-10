#!/usr/bin/env python3
"""Degvielas Radars: collects fuel prices for Latvia and writes data/*.json.

Sources: the public price pages of the fuel chains themselves (Viada, Circle K,
Virši, Straujupīte). One request per chain per run. A chain page lists the chain's LOWEST
price for each fuel and the stations that have it, so those stations get an
exact price ("station") and the other stations of the chain an estimate ("min").
Chains without a readable price page (Neste, KOOL) are not shown:
an old price is worse than no price.

Station coordinates come from scripts/stations.json. Output files:

  data/prices.json   current stations + prices (what the app reads)
  data/history.json  one record per day per scope (min / avg per fuel)
  data/report.json   the morning report (cheapest today vs yesterday)
  data/oil.json      Brent / WTI / EURUSD from Yahoo Finance (best effort)

Only the standard library plus beautifulsoup4 is used.
"""
from __future__ import annotations

import http.client
import json
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

UA = (
    "DegvielasRadars/1.0 (personal price tracker; "
    "https://github.com/digitalcreatorhub/degvievas-radars)"
)
RIGA_TZ = ZoneInfo("Europe/Riga")
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATIONS = ROOT / "scripts" / "stations.json"

FUEL_ORDER = ["95", "98", "diesel", "dplus", "lpg", "cng"]
# Kinds that tell what is actually posted at the pump.
EXACT_KINDS = {"station", "network", "user"}
USER_MAX_AGE_H = 72  # driver-entered prices older than this are not "exact"
# LPG and CNG prices move slowly and drivers report them rarely.
USER_MAX_AGE_BY_FUEL = {"lpg": 21 * 24, "cng": 21 * 24}
HISTORY_DAYS = 180
KEEP_FAILED_H = 72  # a chain whose page fails keeps its last prices (marked stale) this long

# "labels": product name on the page (lower case) -> fuel. Other products are ignored.
# "exact_days": prices dated earlier than this are shown only as an estimate.
SOURCES = {
    "viada": {
        "url": "https://www.viada.lv/zemakas-degvielas-cenas/",
        "labels": {"95 multi fx": "95", "98 multi fx": "98", "d": "diesel",
                   "d multi fx": "diesel", "gāze": "lpg",
                   # the product can be only a picture: its file name is the label then
                   "dus-multi_fx_95": "95", "dus-petrol_98_multi_fx": "98", "dus-d": "diesel",
                   "dus-d_multi_fx": "diesel", "dus-gaze": "lpg"},
        "exact_days": None,
    },
    "circle-k": {
        "url": "https://www.circlek.lv/degviela-miles/degvielas-cenas",
        "labels": {"95miles": "95", "98miles+": "98", "dmiles": "diesel",
                   "dmiles+": "dplus", "autogāze": "lpg"},
        "exact_days": None,
    },
    "virsi": {
        "url": "https://www.virsi.lv/en/private/fuel/fuel-price",
        "labels": {"diesel fuel": "diesel", "95e gasoline": "95", "98e gasoline": "98", "lpg": "lpg"},
        "exact_days": 7,
    },
    "straujupite": {
        "url": "https://straujupite.lv/en/fuel-prices/",
        "labels": {"petrol 95": "95", "diesel": "diesel"},
        "exact_days": 7,
    },
}


# ---------------------------------------------------------------- fetching

def fetch(url: str, retries: int = 3, timeout: int = 30) -> str:
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "lv,en;q=0.8,ru;q=0.6",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            if "Just a moment" in body[:2000] or "cf-challenge" in body[:4000]:
                raise RuntimeError("Cloudflare challenge page returned")
            return body
        # OSError covers URLError, timeouts and dropped connections;
        # HTTPException covers IncompleteRead when the server cuts a response short.
        except (OSError, http.client.HTTPException, RuntimeError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(3 * attempt)
    raise RuntimeError(f"fetch failed for {url}: {last}")


# ----------------------------------------------------------------- parsing

PRICE_RE = re.compile(r"(\d+)[.,](\d{2,3})")
DATE_RE = re.compile(r"(?:spēkā no|renewed|updated|atjaunotas?)\D{0,30}(\d{1,2})\.(\d{1,2})\.(\d{4})", re.I)
# Virši has no table: "<product> <price> <address or 'All Virši stations'>", repeated.
VIRSI_PRODUCTS = r"(?:Diesel fuel|AD|95E Gasoline|98E Gasoline|CNG|CBG|LNG|LPG|AdBLUE|CCS|CHAdeMO|Electric)"
VIRSI_RE = re.compile(
    rf"(?<!\w)({VIRSI_PRODUCTS})\s+(\d\.\d{{3}})(?:\s*(?:EUR|€)(?:/\w+)?)?\s+(.{{0,200}}?)(?=(?<!\w){VIRSI_PRODUCTS}(?!\w)|$)"
)
# Straujupīte: "Petrol 95 95 ... Fuel price 1,704 € <address>", repeated.
STRAUJUPITE_RE = re.compile(
    r"\b(Petrol 95|Diesel)\b(?:(?!Petrol|Fuel price).){0,60}?Fuel price:?\s*(\d[.,]\d{3})\s*€?\s*"
    r"(.{0,200}?)(?=\bPetrol\b|\bDiesel\b|Prices may|Updated|$)"
)
STREET_TYPES = {
    "iela": "iela", "gatve": "gatve", "bulvaris": "bulvaris", "prospekts": "prospekts",
    "soseja": "soseja", "cels": "cels", "dambis": "dambis", "laukums": "laukums",
}


def parse_price(text: str) -> float | None:
    m = PRICE_RE.search(text.replace("\xa0", " "))
    if not m:
        return None
    value = float(f"{m.group(1)}.{m.group(2)}")
    return round(value, 3) if 0.3 <= value <= 4.5 else None


def squash(text: str) -> str:
    """One-line text; zero-width characters that CMS editors leave behind are removed."""
    text = re.sub("[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def fold(text: str) -> str:
    """Lower case without diacritics and punctuation: 'Kārļa Ulmaņa g. 67' -> 'karla ulmana g 67'."""
    plain = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def parse_date(text: str, today: date) -> str | None:
    m = DATE_RE.search(text)
    if not m:
        return None
    try:
        found = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None
    return found.isoformat() if found <= today + timedelta(days=1) else None


def cell_label(cell) -> str:
    """Text of a product cell; if there is none, the file name of its picture
    ('.../dus-d_multi_fx-300x80.png' -> 'dus-d_multi_fx')."""
    text = squash(cell.get_text(" "))
    if text:
        return text
    for img in cell.find_all("img"):
        for attr in ("data-src", "data-lazy-src", "src"):
            m = re.search(r"([^/]+?)(?:-\d+x\d+)?\.(?:png|jpe?g|webp|svg)(?:\?|$)", img.get(attr) or "", re.I)
            if m:
                return m.group(1)
    return ""


def parse_source(slug: str, html: str, today: date) -> dict:
    """-> {"date": "2026-12-10" | None, "offers": [{"fuel", "p", "where"}]}"""
    soup = BeautifulSoup(html, "html.parser")
    for el in soup(["script", "style", "noscript"]):
        el.decompose()
    labels = SOURCES[slug]["labels"]
    text = squash(soup.get_text(" "))
    rows: list[tuple[str, str, str]] = []
    if slug == "virsi":
        rows = [m.groups() for m in VIRSI_RE.finditer(text)]
    elif slug == "straujupite":
        rows = [m.groups() for m in STRAUJUPITE_RE.finditer(text)]
    else:
        for tr in soup.select("tr"):
            cells = tr.find_all(["td", "th"])
            if len(cells) >= 3:
                rows.append((cell_label(cells[0]), squash(cells[1].get_text(" ")),
                             " ".join(squash(c.get_text(" ")) for c in cells[2:])))
    offers = []
    for label, price_text, where in rows:
        fuel = labels.get(label.lower())
        price = parse_price(price_text)
        if fuel and price:
            offers.append({"fuel": fuel, "p": price, "where": where})
    missing = {"95", "diesel"} - {o["fuel"] for o in offers}
    if missing:
        raise RuntimeError(f"{slug}: page has no price for {sorted(missing)}; the layout may have changed. "
                           f"Title: {squash(soup.title.get_text()) if soup.title else None!r}, "
                           f"rows: {[(a[:40], b[:20]) for a, b, _ in rows[:8]]}")
    return {"date": parse_date(text, today), "offers": offers}


def address_pattern(address: str) -> re.Pattern | None:
    """Matches this station's street and house number inside a folded page text.

    Only the last word of the street name is used, because pages shorten the
    first one ('G.Astras iela 7' is 'Gunāra Astras iela 7')."""
    m = re.match(r"(.+?) (\d+ ?[a-z]?)(?: |$)", fold(address))
    if not m:
        return None
    words = m.group(1).split()
    kind = STREET_TYPES.get(words[-1])
    if kind:
        words = words[:-1]
    if not words:
        return None
    number = re.sub(r"(\d+) ?([a-z]?)", r"\1 ?\2", m.group(2))
    kinds = f"(?:{kind}|street)" if kind else "(?:street)?"
    return re.compile(rf"\b{re.escape(words[-1])} {kinds} ?{number}\b")


def listed_stations(where: str, stations: list[dict], city_names: dict[str, str]) -> set[str]:
    """Ids of the chain's stations named in the text. If one address fits stations in
    several towns, the town named in the text wins, then Rīga."""
    text = fold(where)
    hits: dict[str, list[dict]] = {}
    for st in stations:
        pattern = address_pattern(st["address"])
        m = pattern.search(text) if pattern else None
        if m:
            hits.setdefault(m.group(0), []).append(st)
    found = set()
    for address, group in hits.items():
        if len(group) > 1:
            after = text.split(address, 1)[1].strip()
            named = [s for s in group if after.startswith(fold(city_names.get(s["city"], s["city"])))]
            group = named or [s for s in group if s["city"] == "riga"]
        found.update(s["id"] for s in group)
    return found


def price_chain(slug: str, page: dict, stations: list[dict], city_names: dict[str, str], today: date) -> None:
    """Fill st["fuels"] for every station of one chain."""
    max_days = SOURCES[slug]["exact_days"]
    dated = date.fromisoformat(page["date"]) if page["date"] else None
    # A source with an age limit must prove its age; without a date it is an estimate.
    fresh = max_days is None or (dated is not None and (today - dated).days <= max_days)
    extra = {"ch": f"{page['date']}T00:00"} if page["date"] else {}
    lowest: dict[str, dict] = {}
    exact: dict[tuple[str, str], float] = {}
    for offer in page["offers"]:
        fuel, price = offer["fuel"], offer["p"]
        everywhere = fold(offer["where"]).startswith("all ")
        if fuel not in lowest or price < lowest[fuel]["p"]:
            lowest[fuel] = {"p": price, "k": "network" if everywhere and fresh else "min", **extra}
        if fresh and not everywhere:
            for sid in listed_stations(offer["where"], stations, city_names):
                exact[sid, fuel] = min(price, exact.get((sid, fuel), price))
    for st in stations:
        st["fuels"] = {}
        for fuel in FUEL_ORDER:
            if (st["id"], fuel) in exact:
                st["fuels"][fuel] = {"p": exact[st["id"], fuel], "k": "station", **extra}
            elif fuel in st["sells"] and fuel in lowest:
                st["fuels"][fuel] = dict(lowest[fuel])


# -------------------------------------------------------------- collecting

def collect(now: datetime, previous: dict | None, get=fetch) -> dict:
    base = json.loads(STATIONS.read_text(encoding="utf-8"))
    city_names = {c["slug"]: c["name"] for c in base["cities"]}
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = {s["id"]: s for s in (previous or {}).get("stations", [])}
    checked_before = (previous or {}).get("checked", {})
    checked: dict[str, str] = {}
    failed: list[str] = []
    stations: list[dict] = []
    for slug, source in SOURCES.items():
        mine = [dict(s) for s in base["stations"] if s["chain"] == slug]
        try:
            page = parse_source(slug, get(source["url"]), now.date())
            price_chain(slug, page, mine, city_names, now.date())
            checked[slug] = stamp
            print(f"{slug}: {len(page['offers'])} prices dated {page['date']}, "
                  f"{sum(any(c['k'] == 'station' for c in s['fuels'].values()) for s in mine)} stations named")
        except RuntimeError as exc:
            print(f"warn: {slug}: {exc}", file=sys.stderr)
            failed.append(slug)
            last = checked_before.get(slug)
            if not last or now - datetime.fromisoformat(last.replace("Z", "+00:00")) > timedelta(hours=KEEP_FAILED_H):
                continue
            checked[slug] = last
            for st in mine:
                st["fuels"] = old.get(st["id"], {}).get("fuels", {})
                st["stale"] = True
        stations.extend(s for s in mine if s["fuels"])
    if len(failed) == len(SOURCES):
        raise RuntimeError("no chain page could be read")

    counts: dict[str, int] = {}
    for st in stations:
        counts[st["city"]] = counts.get(st["city"], 0) + 1
    areas = [{**a, "count": sum(a["slug"] in s["areas"] for s in stations)} for a in base["areas"]]
    return {
        "schema": 1,
        "generated_at": stamp,
        "source": {"name": ", ".join(base["chains"][s]["name"] for s in SOURCES),
                   "urls": {slug: s["url"] for slug, s in SOURCES.items()}},
        "checked": checked,
        "cities": [
            {"slug": slug, "name": city_names.get(slug, slug.title()), "count": n}
            for slug, n in sorted(counts.items(), key=lambda kv: (kv[0] != "riga", -kv[1]))
        ],
        "areas": [a for a in areas if a["count"]],
        "chains": base["chains"],
        "stations": sorted(stations, key=lambda s: (s["city"], s["chain"], s["address"])),
        "failed_chains": failed,
    }


# ------------------------------------------------------------ statistics

def is_exact(cell: dict, now: datetime, fuel: str = "") -> bool:
    kind = cell.get("k")
    if kind not in EXACT_KINDS:
        return False
    if kind == "user":
        ch = cell.get("ch")
        if not ch:
            return False
        age = now - datetime.strptime(ch, "%Y-%m-%dT%H:%M").replace(tzinfo=RIGA_TZ)
        return age <= timedelta(hours=USER_MAX_AGE_BY_FUEL.get(fuel, USER_MAX_AGE_H))
    return True


def scope_stats(stations: list[dict], now: datetime) -> dict:
    out: dict[str, dict] = {}
    for fuel in FUEL_ORDER:
        exact = []
        for st in stations:
            if st.get("stale"):
                continue
            cell = st["fuels"].get(fuel)
            if cell and is_exact(cell, now, fuel):
                exact.append((cell["p"], st))
        if not exact:
            continue
        exact.sort(key=lambda t: t[0])
        prices = [p for p, _ in exact]
        best_price, best = exact[0]
        by_chain: dict[str, float] = {}
        for p, st in exact:
            by_chain[st["chain"]] = min(p, by_chain.get(st["chain"], p))
        out[fuel] = {
            "min": best_price,
            "avg": round(sum(prices) / len(prices), 3),
            "n": len(prices),
            "station": best["id"],
            "chain": best["chain"],
            "chains": dict(sorted(by_chain.items(), key=lambda kv: kv[1])),
        }
    return out


def update_history(path: Path, prices: dict, now: datetime) -> dict:
    history = {"schema": 1, "days": {}}
    if path.exists():
        try:
            history = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    today = now.strftime("%Y-%m-%d")
    scopes = {"all": scope_stats(prices["stations"], now)}
    for city in prices["cities"]:
        sub = [s for s in prices["stations"] if s["city"] == city["slug"]]
        scopes[city["slug"]] = scope_stats(sub, now)
    # Compact: drop the verbose per-chain map for non-Riga scopes.
    for slug, stats in scopes.items():
        if slug not in ("all", "riga"):
            for entry in stats.values():
                entry.pop("chains", None)
    history["days"][today] = scopes
    keep = sorted(history["days"])[-HISTORY_DAYS:]
    history["days"] = {d: history["days"][d] for d in keep}
    return history


# ---------------------------------------------------------------- report

FUEL_NAME_RU = {
    "95": "95", "98": "98", "diesel": "дизель",
    "dplus": "дизель+", "lpg": "газ (LPG)", "cng": "CNG",
}


def build_report(prices: dict, history: dict, now: datetime, scope: str = "riga") -> dict:
    today = now.strftime("%Y-%m-%d")
    days = sorted(d for d in history["days"] if d < today)
    # After a gap in the data "yesterday" does not exist, so there is nothing to compare with.
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    prev = history["days"].get(yesterday, {}).get(scope, {})
    cur = history["days"][today].get(scope, {})
    by_id = {s["id"]: s for s in prices["stations"]}
    fuels: dict[str, dict] = {}
    for fuel in ("95", "diesel", "98", "lpg"):
        entry = cur.get(fuel)
        if not entry:
            continue
        st = by_id[entry["station"]]
        prev_min = prev.get(fuel, {}).get("min")
        past = [
            history["days"][d].get(scope, {}).get(fuel, {}).get("min")
            for d in days[-30:]
        ]
        past = [p for p in past if p is not None]
        low30 = len(past) >= 3 and entry["min"] <= min(past) + 0.0004
        fuels[fuel] = {
            "low30": low30,
            "price": entry["min"],
            "avg": entry["avg"],
            "chain": prices["chains"][st["chain"]]["name"],
            "address": st["address"],
            "lat": st["lat"],
            "lng": st["lng"],
            "prev": prev_min,
            "delta": round(entry["min"] - prev_min, 3) if prev_min else None,
            "ranking": [
                {"chain": prices["chains"][c]["name"], "price": p}
                for c, p in list(entry.get("chains", {}).items())[:4]
            ],
        }
    alerts = [
        fuel for fuel, f in fuels.items()
        if f["low30"] or (f["delta"] is not None and f["delta"] <= -0.02)
    ]
    return {
        "schema": 2,
        "date": today,
        "scope": scope,
        "generated_at": prices["generated_at"],
        "fuels": fuels,
        "alerts": alerts,
        "text_ru": report_text(fuels),
    }


def report_text(fuels: dict) -> str:
    lines = []
    for fuel in ("95", "diesel"):
        f = fuels.get(fuel)
        if not f:
            continue
        delta = ""
        if f["delta"] is not None:
            if abs(f["delta"]) < 0.0005:
                delta = " (без изменений)"
            else:
                arrow = "↓" if f["delta"] < 0 else "↑"
                delta = f" ({arrow}{abs(f['delta']) * 100:.1f} цента)"
        lines.append(
            f"{FUEL_NAME_RU[fuel]}: {f['price']:.3f} € — {f['chain']}, {f['address']}{delta}"
        )
    flags = []
    for fuel in ("95", "diesel", "98", "lpg"):
        f = fuels.get(fuel)
        if not f:
            continue
        if f.get("low30"):
            flags.append(f"★ {FUEL_NAME_RU[fuel]}: минимум за 30 дней")
        elif f["delta"] is not None and f["delta"] <= -0.02:
            flags.append(f"↓ {FUEL_NAME_RU[fuel]}: подешевело на {abs(f['delta']) * 100:.1f} цента")
    if not lines:
        return ""
    return "Рига, самое дешёвое сегодня\n" + "\n".join(lines + flags)


# -------------------------------------------------------------------- oil

def yahoo_chart(symbol: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1h"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        result = data["chart"]["result"][0]
        meta = result["meta"]
        closes = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
        price = meta.get("regularMarketPrice") or closes[-1]
        prev = meta.get("chartPreviousClose") or meta.get("previousClose") or closes[0]
        return {
            "price": round(price, 4),
            "prev": round(prev, 4),
            "series": [round(c, 3) for c in closes[-48:]],
            "ts": datetime.fromtimestamp(
                meta.get("regularMarketTime", time.time()), RIGA_TZ
            ).strftime("%Y-%m-%dT%H:%M"),
        }
    except Exception as exc:  # noqa: BLE001 - best effort, never fail the run
        print(f"warn: yahoo {symbol}: {exc}", file=sys.stderr)
        return None


def fetch_oil() -> dict | None:
    brent, wti, fx = yahoo_chart("BZ=F"), yahoo_chart("CL=F"), yahoo_chart("EURUSD=X")
    if not (brent and wti):
        return None
    return {
        "schema": 1,
        "eurusd": fx["price"] if fx else None,
        "brent": brent,
        "wti": wti,
    }


# ------------------------------------------------------------------- main

def write_json(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    now = datetime.now(RIGA_TZ)
    prices_path = DATA / "prices.json"
    previous = None
    if prices_path.exists():
        try:
            previous = json.loads(prices_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = None

    prices = collect(now, previous)
    write_json(prices_path, prices)
    history = update_history(DATA / "history.json", prices, now)
    write_json(DATA / "history.json", history)
    write_json(DATA / "report.json", build_report(prices, history, now))

    oil = fetch_oil()
    if oil:
        write_json(DATA / "oil.json", oil)

    print(
        f"ok: {len(prices['stations'])} stations, {len(prices['cities'])} cities, "
        f"{len(prices['areas'])} areas, failed={prices['failed_chains']}, oil={'yes' if oil else 'no'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
