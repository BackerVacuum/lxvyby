"""Bangladesh Finance MCP — both stock exchanges and the taka's exchange rate.

Sources: dsebd.org (Dhaka Stock Exchange), cse.com.bd (Chittagong Stock
Exchange), open.er-api.com (currency rates). All public, none require a key.

Not investment advice. Prices are last-traded values and may lag the market.
"""

import asyncio
import re
import ssl
import xml.etree.ElementTree as ET
from datetime import datetime, time as dtime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx
import truststore
from fastmcp import FastMCP

mcp = FastMCP("Bangladesh Finance")

DSE_URL = "https://www.dsebd.org/latest_share_price_scroll_l.php"
CSE_URL = "https://www.cse.com.bd/market/current_price"
DSE_COMPANY_URL = "https://www.dsebd.org/displayCompany.php"
DSE_INDUSTRY_URL = "https://www.dsebd.org/by_industrylisting.php"
DSE_SECTOR_PRICE_URL = "https://www.dsebd.org/ltp_industry.php"

# DSE trades Sunday to Thursday, 10:00-14:30 Bangladesh time (UTC+6).
DHAKA_TZ = timezone(timedelta(hours=6))
TRADING_DAYS = {6, 0, 1, 2, 3}  # Python weekday(): Sunday is 6
FX_URL = "https://open.er-api.com/v6/latest/BDT"

HEADERS = {"User-Agent": "bd-finance-mcp/0.1 (personal research tool)"}
TIMEOUT = 30.0
DISCLAIMER = "Public exchange data, last-traded values. Not investment advice."

# dsebd.org omits the Sectigo intermediate that signs its leaf certificate.
# Browsers recover via AIA fetching; certifi cannot. Verifying against the OS
# trust store fixes it without weakening verification — never use verify=False.
SSL_CONTEXT = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

EXCHANGES = {"dse": "Dhaka Stock Exchange", "cse": "Chittagong Stock Exchange"}

# Financial news feeds verified to carry current articles. "scope" says whether
# a feed is business-only or a general newsroom feed, so a general one is never
# passed off as financial coverage.
NEWS_SOURCES: dict[str, dict] = {
    "dailystar": {
        "name": "The Daily Star — Business",
        "region": "bd",
        "scope": "business",
        "url": "https://www.thedailystar.net/business/rss.xml",
    },
    "tbsnews": {
        "name": "The Business Standard — Economy",
        "region": "bd",
        "scope": "business",
        "url": "https://tbsnews.net/economy/rss.xml",
    },
    "dhakatribune": {
        "name": "Dhaka Tribune",
        "region": "bd",
        "scope": "general",
        "url": "https://www.dhakatribune.com/feed/",
    },
    "ft": {
        "name": "Financial Times — Companies",
        "region": "world",
        "scope": "business",
        "url": "https://www.ft.com/companies?format=rss",
    },
}


def _num(raw: str) -> float | None:
    cleaned = (raw or "").replace(",", "").strip()
    if not cleaned or cleaned in {"-", "--"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _table_rows(html: str) -> list[list[str]]:
    rows = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        ]
        cells = [c for c in cells if c != ""]
        if cells:
            rows.append(cells)
    return rows


def _build(code: str, ltp, ycp, high, low, trades, value, volume, exchange: str) -> dict:
    """Normalise one row from either exchange into a common shape.

    The exchanges disagree about untraded shares: DSE reports price 0, CSE
    carries yesterday's price forward. Trade count is the reliable signal on
    both, so it decides whether a percentage change is meaningful.
    """
    traded = bool(trades)
    pct = round((ltp - ycp) / ycp * 100, 2) if traded and ltp and ycp else None
    return {
        "code": code,
        "exchange": exchange,
        "traded": traded,
        "price": ltp if traded else None,
        "prev_close": ycp,
        "high": high,
        "low": low,
        "change_pct": pct,
        "trades": trades,
        "value_mn_bdt": value,
        "volume": volume,
    }


