"""EPG gap analysis: every content guide entry per service as an Excel workbook.

`dvbi-check epg <list>` fetches the schedules of all services the same way as the `cg` module
(A177 6.5.2.1: 3-hour aligned requests of 6 or 12 hours, merged per service), lists every
ScheduleEvent with start and end time and marks gaps and overlaps. For each entry it shows
whether the ProgramInformation provides a synopsis and a preview image.

The workbook is written in openpyxl's write-only mode, so memory stays flat even for large lists.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from .checks.contentguide import (TVA_PREFIX, Block, block_url, dropped_at_end, events_of, inclusive_state, kid,
                                  kids, schedule_blocks, txt)
from .config import Config
from .httpclient import HttpClient
from .loader import load
from .sl import Service, ServiceListDoc

IMAGE_RE = re.compile(r"\.(jpe?g|png|webp)(\?|$)", re.I)


@dataclass
class Entry:
    start: datetime
    end: datetime
    crid: str | None
    title: str | None = None
    synopsis: bool | None = None      # None: no ProgramInformation for this CRID
    image: bool | None = None
    status: str = "ok"                # ok | overlap
    overlap_min: float = 0.0          # overlap with the previous entries


@dataclass
class Gap:
    start: datetime
    end: datetime

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass
class ServiceEpg:
    uid: str
    name: str
    lcn: int | None
    sid: str | None = None
    endpoint: str | None = None
    rows: list = field(default_factory=list)          # Entry and Gap, chronological
    errors: list[str] = field(default_factory=list)   # failed requests, missing source
    notes: list[str] = field(default_factory=list)    # server behaviour, e.g. programmes dropped at request ends
    inclusive: str | None = None                      # whether the server honoured inclusive=true
    requests: int = 0

    @property
    def entries(self) -> list[Entry]:
        return [r for r in self.rows if isinstance(r, Entry)]

    def summary(self, range_start: datetime, range_end: datetime, gap_min: float) -> dict:
        es = self.entries
        gaps = [r for r in self.rows if isinstance(r, Gap)]
        big = [g for g in gaps if g.minutes > gap_min]
        span = (range_end - range_start).total_seconds()
        covered = span - sum((g.end - g.start).total_seconds() for g in gaps)
        with_pi = [e for e in es if e.synopsis is not None]
        return {
            "entries": len(es),
            "gaps": len(big),
            "gap_minutes": round(sum(g.minutes for g in big)),
            "small_gaps": len(gaps) - len(big),
            "overlaps": sum(1 for e in es if e.status == "overlap"),
            "coverage": covered / span if es and span else 0.0,
            "synopsis": sum(1 for e in es if e.synopsis) / len(es) if es else None,
            "image": sum(1 for e in es if e.image) / len(es) if es else None,
            "no_pi": len(es) - len(with_pi),
        }


# ------------------------------------------------------------------ collecting
def _program_info(pi) -> tuple[str | None, bool, bool]:
    bd = kid(pi, "BasicDescription")
    if bd is None:
        return None, False, False
    titles = kids(bd, "Title")
    main = next((t for t in titles if t.get("type", "main") == "main"), titles[0] if titles else None)
    title = (main.text or "").strip() if main is not None else None
    synopsis = any((s.text or "").strip() for s in kids(bd, "Synopsis"))
    image = False
    for rm in kids(bd, "RelatedMaterial"):
        for mu in rm.iter("{*}MediaUri"):
            ct = (mu.get("contentType") or "").lower()
            if mu.text and (ct.startswith("image/") or IMAGE_RE.search(mu.text)):
                image = True
    return title, synopsis, image


def fetch_entries(client: HttpClient, ep: str, sid: str, bs: datetime, be: datetime,
                  inclusive: bool = True) -> tuple[list[Entry], str | None]:
    url = block_url(ep, sid, bs, be, inclusive)
    r = client.get(url, use_cache=False)
    if not r.ok:
        return [], f"{r.describe()} · {url}"
    try:
        root = etree.fromstring(r.content, etree.XMLParser(no_network=True, resolve_entities=False, huge_tree=True))
    except etree.XMLSyntaxError as e:
        return [], f"not well-formed XML ({e}) · {url}"
    q = etree.QName(root)
    if q.localname != "TVAMain" or not (q.namespace or "").startswith(TVA_PREFIX):
        return [], f"root element is not TVAMain · {url}"
    pd = kid(root, "ProgramDescription")
    programs = {pi.get("programId"): pi for pi in kids(kid(pd, "ProgramInformationTable"), "ProgramInformation")}
    out = []
    for s in kids(kid(pd, "ProgramLocationTable"), "Schedule"):
        for e in events_of(s):
            if not (e.start and e.end):
                continue
            entry = Entry(e.start, e.end, e.crid)
            pi = programs.get(e.crid)
            if pi is not None:
                entry.title, entry.synopsis, entry.image = _program_info(pi)
            else:  # title from the instance as a fallback
                for ev in kids(s, "ScheduleEvent"):
                    p = kid(ev, "Program")
                    if p is not None and p.get("crid") == e.crid:
                        entry.title = txt(kid(ev, "InstanceDescription"), "Title")
                        break
            out.append(entry)
    return out, None


def analyse(entries: list[Entry], range_start: datetime, range_end: datetime) -> list:
    """Sorts and de-duplicates the entries and inserts Gap rows; marks overlaps.

    Only entries overlapping [range_start, range_end) are kept. A gap is any period without an
    entry, including the start and end of the range.
    """
    seen, uniq = set(), []
    for e in sorted(entries, key=lambda e: (e.start, e.end)):
        key = (e.crid, e.start)
        if key not in seen and e.end > range_start and e.start < range_end:
            seen.add(key)
            uniq.append(e)
    rows, cursor = [], range_start
    for e in uniq:
        if e.start > cursor:
            rows.append(Gap(cursor, e.start))
        elif e.start < cursor and rows:
            e.status = "overlap"
            e.overlap_min = (min(cursor, e.end) - e.start).total_seconds() / 60
        rows.append(e)
        cursor = max(cursor, e.end)
    if cursor < range_end:
        rows.append(Gap(cursor, range_end))
    return rows


def _lcns(doc: ServiceListDoc) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in doc.lcn_tables:
        for lcn in t.findall("d:LCN", doc.nsmap):
            ref, num = lcn.get("serviceRef"), lcn.get("channelNumber")
            if ref and num and num.isdigit():
                out[ref] = min(out.get(ref, int(num)), int(num))
    return out


def collect_service(client: HttpClient, doc: ServiceListDoc, svc: Service, lcn: int | None,
                    windows: list[tuple[datetime, datetime]], range_start, range_end,
                    inclusive: bool = True) -> ServiceEpg:
    se = ServiceEpg(svc.uid, svc.name, lcn)
    cgs = doc.cg_source_for(svc)
    se.endpoint = doc.endpoint(cgs, "ScheduleInfoEndpoint")
    if cgs is None or not se.endpoint:
        se.errors.append("no content guide source" if cgs is None else "no ScheduleInfoEndpoint")
        return se
    se.sid = doc.cg_service_id(svc)
    entries, blocks = [], []
    for bs, be in windows:
        got, err = fetch_entries(client, se.endpoint, se.sid, bs, be, inclusive)
        se.requests += 1
        entries += got
        blocks.append(Block(bs, be, block_url(se.endpoint, se.sid, bs, be, inclusive), err is None, got))
        if err:
            se.errors.append(err)
    if inclusive:
        se.inclusive = inclusive_state(blocks)
        if se.inclusive == "supported":
            drops = dropped_at_end(blocks)
            if drops:
                tz = range_start.tzinfo
                ex = ", ".join(f"{e.start.astimezone(tz):%Y-%m-%d %H:%M}" for e, _ in drops[:3])
                se.notes.append(f"{len(drops)} programmes are missing from the request in which they start "
                                f"(A177 6.5.2.1), e.g. {ex} – only returned as 'already running' by the next request")
        elif se.inclusive == "not supported":
            se.notes.append("server ignores inclusive=true – programmes running at the start of a request "
                            "only come from the previous request")
    se.rows = analyse(entries, range_start, range_end)
    return se


def collect(location: str, cfg: Config, services: str | None = None,
            now: datetime | None = None) -> tuple[ServiceListDoc, list[ServiceEpg], datetime, datetime]:
    client = HttpClient(cfg.user_agent, cfg.timeout, cfg.retries)
    src = load(location, client, cfg.postcode)
    doc = ServiceListDoc(src.data, src.location)
    tz = ZoneInfo(cfg.cg_timezone)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    range_start = datetime.combine(today - timedelta(days=cfg.cg_days_past), time(0), tz)
    range_end = datetime.combine(today + timedelta(days=cfg.cg_days_future + 1), time(0), tz)
    hours = cfg.cg_window_hours if cfg.cg_window_hours in (6, 12) else 12
    windows = schedule_blocks(range_start, range_end, hours)
    lcns = _lcns(doc)
    svcs = [s for s in doc.services if "end-of-service-list" not in s.uid]
    if services:
        rx = re.compile(services, re.I)
        svcs = [s for s in svcs if rx.search(s.name or "") or rx.search(s.uid)]
    if cfg.cg_max_services:
        svcs = svcs[: cfg.cg_max_services]
    svcs.sort(key=lambda s: (lcns.get(s.uid) is None, lcns.get(s.uid) or 0, (s.name or "").lower()))
    with ThreadPoolExecutor(max_workers=cfg.workers) as ex:
        result = list(ex.map(lambda s: collect_service(client, doc, s, lcns.get(s.uid), windows,
                                                       range_start, range_end, cfg.cg_inclusive), svcs))
    return doc, result, range_start, range_end


# ------------------------------------------------------------------ issues
@dataclass
class Issue:
    kind: str                  # gap | small gap | overlap | no data at start | no data at end | no data
    start: datetime
    end: datetime
    minutes: float
    before: Entry | None       # programme before the gap / the programme overlapped
    after: Entry | None        # programme after the gap / the overlapping programme
    row: int                   # index into ServiceEpg.rows (for the link into the EPG sheet)


def issues_of(se: ServiceEpg, gap_min: float) -> list[Issue]:
    """Every gap and overlap of a service in chronological order, with its neighbours."""
    out: list[Issue] = []
    rows = se.rows
    if not se.entries:
        if rows:
            g = rows[0]
            out.append(Issue("no data", g.start, g.end, g.minutes, None, None, 0))
        return out
    last: Entry | None = None          # entry with the latest end so far
    for i, r in enumerate(rows):
        if isinstance(r, Gap):
            nxt = next((x for x in rows[i + 1:] if isinstance(x, Entry)), None)
            if last is None:
                kind = "no data at start"
            elif nxt is None:
                kind = "no data at end"
            else:
                kind = "gap" if r.minutes > gap_min else "small gap"
            out.append(Issue(kind, r.start, r.end, r.minutes, last, nxt, i))
            continue
        if r.status == "overlap" and last is not None:
            out.append(Issue("overlap", r.start, min(last.end, r.end), r.overlap_min, last, r, i))
        if last is None or r.end > last.end:
            last = r
    return out


# ------------------------------------------------------------------ workbook
COLUMNS = [("Date", 16), ("Start", 8), ("End", 8), ("Duration (min)", 9), ("Title", 46),
           ("Synopsis", 9), ("Image", 9), ("Status", 22), ("CRID", 44)]


def write_workbook(path: Path, doc: ServiceListDoc, result: list[ServiceEpg], range_start: datetime,
                   range_end: datetime, cfg: Config) -> Path:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.hyperlink import Hyperlink

    tz = range_start.tzinfo
    gap_min = cfg.cg_max_gap_minutes

    def fill(c):
        return PatternFill("solid", start_color=c, end_color=c)

    st = {
        "block": (Font(bold=True, color="FFFFFF", size=12), fill("1F3864")),
        "sub": (Font(italic=True, color="404040"), fill("D9E1F2")),
        "head": (Font(bold=True), fill("BFBFBF")),
        "gap": (Font(bold=True, color="9C0006"), fill("FFC7CE")),
        "overlap": (Font(bold=True, color="833C0B"), fill("F8CBAD")),
        "no": (Font(color="9C0006"), fill("FFC7CE")),
        "na": (Font(color="7F7F7F", italic=True), None),
        "err": (Font(color="9C0006"), None),
    }

    wb = Workbook(write_only=True)
    ov = wb.create_sheet("Overview")
    isx = wb.create_sheet("Issues")

    def page_setup(sheet):  # print: landscape, all columns on one page width
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = "9"  # A4
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0

    page_setup(ov)
    page_setup(isx)

    def cell(sheet, value, style=None, fmt=None, link=None, wrap=False):
        c = WriteOnlyCell(sheet, value=value)
        if style:
            font, f = st[style]
            c.font = font
            if f is not None:
                c.fill = f
        if fmt:
            c.number_format = fmt
        if link:  # (cell reference, internal target) – a jump within the workbook
            c.hyperlink = Hyperlink(ref=link[0], location=link[1])
            c.font = Font(color="0563C1", underline="single")
        if wrap:
            c.alignment = Alignment(wrap_text=True, vertical="top")
        return c

    def local(dt: datetime) -> datetime:
        return dt.astimezone(tz).replace(tzinfo=None)

    def banner(sheet, text, style, width):  # styled across the full width, so the text stays readable
        return [cell(sheet, text, style)] + [cell(sheet, None, style) for _ in range(width - 1)]

    # One sheet per service. Names: "<LCN> <service>", at most 31 characters, unique, no []:*?/\
    names, used = [], set()
    for se in result:
        base = re.sub(r"[\[\]:*?/\\]", "-", f"{se.lcn} {se.name}" if se.lcn is not None else se.name)[:31].strip(" '") or "Service"
        name, k = base, 2
        while name.lower() in used or name.lower() in ("overview", "issues"):
            suffix = f" ({k})"
            name, k = base[:31 - len(suffix)] + suffix, k + 1
        used.add(name.lower())
        names.append(name)

    def ref(name: str, row: int) -> str:
        return "'" + name.replace("'", "''") + f"'!A{row}"

    # first data row in each service sheet: banner, sub line, errors, notes, header
    firsts = [4 + len(se.errors[:5]) + len(se.notes) for se in result]

    # ---------------- overview
    for i, w in enumerate([8, 34, 12, 14, 14, 12, 12, 14, 12, 14, 9, 60], start=1):
        ov.column_dimensions[chr(64 + i)].width = w
    ncol = 12
    ov.append(banner(ov, f"EPG analysis · {doc.name}", "block", ncol))
    ov.append(banner(ov, f"Period {local(range_start):%Y-%m-%d} – {local(range_end) - timedelta(minutes=1):%Y-%m-%d} "
                         f"({cfg.cg_timezone}), requests of {cfg.cg_window_hours} h (A177 6.5.2.1)"
                         f"{' with inclusive=true' if cfg.cg_inclusive else ''} · "
                         f"created {datetime.now(tz):%Y-%m-%d %H:%M} · one sheet per service", "sub", ncol))
    ov.append([cell(ov, "Legend:"), cell(ov, "gap (any length)", "gap"), cell(ov, "overlap", "overlap"),
               cell(ov, "synopsis / image missing", "no")])
    ov.append([])
    heads = ["LCN", "Service", "Entries", "Gaps", "Gap (min)", "Small gaps", "Overlaps", "Coverage",
             "Synopsis", "Preview image", "No PI", "Remarks"]
    ov.append([cell(ov, h, "head") for h in heads])
    ov.freeze_panes = "C6"
    for n, (se, name) in enumerate(zip(result, names)):
        s = se.summary(range_start, range_end, gap_min)
        link = (f"B{6 + n}", ref(name, 1))
        remarks = "; ".join(se.errors[:2]) + (f" (+{len(se.errors) - 2} more)" if len(se.errors) > 2 else "")
        remarks = "; ".join(x for x in [remarks] + se.notes if x)
        ov.append([
            cell(ov, se.lcn), cell(ov, se.name, link=link),
            cell(ov, s["entries"]),
            cell(ov, s["gaps"], "gap" if s["gaps"] else None),
            cell(ov, s["gap_minutes"], "gap" if s["gaps"] else None),
            cell(ov, s["small_gaps"], "gap" if s["small_gaps"] else None),
            cell(ov, s["overlaps"], "overlap" if s["overlaps"] else None),
            cell(ov, s["coverage"], "gap" if se.rows and s["coverage"] < cfg.cg_min_coverage else None, "0.0%"),
            cell(ov, s["synopsis"], "no" if s["synopsis"] is not None and s["synopsis"] < 1 else None, "0%"),
            cell(ov, s["image"], "no" if s["image"] is not None and s["image"] < 1 else None, "0%"),
            cell(ov, s["no_pi"], "no" if s["no_pi"] else None),
            cell(ov, remarks, "err" if se.errors else ("overlap" if se.notes else None)),
        ])

    # ---------------- issues: every gap and overlap as one row, linked to its place in the service sheet
    icols = [("LCN", 6), ("Service", 30), ("Type", 16), ("Date", 16), ("From", 8), ("To", 8), ("Minutes", 9),
             ("Before / overlapped programme", 38), ("Ends", 8), ("After / overlapping programme", 38),
             ("Starts", 8), ("Go to", 7)]
    for i, (_, w) in enumerate(icols, start=1):
        isx.column_dimensions[chr(64 + i)].width = w
    all_issues = [(se, name, first, iss) for se, name, first in zip(result, names, firsts)
                  for iss in issues_of(se, gap_min)]
    counts: dict = {}
    for *_, iss in all_issues:
        counts[iss.kind] = counts.get(iss.kind, 0) + 1
    isx.append(banner(isx, f"Gaps and overlaps · {doc.name}", "block", len(icols)))
    isx.append(banner(isx, ", ".join(f"{n} × {k}" for k, n in sorted(counts.items())) or "no gaps or overlaps",
                      "sub", len(icols)))
    isx.append([cell(isx, "gap = no programme between two entries; small gap ≤ "
                          f"{gap_min} min; no data at start/end = schedule begins later / ends earlier "
                          "than the period; overlap = programme starts before the previous one ends", "na")])
    isx.append([cell(isx, h, "head") for h, _ in icols])
    isx.freeze_panes = "C5"
    if all_issues:
        isx.auto_filter.ref = f"A4:{chr(64 + len(icols))}{4 + len(all_issues)}"
    for n, (se, name, first, iss) in enumerate(all_issues):
        stl = "overlap" if iss.kind == "overlap" else ("err" if iss.kind == "no data" else "gap")
        a, b = local(iss.start), local(iss.end)
        isx.append([
            cell(isx, se.lcn), cell(isx, se.name), cell(isx, iss.kind, stl),
            cell(isx, a, None, "yyyy-mm-dd ddd"), cell(isx, a, None, "hh:mm"), cell(isx, b, None, "hh:mm"),
            cell(isx, round(iss.minutes), stl),
            cell(isx, iss.before.title if iss.before else None),
            cell(isx, local(iss.before.end) if iss.before else None, None, "hh:mm"),
            cell(isx, iss.after.title if iss.after else None),
            cell(isx, local(iss.after.start) if iss.after else None, None, "hh:mm"),
            cell(isx, "→ row", link=(f"L{5 + n}", ref(name, first + iss.row))),
        ])

    # ---------------- one sheet per service; every gap row red, overlaps orange
    for se, name, first in zip(result, names, firsts):
        ws = wb.create_sheet(name)
        page_setup(ws)
        for i, (_, w) in enumerate(COLUMNS, start=1):
            ws.column_dimensions[chr(64 + i)].width = w
        s = se.summary(range_start, range_end, gap_min)
        lcn = f"LCN {se.lcn} · " if se.lcn is not None else ""
        ws.append(banner(ws, f"{lcn}{se.name}", "block", len(COLUMNS)))
        sub = (f"{se.uid} · sid {se.sid or '–'} · {s['entries']} entries, {s['gaps'] + s['small_gaps']} gaps "
               f"({s['gap_minutes']} min), {s['overlaps']} overlaps · {se.endpoint or 'no endpoint'}")
        ws.append(banner(ws, sub, "sub", len(COLUMNS)))
        for err in se.errors[:5]:
            ws.append([cell(ws, "Request failed:" if se.endpoint else "Note:", "err"), None, None, None,
                       cell(ws, err, "err")])
        for note in se.notes:
            ws.append([cell(ws, "Server:", "overlap"), None, None, None, cell(ws, note, "overlap")])
        ws.append([cell(ws, h, "head") for h, _ in COLUMNS])
        ws.freeze_panes = f"A{first}"
        kinds = {i.row: i.kind for i in issues_of(se, gap_min)}
        if not se.rows:
            ws.append([cell(ws, "no entries", "na")])
        for idx, r in enumerate(se.rows):
            a, b = local(r.start), local(r.end)
            if isinstance(r, Gap):
                label = kinds.get(idx, "gap")
                ws.append([cell(ws, a, "gap", "yyyy-mm-dd ddd"), cell(ws, a, "gap", "hh:mm"),
                           cell(ws, b, "gap", "hh:mm"), cell(ws, round(r.minutes), "gap"),
                           cell(ws, f"— {label} —", "gap"), cell(ws, None, "gap"), cell(ws, None, "gap"),
                           cell(ws, f"{label} {r.minutes:.0f} min", "gap"), cell(ws, None, "gap")])
                continue
            ov_style = "overlap" if r.status == "overlap" else None

            def yn(v):
                if v is None:
                    return cell(ws, "no PI", "na")
                return cell(ws, "yes") if v else cell(ws, "no", "no")

            status = f"overlap {r.overlap_min:.0f} min" if r.status == "overlap" else "ok"
            ws.append([cell(ws, a, ov_style, "yyyy-mm-dd ddd"), cell(ws, a, ov_style, "hh:mm"),
                       cell(ws, b, ov_style, "hh:mm"), cell(ws, round((r.end - r.start).total_seconds() / 60), ov_style),
                       cell(ws, r.title, ov_style), yn(r.synopsis), yn(r.image), cell(ws, status, ov_style),
                       cell(ws, r.crid)])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def run_epg(location: str, cfg: Config, out: Path, services: str | None = None) -> tuple[Path, list[ServiceEpg]]:
    doc, result, rs, re_ = collect(location, cfg, services)
    if out.suffix.lower() != ".xlsx":
        out = out / f"dvbi-epg-{datetime.now():%Y%m%d-%H%M}.xlsx"
    return write_workbook(out, doc, result, rs, re_, cfg), result
