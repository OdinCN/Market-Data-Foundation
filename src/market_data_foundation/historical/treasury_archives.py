"""Smallest official Treasury XML segments (manifest effective 2026-12-01)."""

import re

TREASURY_ARCHIVES = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rate-archives/"
)
SEGMENTS = {
    "par-yield-curve-rates": ((1990, 1999), (2000, 2009), (2010, 2019), (2020, 2023)),
    "par-real-yield-curve-rates": ((2003, 2009), (2010, 2019), (2020, 2023)),
}
MULTI_YEAR_ARCHIVES = {
    TREASURY_ARCHIVES + f"{curve}-{start}-{end}.xml": (start, end)
    for curve, segments in SEGMENTS.items()
    for start, end in segments
}


def archive_url(curve, year):
    if year >= 2024:
        return TREASURY_ARCHIVES + f"{curve}-{year}.xml"
    for start, end in SEGMENTS[curve]:
        if start <= year <= end:
            return TREASURY_ARCHIVES + f"{curve}-{start}-{end}.xml"
    return None


def archive_years(url):
    """Only exact registered segments or the annual files published since 2024."""
    if url in MULTI_YEAR_ARCHIVES:
        return MULTI_YEAR_ARCHIVES[url]
    match = re.fullmatch(
        re.escape(TREASURY_ARCHIVES)
        + r"par-(?:real-)?yield-curve-rates-([0-9]{4})\.xml",
        url,
    )
    if match and int(match[1]) >= 2024:
        return (int(match[1]),) * 2
    return None


def response_byte_limit(url):
    # No increase for annual XML, query-era requests or other public documents.
    return 4_000_000 if url in MULTI_YEAR_ARCHIVES else 2_000_000