def _label_values(rows: list[list[str]]) -> dict[str, str]:
    """DSE lays profile data out as label/value pairs, two pairs to a row."""
    out: dict[str, str] = {}
    for cells in rows:
        for i in range(0, len(cells) - 1, 2):
            out.setdefault(cells[i], cells[i + 1])
    return out


def _latest_pe(rows: list[list[str]]) -> tuple[float | None, str | None]:
    """Pull the most recent P/E from DSE's dated ratio table.

    The table is one column per trading day under a "Particulars" header, so
    the LAST column is today's figure. Reading the first column instead would
    quietly report a P/E from a week ago.
    """
    pe_row = next(
        (c for c in rows if c and c[0].startswith("Current P/E Ratio using Basic EPS")),
        None,
    )
    if not pe_row:
        return None, None

    # The page holds several "Particulars" headers and only one of them carries
    # dates — an earlier one reads "Unaudited / Audited". Match on width so the
    # header actually lines up with the ratio row.
    headers = [
        c for c in rows
        if c and c[0].strip().lower() == "particulars" and len(c) == len(pe_row)
    ]
    dates = headers[0][1:] if headers else []

    values = pe_row[1:]
    for offset, raw in enumerate(reversed(values)):
        value = _num(raw)
        if value is not None:
            index = len(values) - 1 - offset
            return value, (dates[index] if index < len(dates) else None)
    return None, None


def _clean_text(raw: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", raw or "")).strip()


def _item_text(item: ET.Element, tag: str) -> str:
    """Read an RSS field including any markup nested inside it.

    The Daily Star wraps its headlines in an unescaped anchor
    (``<title><a href="...">Headline</a></title>``), so ElementTree parses the
    anchor as a child and ``findtext`` returns an empty string. Every Daily
    Star headline came back blank because of it. itertext() collects the text
    of descendants too, which is what a malformed feed like this needs.
    """
    element = item.find(tag)
    return "" if element is None else "".join(element.itertext())


def _feed_date(raw: str | None) -> tuple[str | None, float]:
    """Parse an RSS date. Undated items sort last.

    Some Bangladeshi feeds stamp "+06:00" where RFC 2822 wants "+0600".
    parsedate_to_datetime silently returns a naive datetime for those instead
    of raising, which would then be read as UTC and push the article six hours
    into the future. Normalise the offset first.
    """
    if not raw:
        return None, 0.0
    normalised = re.sub(r"([+-]\d{2}):(\d{2})\s*$", r"\1\2", raw.strip())
    try:
        dt = parsedate_to_datetime(normalised)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), dt.timestamp()
    except Exception:
        return raw, 0.0


async def _fetch_news(client: httpx.AsyncClient, key: str) -> list[dict]:
    source = NEWS_SOURCES[key]
    r = await client.get(source["url"], follow_redirects=True)
    r.raise_for_status()

    articles = []
    for item in ET.fromstring(r.content).findall(".//item"):
        published, sort_key = _feed_date(item.findtext("pubDate"))
        articles.append(
            {
                "source": key,
                "source_name": source["name"],
                "region": source["region"],
                "scope": source["scope"],
                "headline": _clean_text(_item_text(item, "title")),
                "url": (item.findtext("link") or "").strip(),
                "summary": _clean_text(_item_text(item, "description"))[:300],
                "published": published,
                "_sort": sort_key,
            }
        )
    return articles


def _market_status() -> dict:
    """Whether DSE is trading right now.

    Prices outside session hours are the previous close. Saying so stops a
    stale figure being read as a live one.
    """
    now = datetime.now(DHAKA_TZ)
    is_trading_day = now.weekday() in TRADING_DAYS
    in_hours = dtime(10, 0) <= now.time() <= dtime(14, 30)
    open_now = is_trading_day and in_hours

    return {
        "open": open_now,
        "dhaka_time": now.strftime("%Y-%m-%d %H:%M"),
        "session": "Sunday-Thursday, 10:00-14:30 Asia/Dhaka",
        "data_is": "live during the session" if open_now else "last completed session",
    }


