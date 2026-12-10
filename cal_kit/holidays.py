"""Server-side German school & public holiday helper with persistent 1-year file cache (DSGVO-safe)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import time
import urllib.parse
import urllib.request

from django.conf import settings

DE_STATES = [
    ("DE-BW", "Baden-Württemberg"),
    ("DE-BY", "Bayern"),
    ("DE-BE", "Berlin"),
    ("DE-BB", "Brandenburg"),
    ("DE-HB", "Bremen"),
    ("DE-HH", "Hamburg"),
    ("DE-HE", "Hessen"),
    ("DE-MV", "Mecklenburg-Vorpommern"),
    ("DE-NI", "Niedersachsen"),
    ("DE-NW", "Nordrhein-Westfalen"),
    ("DE-RP", "Rheinland-Pfalz"),
    ("DE-SL", "Saarland"),
    ("DE-SN", "Sachsen"),
    ("DE-ST", "Sachsen-Anhalt"),
    ("DE-SH", "Schleswig-Holstein"),
    ("DE-TH", "Thüringen"),
]

# Built-in offline fallback for Baden-Württemberg (2025-2027)
_BW_FALLBACK = {
    2025: [
        ("2025-01-01", "2025-01-04"),  # Weihnachtsferien + Neujahr
        ("2025-01-06", "2025-01-06"),  # Heilige Drei Könige
        ("2025-04-14", "2025-04-26"),  # Osterferien
        ("2025-05-01", "2025-05-01"),  # Tag der Arbeit
        ("2025-05-29", "2025-05-29"),  # Christi Himmelfahrt
        ("2025-06-09", "2025-06-21"),  # Pfingstferien + Fronleichnam
        ("2025-07-31", "2025-09-13"),  # Sommerferien
        ("2025-10-03", "2025-10-03"),  # Tag der Deutschen Einheit
        ("2025-10-27", "2025-10-31"),  # Herbstferien
        ("2025-11-01", "2025-11-01"),  # Allerheiligen
        ("2025-12-22", "2025-12-31"),  # Weihnachtsferien
    ],
    2026: [
        ("2026-01-01", "2026-01-06"),  # Weihnachtsferien + Heilige Drei Könige
        ("2026-03-30", "2026-04-11"),  # Osterferien (inkl. Karfreitag & Ostermontag)
        ("2026-05-01", "2026-05-01"),  # Tag der Arbeit
        ("2026-05-14", "2026-05-14"),  # Christi Himmelfahrt
        ("2026-05-25", "2026-06-05"),  # Pfingstmontag + Pfingstferien + Fronleichnam
        ("2026-07-30", "2026-09-12"),  # Sommerferien
        ("2026-10-03", "2026-10-03"),  # Tag der Deutschen Einheit
        ("2026-10-26", "2026-10-31"),  # Herbstferien
        ("2026-11-01", "2026-11-01"),  # Allerheiligen
        ("2026-12-23", "2026-12-31"),  # Weihnachtsferien
    ],
    2027: [
        ("2027-01-01", "2027-01-09"),  # Weihnachtsferien + Heilige Drei Könige
        ("2027-03-22", "2027-04-03"),  # Osterferien
        ("2027-05-01", "2027-05-01"),  # Tag der Arbeit
        ("2027-05-06", "2027-05-06"),  # Christi Himmelfahrt
        ("2027-05-17", "2027-05-29"),  # Pfingstmontag + Pfingstferien + Fronleichnam
        ("2027-07-29", "2027-09-11"),  # Sommerferien
        ("2027-10-03", "2027-10-03"),  # Tag der Deutschen Einheit
        ("2027-11-01", "2027-11-06"),  # Allerheiligen + Herbstferien
        ("2027-12-23", "2027-12-31"),  # Weihnachtsferien
    ],
}

CACHE_TTL_SECONDS = 365 * 86400


def _cache_file_path(state_code: str, year: int) -> Path:
    media_root = getattr(settings, "MEDIA_ROOT", "") or ""
    if media_root:
        base = Path(media_root) / "cal_kit"
    else:
        base = Path(getattr(settings, "BASE_DIR", ".")) / "data" / "cal_kit"
    safe_state = "".join(c for c in state_code.upper() if c.isalnum() or c == "-") or "DE-BW"
    return base / f"holidays_{safe_state}_{int(year)}.json"


def _fetch_openholidays_ranges(state_code: str, year: int) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []
    v_from = f"{year}-01-01"
    v_to = f"{year}-12-31"
    for endpoint in ("SchoolHolidays", "PublicHolidays"):
        params = urllib.parse.urlencode({
            "countryIsoCode": "DE",
            "subdivisionCode": state_code,
            "validFrom": v_from,
            "validTo": v_to,
        })
        url = f"https://openholidaysapi.org/{endpoint}?{params}"
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "DjangoBaukasten-CalKit/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if isinstance(payload, list):
            for item in payload:
                s = str(item.get("startDate") or "")[:10]
                e = str(item.get("endDate") or s)[:10]
                if len(s) == 10 and len(e) == 10:
                    ranges.append((s, e))
    return ranges


def get_holiday_ranges(state_code: str = "DE-BW", year: int = 2026) -> list[tuple[date, date]]:
    """Return list of (start_date, end_date) holiday ranges for state_code & year (cached 365 days on disk)."""
    st = (state_code or "DE-BW").strip().upper()
    if st not in dict(DE_STATES):
        st = "DE-BW"

    cpath = _cache_file_path(st, year)
    raw_ranges: list[tuple[str, str]] | None = None

    try:
        if cpath.exists():
            data = json.loads(cpath.read_text(encoding="utf-8"))
            fetched_at = float(data.get("fetched_at") or 0)
            if (time.time() - fetched_at) < CACHE_TTL_SECONDS and isinstance(data.get("ranges"), list):
                raw_ranges = [(str(r[0])[:10], str(r[1])[:10]) for r in data["ranges"] if isinstance(r, list) and len(r) == 2]
    except Exception:
        raw_ranges = None

    if raw_ranges is None:
        try:
            fetched = _fetch_openholidays_ranges(st, year)
            if fetched:
                raw_ranges = fetched
                try:
                    cpath.parent.mkdir(parents=True, exist_ok=True)
                    cpath.write_text(
                        json.dumps({"state": st, "year": year, "fetched_at": time.time(), "ranges": raw_ranges}),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
        except Exception:
            raw_ranges = None

    if raw_ranges is None and st == "DE-BW" and year in _BW_FALLBACK:
        raw_ranges = list(_BW_FALLBACK[year])

    parsed: list[tuple[date, date]] = []
    for s_str, e_str in (raw_ranges or []):
        try:
            s_d = datetime.strptime(s_str, "%Y-%m-%d").date()
            e_d = datetime.strptime(e_str, "%Y-%m-%d").date()
            parsed.append((s_d, e_d if e_d >= s_d else s_d))
        except ValueError:
            continue
    return parsed


def is_holiday(d: date, ranges_by_year: dict[int, list[tuple[date, date]]], state_code: str) -> bool:
    if d.year not in ranges_by_year:
        ranges_by_year[d.year] = get_holiday_ranges(state_code, d.year)
    for s_d, e_d in ranges_by_year[d.year]:
        if s_d <= d <= e_d:
            return True
    return False


def generate_series_dates_excluding_holidays(
    start_date: date,
    weekdays: list[int],
    count: int,
    state_code: str = "DE-BW",
    interval: int = 1,
) -> list[date]:
    """Generate `count` course dates matching `weekdays`, skipping school & public holidays."""
    target_wds = set(weekdays) if weekdays else {start_date.weekday()}
    max_count = max(1, min(104, int(count)))
    iv = max(1, int(interval))
    ranges_cache: dict[int, list[tuple[date, date]]] = {}
    result: list[date] = []

    cur = start_date
    guard = 0
    while len(result) < max_count and guard < 1500:
        guard += 1
        weeks_since = (cur - start_date).days // 7
        if (weeks_since % iv == 0) and (cur.weekday() in target_wds):
            if not is_holiday(cur, ranges_cache, state_code):
                result.append(cur)
        cur += timedelta(days=1)
    return result
