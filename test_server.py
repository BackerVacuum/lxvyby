# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import asyncio
from fastmcp import Client
from server import mcp


async def main():
    async with Client(mcp) as c:
        print("TOOLS:", [t.name for t in await c.list_tools()], "\n")

        for ex in ("dse", "cse"):
            m = (await c.call_tool("market_summary", {"exchange": ex})).data
            total = m["advanced"] + m["declined"] + m["unchanged"] + m["not_traded"]
            print(f"[{ex.upper()}] listed={m['listed']} up={m['advanced']} down={m['declined']} "
                  f"flat={m['unchanged']} untraded={m['not_traded']} -> {m['breadth']}")
            print(f"      arithmetic: {total} == {m['listed']} ? {total == m['listed']}")
            print(f"      turnover={m['total_turnover_mn_bdt']} mn BDT")

        g = (await c.call_tool("top_movers", {"direction": "gainers", "exchange": "cse", "limit": 3})).data
        print(f"\n[CSE gainers]")
        for s in g["results"]:
            print(f"   {s['code']:<13} {s['price']:>8} {s['change_pct']:+.2f}%")

        cmp = (await c.call_tool("compare_exchanges", {"code": "GP"})).data
        print(f"\n[compare GP] dse={cmp['dse']['price']} cse={cmp['cse']['price']}")
        print(f"   spread={cmp['spread']}")

        cmp2 = (await c.call_tool("compare_exchanges", {"code": "NOTREAL"})).data
        print(f"[compare NOTREAL] note={cmp2['note']}")

        fx = (await c.call_tool("exchange_rate", {})).data
        print(f"\n[FX] updated={fx['updated']}")
        for r in fx["rates"]:
            print(f"   1 {r['currency']} = {r['bdt_per_unit']} BDT")

        fx2 = (await c.call_tool("exchange_rate", {"currencies": ["USD", "XYZ"]})).data
        print(f"   unknown handled: {fx2['unknown_currencies']}")

        print("\n[sector_performance]")
        for sec in ("Bank", "pharma", "IT"):
            d = (await c.call_tool("sector_performance", {"sector": sec})).data
            print(f"   {sec:<8} -> {d['sector'][:26]:<26} n={d['companies']:<3} "
                  f"up={d['advanced']:<3} down={d['declined']:<3} avg={d['average_change_pct']}%")
        m = (await c.call_tool("market_summary", {})).data
        print(f"   market open={m['market']['open']} ({m['market']['dhaka_time']} Dhaka) "
              f"-> {m['market']['data_is']}")

        print("\n[company_profile]")
        for code in ("GP", "BRACBANK", "BEXIMCO"):
            d = (await c.call_tool("company_profile", {"code": code})).data
            print(f"   {d['code']:<10} {str(d['sector'])[:20]:<20} cap={d['market_cap_mn_bdt']:>12,} "
                  f"P/E={d['pe_ratio_basic']} ({d['pe_as_of']})")
        try:
            await c.call_tool("company_profile", {"code": "FAKE123"})
            print("   FAKE123: NO ERROR RAISED (bug)")
        except Exception:
            print("   FAKE123: correctly rejected")


asyncio.run(main())