async def _sector_map() -> dict[str, int]:
    """Sector name -> DSE industry number, read from the listing page."""
    async with await _client() as c:
        r = await c.get(DSE_INDUSTRY_URL, follow_redirects=True)
        r.raise_for_status()

    sectors: dict[str, int] = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", r.text, re.S):
        match = re.search(r"companylistbyindustry\.php\?industryno=(\d+)", row)
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        ]
        cells = [c for c in cells if c]
        if match and len(cells) >= 2:
            sectors.setdefault(cells[1], int(match.group(1)))
    if not sectors:
        raise RuntimeError("Parsed zero sectors — dsebd.org layout may have changed.")
    return sectors


async def _sector_members(industry_no: int) -> set[str]:
    """Trading codes belonging to one sector.

    Only membership is taken from this page. Its columns lack a trade count,
    so the figures themselves come from the main price list, where an untraded
    share can still be told apart from one that fell to nothing.
    """
    async with await _client() as c:
        r = await c.get(DSE_SECTOR_PRICE_URL, params={"area": industry_no}, follow_redirects=True)
        r.raise_for_status()

    codes = set()
    for cells in _table_rows(r.text):
        if len(cells) >= 6 and cells[1].upper() not in {"TRADING CODE", ""}:
            codes.add(cells[1].strip().upper())
    return codes


async def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT, verify=SSL_CONTEXT)


async def _fetch_dse() -> list[dict]:
    async with await _client() as c:
        r = await c.get(DSE_URL, follow_redirects=True)
        r.raise_for_status()

    stocks = []
    for cells in _table_rows(r.text):
        # #, CODE, LTP, HIGH, LOW, CLOSEP, YCP, CHANGE, TRADE, VALUE, VOLUME
        if len(cells) < 11 or cells[1].upper() == "TRADING CODE":
            continue
        stocks.append(
            _build(cells[1], _num(cells[2]), _num(cells[6]), _num(cells[3]),
                   _num(cells[4]), _num(cells[8]), _num(cells[9]), _num(cells[10]), "dse")
        )
    if not stocks:
        raise RuntimeError("Parsed zero DSE stocks — dsebd.org layout may have changed.")
    return stocks


async def _fetch_cse() -> list[dict]:
    async with await _client() as c:
        r = await c.get(CSE_URL, follow_redirects=True)
        r.raise_for_status()

    stocks = []
    for cells in _table_rows(r.text):
        # SL, CODE, LTP, OPEN, HIGH, LOW, YCP, TRADE, VALUE(MN), VOLUME
        if len(cells) < 10 or cells[1].upper() == "STOCK CODE":
            continue
        stocks.append(
            _build(cells[1], _num(cells[2]), _num(cells[6]), _num(cells[4]),
                   _num(cells[5]), _num(cells[7]), _num(cells[8]), _num(cells[9]), "cse")
        )
    if not stocks:
        raise RuntimeError("Parsed zero CSE stocks — cse.com.bd layout may have changed.")
    return stocks


async def _fetch(exchange: str) -> list[dict]:
    if exchange not in EXCHANGES:
        raise ValueError(f"exchange must be 'dse' or 'cse', got {exchange!r}")
    return await (_fetch_dse() if exchange == "dse" else _fetch_cse())


@mcp.tool
async def get_stock(codes: list[str], exchange: str = "dse") -> dict:
    """Current prices for specific trading codes on one exchange.

    Codes are short symbols like ['GP', 'BRACBANK']. Use compare_exchanges to
    see one share priced on both markets at once.
    """
    wanted = {c.strip().upper() for c in codes if c.strip()}
    if not wanted:
        raise ValueError("Provide at least one trading code.")

    stocks = await _fetch(exchange)
    found = [s for s in stocks if s["code"].upper() in wanted]
    missing = sorted(wanted - {s["code"].upper() for s in found})

    return {
        "exchange": EXCHANGES[exchange],
        "stocks": found,
        "not_found": missing or None,
        "disclaimer": DISCLAIMER,
    }


