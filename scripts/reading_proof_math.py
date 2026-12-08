"""Reproduce the two Lam Research regional bridges from six specific EDGAR filings."""

import html
import os
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP

import requests

# Transcribed from the geographic revenue tables in the linked SEC filings
# on 2026-12-09. March uses the current nine-month column (third numeric one).
REGIONS = (
    "China",
    "Korea",
    "Taiwan",
    "Japan",
    "United States",
    "Southeast Asia",
    "Europe",
)
FILINGS = (
    (
        "2023-03-26",
        "081",
        (3633692, 2780158, 2825827, 1440857, 1402641, 1225835, 912249),
        14221259,
    ),
    (
        "2023-06-25",
        "102",
        (4462663, 3551742, 3477862, 1758364, 1665136, 1354471, 1158278),
        17428516,
    ),
    (
        "2023-09-24",
        "115",
        (1687311, 547945, 242490, 324520, 282224, 159103, 238469),
        3482062,
    ),
    (
        "2026-03-29",
        "022",
        (6138046, 3189325, 3413611, 1548335, 914630, 923993, 382512),
        16510452,
    ),
    (
        "2026-06-28",
        "037",
        (7859811, 4505327, 5222915, 2171088, 1528912, 1245931, 698706),
        23232690,
    ),
    (
        "2026-09-27",
        "054",
        (2885608, 1634115, 1482087, 721509, 663102, 531694, 301303),
        8219418,
    ),
)
PERIODS = {
    "03": ("10-Q", "Nine Months Ended", 2),
    "06": ("10-K", "Year Ended", 0),
    "09": ("10-Q", "Three Months Ended", 0),
}


def _extract(document, period, column):
    """Read the first geographical dollar block only, excluding percentages and assets."""
    for table in re.findall(r"<table\b[^>]*>(.*?)</table>", document, re.I | re.S):
        if "China" not in table or "Taiwan" not in table:
            continue
        rows = [
            " ".join(html.unescape(re.sub(r"<[^>]+>", " ", row)).split())
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S)
        ]
        header = " ".join(rows[:7]).lower()
        if period.lower() not in header or "thousands" not in header:
            continue
        values = {}
        for row in rows:
            numbers = re.findall(r"\b\d{1,3}(?:,\d{3})+\b", row)
            if len(numbers) <= column:
                continue
            value = int(numbers[column].replace(",", ""))
            region = next((r for r in REGIONS if row.startswith(r + " ")), None)
            if region:
                values[region] = value
            elif len(values) == len(REGIONS) and value == sum(values.values()):
                return values, value
    raise ValueError("geographic revenue table not verified")


def _source(filing):
    date, suffix, cached, total = filing
    form, period, column = PERIODS[date[5:7]]
    url = (
        f"https://www.sec.gov/Archives/edgar/data/707549/0000707549{date[2:4]}"
        f"000{suffix}/lrcx-{date.replace('-', '')}.htm"
    )
    values = dict(zip(REGIONS, cached))
    if sum(values.values()) != total:
        raise ValueError(f"Cached regional sum differs from total on {date}")
    result = dict(
        url=url,
        date=date,
        form=form,
        period=period,
        numeric_column=column + 1,
        table="Revenue by geographic region",
        cache_verified="2026-12-09",
    )
    try:
        headers = {
            "User-Agent": os.getenv("SEC_USER_AGENT") or "KC Desk filing verification"
        }
        response = requests.get(url, headers=headers, timeout=(4, 8))
        response.raise_for_status()
        live, reported = _extract(response.text, period, column)
    except (requests.RequestException, ValueError) as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        result.update(
            method="verified_sec_cache",
            reason=f"HTTP {status}" if status else type(exc).__name__,
        )
    else:
        if (live, reported) != (values, total):
            raise ValueError(
                f"Live SEC figures differ from verified snapshot on {date}"
            )
        values, total = live, reported
        result.update(method="live_sec", matches_cache=True)
    result.update(regions=values, total=total, regional_sum_verified=True)
    return result


def _amounts(values, total):
    return {
        "china": values["China"],
        "other": sum(values[r] for r in REGIONS[1:]),
        "total": total,
    }


def _bridge(march, june, september):
    m, y, s = (
        _amounts(row["regions"], row["total"]) for row in (march, june, september)
    )
    q = {k: y[k] - m[k] for k in y}
    delta = {k: s[k] - q[k] for k in y}
    checks = {
        "june_regions": q["china"] + q["other"] == q["total"],
        "september_regions": s["china"] + s["other"] == s["total"],
        "delta_regions": delta["china"] + delta["other"] == delta["total"],
        "residual_other": delta["other"] == (s["total"] - q["total"]) - delta["china"],
    }
    if not all(checks.values()):
        raise ValueError(f"Regional reconciliation failed for {june['date']}")
    # Keep thousand-dollar precision until the last display conversion.
    display = {
        k: str((Decimal(v) / 100000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        for k, v in delta.items()
    }
    return dict(
        june_quarter=q,
        september_quarter=s,
        delta=delta,
        delta_usd_100m=display,
        calculations={
            k: [
                f"{y[k]} - {m[k]} = {q[k]}",
                f"{s[k]} - {q[k]} = {delta[k]}",
                f"{delta[k]} / 100000 ≈ {display[k]} 亿美元",
            ]
            for k in y
        },
        reconciliation=f"{delta['china']} + ({delta['other']}) = {delta['total']}",
        checks=checks,
    )


def collect(key):
    """Return JSON-ready evidence for this historical comparison. SEC needs no API key."""
    del key
    with ThreadPoolExecutor(max_workers=3) as pool:
        sources = list(pool.map(_source, FILINGS))
    years = {sources[i]["date"][:4]: _bridge(*sources[i : i + 3]) for i in (0, 3)}
    return {
        "company": "Lam Research 泛林集团",
        "sources": sources,
        "years": years,
        "checks": {year: all(row["checks"].values()) for year, row in years.items()},
        "unit": "原始收入及差额均为千美元。换算亿美元除以100000，各项独立四舍五入至两位。",
        "period": "按自然年分别比较截至6月与9月的两个相邻财季。6月单季等于当财年全年减截至3月的财年前九个月。9月是下一财年的首季。增量为9月单季减6月单季。",
        "scope": "KC按泛林披露的客户设施所在地计算。China沿用财报分类，其他为其余六区合计。公司收入含服务，不能直接推算全球设备支出、订单或客户采购动机。",
        "provenance": "live_sec为本次从SEC地区表提取并与快照核对，verified_sec_cache为使用此前逐表核实的数字，原因见各条reason。计算归KC。",
    }