@mcp.tool
async def compare_exchanges(code: str) -> dict:
    """Price the same share on both Dhaka and Chittagong exchanges.

    Most Bangladeshi companies are listed on both. Prices can differ, and the
    gap is the kind of thing you cannot see without checking two sites.
    """
    target = code.strip().upper()
    if not target:
        raise ValueError("Provide a trading code.")

    dse, cse = await _fetch_dse(), await _fetch_cse()
    d = next((s for s in dse if s["code"].upper() == target), None)
    c = next((s for s in cse if s["code"].upper() == target), None)

    spread = None
    if d and c and d["price"] and c["price"]:
        spread = {
            "difference_bdt": round(d["price"] - c["price"], 2),
            "difference_pct": round((d["price"] - c["price"]) / c["price"] * 100, 2),
            "cheaper_on": "cse" if d["price"] > c["price"] else "dse",
        }

    return {
        "code": target,
        "dse": d,
        "cse": c,
        "spread": spread,
        "note": (
            None if d and c
            else "Listed on DSE only." if d
            else "Listed on CSE only." if c
            else f"{target} was not found on either exchange — check the code with search_stock."
        ),
        "disclaimer": DISCLAIMER,
    }


@mcp.tool
async def top_movers(direction: str = "gainers", exchange: str = "dse", limit: int = 10) -> dict:
    """Biggest movers of the session on one exchange.

    `direction` is 'gainers', 'losers', 'volume' or 'value'. Gainers and losers
    rank by percent change, so cheap and expensive shares compare fairly.
    Shares that did not trade are excluded rather than shown as total losses.
    """
    valid = {"gainers", "losers", "volume", "value"}
    if direction not in valid:
        raise ValueError(f"direction must be one of {sorted(valid)}")
    limit = max(1, min(limit, 50))

    stocks = await _fetch(exchange)
    if direction in {"gainers", "losers"}:
        pool = [s for s in stocks if s["change_pct"] is not None]
        pool.sort(key=lambda s: s["change_pct"], reverse=(direction == "gainers"))
    else:
        field = "volume" if direction == "volume" else "value_mn_bdt"
        pool = [s for s in stocks if s[field]]
        pool.sort(key=lambda s: s[field], reverse=True)

    return {
        "exchange": EXCHANGES[exchange],
        "direction": direction,
        "total_listed": len(stocks),
        "results": pool[:limit],
        "disclaimer": DISCLAIMER,
    }


@mcp.tool
async def market_summary(exchange: str = "dse") -> dict:
    """Market breadth — how many shares rose, fell, held flat or never traded."""
    stocks = await _fetch(exchange)
    rated = [s for s in stocks if s["change_pct"] is not None]
    up = [s for s in rated if s["change_pct"] > 0]
    down = [s for s in rated if s["change_pct"] < 0]

    return {
        "exchange": EXCHANGES[exchange],
        "listed": len(stocks),
        "advanced": len(up),
        "declined": len(down),
        "unchanged": len(rated) - len(up) - len(down),
        "not_traded": len([s for s in stocks if not s["traded"]]),
        "breadth": (
            "bullish" if len(up) > len(down) * 1.2
            else "bearish" if len(down) > len(up) * 1.2
            else "mixed"
        ),
        "total_turnover_mn_bdt": round(sum(s["value_mn_bdt"] or 0 for s in stocks), 2),
        "market": _market_status(),
        "disclaimer": DISCLAIMER,
    }


@mcp.tool
async def search_stock(query: str, exchange: str = "dse") -> dict:
    """Find trading codes containing a substring, e.g. 'BANK' or 'PHARMA'."""
    needle = query.strip().upper()
    if not needle:
        raise ValueError("Provide a search term.")
    stocks = await _fetch(exchange)
    matches = [s for s in stocks if needle in s["code"].upper()]
    return {
        "exchange": EXCHANGES[exchange],
        "query": query,
        "matches": len(matches),
        "results": matches[:50],
    }


@mcp.tool
async def exchange_rate(currencies: list[str] | None = None) -> dict:
    """What one unit of foreign currency is worth in taka.

    Defaults to the currencies that matter most for Bangladeshi remittances.
    Rates are mid-market reference rates — banks and exchange houses apply
    their own spread, so what you actually receive will be lower.
    """
    picked = [c.strip().upper() for c in (currencies or ["USD", "EUR", "GBP", "SAR", "AED", "MYR"]) if c.strip()]

    async with await _client() as c:
        r = await c.get(FX_URL)
        r.raise_for_status()
        data = r.json()

    if data.get("result") != "success":
        raise RuntimeError(f"Rate provider returned: {data.get('result')}")

    rates = data.get("rates", {})
    out, unknown = [], []
    for code in picked:
        per_bdt = rates.get(code)
        if not per_bdt:
            unknown.append(code)
            continue
        out.append({"currency": code, "bdt_per_unit": round(1 / per_bdt, 4)})

    return {
        "base": "BDT",
        "updated": data.get("time_last_update_utc"),
        "rates": out,
        "unknown_currencies": unknown or None,
        "note": "Mid-market reference rates. Banks and exchange houses apply a spread.",
    }


@mcp.tool
async def company_profile(code: str) -> dict:
    """Fundamentals for one DSE-listed company: sector, market cap, P/E, capital.

    This is the context a price alone cannot give you — what business the
    company is in, how large it is, and what the market is paying per taka of
    earnings. DSE-listed companies only.
    """
    target = code.strip().upper()
    if not target:
        raise ValueError("Provide a trading code.")

    async with await _client() as c:
        r = await c.get(DSE_COMPANY_URL, params={"name": target}, follow_redirects=True)
        r.raise_for_status()

    rows = _table_rows(r.text)
    fields = _label_values(rows)
    pe, pe_date = _latest_pe(rows)

    sector = fields.get("Sector")
    if not sector and not fields.get("Market Capitalization (mn)"):
        raise ValueError(
            f"No DSE company page for {target!r}. Check the code with search_stock."
        )

    return {
        "code": target,
        "sector": sector,
        "instrument": fields.get("Type of Instrument"),
        "market_cap_mn_bdt": _num(fields.get("Market Capitalization (mn)", "")),
        "paid_up_capital_mn_bdt": _num(fields.get("Paid-up Capital (mn)", "")),
        "authorized_capital_mn_bdt": _num(fields.get("Authorized Capital (mn)", "")),
        "outstanding_shares": _num(fields.get("Total No. of Outstanding Securities", "")),
        "pe_ratio_basic": pe,
        "pe_as_of": pe_date,
        "financial_year_end": fields.get("Year End"),
        "disclaimer": DISCLAIMER,
    }


@mcp.tool
async def finance_news(
    keyword: str | None = None,
    sources: list[str] | None = None,
    business_only: bool = True,
    limit: int = 20,
) -> dict:
    """Latest business and financial news, newest first.

    Use this to explain what the market is doing — prices tell you a share
    moved, the news tells you why. Pass `keyword` to keep only articles
    mentioning a company, sector or topic.

    `sources` limits the scan: 'dailystar', 'tbsnews', 'dhakatribune' or 'ft'
    (international, paywalled links). Naming a source always includes it.

    Dhaka Tribune publishes no business-only feed, so its articles are general
    newsroom output. `business_only` keeps it out of the default mix — set it
    False for wider coverage, or name it in `sources` to read it directly.
    """
    picked = sources or [
        k for k, v in NEWS_SOURCES.items()
        if not business_only or v["scope"] == "business"
    ]
    unknown = [s for s in picked if s not in NEWS_SOURCES]
    if unknown:
        raise ValueError(f"Unknown source(s): {unknown}. Valid: {list(NEWS_SOURCES)}")

    async with await _client() as client:
        settled = await asyncio.gather(
            *(_fetch_news(client, k) for k in picked), return_exceptions=True
        )

    articles: list[dict] = []
    errors: dict[str, str] = {}
    for key, result in zip(picked, settled):
        if isinstance(result, Exception):
            errors[key] = type(result).__name__
        else:
            articles.extend(result)

    articles.sort(key=lambda a: a["_sort"], reverse=True)
    scanned = len(articles)

    if keyword:
        needle = keyword.lower()
        articles = [
            a for a in articles
            if needle in a["headline"].lower() or needle in a["summary"].lower()
        ]

    result = {
        "keyword": keyword,
        "business_only": business_only if sources is None else None,
        "sources_scanned": picked,
        "articles_scanned": scanned,
        "matches": len(articles),
        "articles": [{k: v for k, v in a.items() if k != "_sort"} for a in articles[:limit]],
    }
    if errors:
        result["unreachable"] = errors
    if keyword and not articles:
        result["note"] = (
            f"No mention of '{keyword}' in the newest {scanned} articles. "
            "These feeds carry recent stories only."
        )
    return result


@mcp.tool
def list_news_sources() -> dict:
    """Which news feeds are covered, and which financial papers are not."""
    return {
        "sources": [
            {"key": k, "name": v["name"], "region": v["region"], "scope": v["scope"]}
            for k, v in NEWS_SOURCES.items()
        ],
        "not_available": {
            "Bonik Barta": "single-page app — every path, including /api/v1/, returns the same HTML shell. No feed or API to read.",
            "New Age": "no working RSS feed found at any conventional path.",
        },
        "note": "FT links lead to paywalled articles; headlines and summaries are readable.",
    }


@mcp.tool
async def list_sectors() -> dict:
    """List the DSE sectors you can ask about, e.g. Bank, Textile, Pharmaceuticals."""
    sectors = await _sector_map()
    return {
        "count": len(sectors),
        "sectors": sorted(sectors),
        "note": "Pass any of these to sector_performance. Partial names work.",
    }


@mcp.tool
async def sector_performance(sector: str) -> dict:
    """How one DSE sector traded today — did banks rise while textiles fell?

    Aggregates every share in the sector: how many advanced, declined or never
    traded, the average move, and the best and worst performers. Partial names
    match, so "pharma" finds "Pharmaceuticals & Chemicals".
    """
    query = sector.strip().lower()
    if not query:
        raise ValueError("Provide a sector name. Use list_sectors to see the options.")

    sectors = await _sector_map()

    # Match in tiers, most specific first. A plain substring test is not enough:
    # "IT" appears inside "Financial Institutions", so the obvious query for the
    # IT sector would come back ambiguous.
    lowered = {name: name.lower() for name in sectors}
    for candidates in (
        [n for n, low in lowered.items() if low == query],
        [n for n, low in lowered.items() if low.startswith(query)],
        [n for n, low in lowered.items() if re.search(rf"\b{re.escape(query)}", low)],
        [n for n, low in lowered.items() if query in low],
    ):
        if len(candidates) == 1:
            name = candidates[0]
            break
        if len(candidates) > 1:
            raise ValueError(
                f"{sector!r} matches several sectors: {', '.join(sorted(candidates))}. "
                "Use a fuller name."
            )
    else:
        raise ValueError(
            f"No sector matching {sector!r}. Options: {', '.join(sorted(sectors))}"
        )
    codes = await _sector_members(sectors[name])
    stocks = [s for s in await _fetch_dse() if s["code"].upper() in codes]

    rated = [s for s in stocks if s["change_pct"] is not None]
    up = [s for s in rated if s["change_pct"] > 0]
    down = [s for s in rated if s["change_pct"] < 0]

    return {
        "sector": name,
        "companies": len(stocks),
        "advanced": len(up),
        "declined": len(down),
        "unchanged": len(rated) - len(up) - len(down),
        "not_traded": len([s for s in stocks if not s["traded"]]),
        "average_change_pct": round(sum(s["change_pct"] for s in rated) / len(rated), 2) if rated else None,
        "turnover_mn_bdt": round(sum(s["value_mn_bdt"] or 0 for s in stocks), 2),
        "best": max(rated, key=lambda s: s["change_pct"], default=None),
        "worst": min(rated, key=lambda s: s["change_pct"], default=None),
        "market": _market_status(),
        "disclaimer": DISCLAIMER,
    }


if __name__ == "__main__":
    mcp.run()
