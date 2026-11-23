# dvbi-check

Validation tool for DVB-I service lists according to **DVB A177r6** (ETSI TS 103 770 V1.2.1),
the **DVB-I Book Germany 1.0.1** and the **DTVP DVB-I implementation profile V1.0.1**.
It produces a report as HTML, JSON and CSV.

| Module | Checks |
|---|---|
| `schema` | XSD validation against the A177 standard schema and – for A177r6 – the German profile schema; Content-Type of the delivery |
| `a177` | Semantics according to the standard: unique IDs, tag: URIs, classification scheme values, placement of `RelatedMaterial` (logos, banners, linked applications) per A177 tables 14/15/16/20 and their application locators, regions and postcode overlaps, LCN references, delivery parameters, logos, content guide references |
| `profile` | Completeness according to the Book and DTVP: "M" fields from IT-6, DVB-S direct tuning (IT-13), broadband instance (Book 7.3), DRM via linked application (Book 11.3), content guide proxy (Book 12), LCN plan according to Book 6.6 (blocks, LCN 7/41–49, 50/51, radio block, end channel 3999), pop-up channels (Book 6.9), region depth (Book 10.2); for URL sources also invalid postcode handling (IT-5) and conditional GET (IT-18) |
| `cg` | Content guide endpoints (TV-Anytime): now/next, schedule requests per A177 6.5.2 (3-hour aligned, 6 or 12 hours) covering −7 to +7 days, merged per service; programmes dropped at request boundaries; support of `inclusive=true`; programme info; TVA XSD; mandatory fields according to DTVP IT-6 (tables 41–64); daily coverage, gaps, overlaps; sample of EPG images |
| `ait` | XML AITs of linked applications: reachability, Content-Type `application/vnd.dvb.ait+xml`, structure according to ETSI TS 102 809 (namespace, orgId/appId, application types per A177 5.2.4.1 – `application/vnd.hbbtv.xhtml+xml`, `text/html`, `application/xhtml+xml`, alternatives allowed – and an HbbTV instance for linked apps 1.2 (DTVP IT-3), controlCode, mhpVersion, HTTP transport, applicationLocation), AUTOSTART for linked apps, reachability of the entry page; optional XSD validation with `--ait-xsd` |
| `mpd` | DASH manifests: reachability, response time, Content-Type, MPD structure, DVB-DASH profile (DTVP IT-3), `type="dynamic"` with `availabilityStartTime` and UTCTiming, codecs, DRM, minimum quality for TV according to Book 7.3 (960×540, > 2.5 Mbit/s); HLS playlists for reachability |
| `refval` | *Optional, opt-in.* Runs the [DVB-I reference validator](https://github.com/paulhiggs/dvb-i-tools) via its REST interface (`--refval-url`) and merges its findings (codes `RV-…`) into the report, mapped back to services |
| `images` | Logo endpoints: reachability, Content-Type, default width 320 px, file size, mandatory variants `16x9_colour`, `16x9_colour_light`, `16x9_colour_dark`, transparency, width parameter `?w=` |

## Scope

`dvbi-check` focuses on the German profile (DVB-I Book Germany, DTVP) and on the reachability
and content of the referenced endpoints (content guide, logos, AITs, manifests). It is **not** a
complete port of the [DVB-I reference validator](https://github.com/paulhiggs/dvb-i-tools),
which covers further A177 details (e.g. accessibility attributes, signatures and digests, more
cardinality rules). For a complete standard conformance check, run both tools – or enable the
`refval` module, which calls a running instance of the reference validator and includes its
findings in the same report.

## Installation

Requirement: Python 3.10 or newer (on 3.10 the `tomli` package is installed automatically).

```bash
git clone https://github.com/removogel/DVB-I-Servicelist-Checker-Germany.git
cd DVB-I-Servicelist-Checker-Germany
python -m venv .venv && source .venv/bin/activate
pip install -e .
dvbi-check resources update     # downloads XSD schemas and classification schemes (once)
```

The schemas come from [paulhiggs/dvb-i-tools](https://github.com/paulhiggs/dvb-i-tools)
(BSD-2-Clause). They are pinned to a fixed commit and stored in `~/.cache/dvbi-check`
(configurable via `DVBI_CHECK_HOME`). If GitHub is not reachable, a local clone can be
specified with `--resources-dir`.

## Usage

```bash
# Full check of a service list via URL
# (specify a whitelisted User-Agent if required, Book 11.1)
dvbi-check run https://<service-list-provider>/<path-to-service-list> \
    --user-agent "<whitelisted User-Agent>" --out reports/

# Quick run: only 10 services in the content guide, 2 days back and ahead
dvbi-check run <URL> --cg-max-services 10 --cg-days-past 2 --cg-days-future 2

# Regionalised list
dvbi-check run <URL> --postcode 06217

# Offline against a file (schema, A177, profile)
dvbi-check run servicelist.xml --offline

# Selected modules only
dvbi-check run <URL> --modules cg,images
dvbi-check run <URL> --modules ait,mpd

# Additionally validate XML AITs against the ETSI schema
dvbi-check run <URL> --modules ait --ait-xsd path/to/mis_xmlait.xsd

# Include the DVB-I reference validator (sends the service list to that server!)
dvbi-check run <URL> --refval-url https://<validator-host>:<port>

# With a configuration file
cp dvbi-check.example.toml dvbi-check.toml
dvbi-check run <URL> --config dvbi-check.toml
```

### EPG gap analysis (Excel)

```bash
dvbi-check epg <URL> --out reports/                 # all services
dvbi-check epg <URL> --services "ZDF|Das Erste"      # only matching services (name or UniqueIdentifier)
dvbi-check epg <URL> --cg-days-past 1 --cg-days-future 2 --gap-minutes 2
```

Writes `dvbi-epg-<date>.xlsx` with the same content guide requests as the `cg` module
(A177 6.5.2.1 with `inclusive=true`, merged per service):

- **Overview** – one row per service (ordered by LCN): entries, gaps (> `--gap-minutes`, default 5)
  with total minutes, small gaps, overlaps, coverage, share with synopsis and preview image,
  failed requests. The service name links to its sheet.
- **Issues** – every gap and overlap as one row (filterable): service, type (gap, small gap,
  overlap, no data at start/end of the period, no data at all), date, from, to, minutes, the
  programme before and after (or the two overlapping programmes) and a link to the row in the
  service's sheet.
- **One sheet per service** (named `<LCN> <service>`) with every entry: date, start, end,
  duration, title, synopsis and preview image (yes / no / "no PI" if the ProgramInformation is
  missing), status, CRID. Every gap is inserted as its own **red** row with its type and length,
  overlapping entries are orange, missing synopsis or image red. A "Server:" line notes programmes
  the server left out of the request in which they start, and servers that ignore `inclusive=true`.

Output of `run` in `--out` (default `dvbi-report/`):

- `dvbi-report-<date>.html` – self-contained report: key figures, module status, service
  matrix, EPG coverage per day, tables for logos, AITs and manifests, filterable findings with
  specification references
- `.json` – complete results including statistics per service
- `.csv` – all findings (semicolon-separated, UTF-8 with BOM, opens directly in Excel)

Exit code: `1` if errors were found. With `--fail-on warning` this also applies to warnings,
with `--fail-on never` never. This makes the tool usable in CI pipelines.

## Severity

- **Error**: violation of a "shall"/"M" requirement from A177, the Book or DTVP, or a technical
  defect (endpoint not reachable, schema error).
- **Warning**: violation of a "should", or an anomaly likely to affect receivers.
- **Info**: information, or a deviation from the standard that the German profile explicitly
  permits (e.g. DVB-C triplets with serviceId only, according to IT-12).

With the `de` profile the German profile schema is authoritative. Deviations from the standard
schema that the German profile schema permits (e.g. DVB-C instances without `NetworkID`,
DTVP IT-12) are not listed individually; their number is given in the info `SC30`. Standard schema
errors at places where the German schema fails as well are listed as warnings (`SC10`) next to
the error (`SC20`).

## Conventions and assumptions

- Content guide requests as in the DVB-I reference validator:
  `?sid=…&now_next=true`, `?sid=…&start=<epoch>&end=<epoch>`, `?pid=<crid>`.
  `sid` is `ContentGuideServiceRef`, otherwise `UniqueIdentifier`.
- Schedule requests follow A177 6.5.2.1: `start` and `end` lie on 3-hour boundaries (UTC) and are
  6 or 12 hours apart (`cg_window_hours`, default 12); other requests may be rejected with 400.
  As specified, a response contains the programmes *starting* in the requested period, so a
  programme running over midnight belongs to the period in which it starts. The responses are
  therefore merged per service (duplicates removed) before coverage is evaluated per day in
  `cg_timezone` (default Europe/Berlin). Past days without data are a warning ("should"), today and
  upcoming days an error ("shall").
- Requests carry `inclusive=true` (A177 6.5.2.2, `cg_inclusive`, `--no-cg-inclusive` to switch it
  off), so each response also contains the programme already running at `start` and the merged
  schedule shows whether a service really has all its programmes. Whether a server honours it is
  recorded in the statistics.
- `CG-WIN-BOUNDARY`: a programme that starts within a request must be part of that response, even
  if it ends later (A177 6.5.2.1). With `inclusive=true` honoured, programmes that only appear in the
  next response as "already running" are reported exactly. For servers that ignore `inclusive`, a
  heuristic is used: no response ever contains a programme running past its end and the request
  boundaries fall into gaps.
- Logo variants are requested via `?image_variant=<value>` (A177 5.2.8.2.1). If your image
  server uses a different parameter name, it can be changed via `image_variant_param`.
- The LCN plan is checked against the nationwide reference table (TargetRegion = top-level
  region). Rule `DE-LCN-7MAP` detects cases where LCN 7 does not match the main programme whose
  slot in block 41–49 was left empty.
- ARD, RTL and SAT.1 are recognised for the Book 6.6 rules by configurable regular expressions
  (`pattern_ard`, `pattern_rtl`, `pattern_sat1`).
- The `refval` module POSTs the already loaded list to `<refval_url>/validate_sl_json?results=all`
  (so it also works for lists that are only delivered to whitelisted User-Agents). The list is
  re-serialised with indentation so that the validator's line numbers can be mapped to services.
  With the `de` profile it requests the German variant via the header `X-variants: DE`
  (supported by dvb-i-tools since 2026-10-22). For older validator instances that ignore the
  variant, `refval_relax_de = true` downgrades findings that the German profile explicitly
  permits (DTVP IT-11/IT-12) to info. The module is opt-in because it sends the complete list to
  a third-party server.
- HTTP entry URLs of HbbTV applications in XML AITs are common practice and are deliberately
  not flagged.

## Not checked automatically

- Ordering within blocks by AGF data, genre or alphabet (Book 6.6)
- Pop-up quotas per provider (Book 6.9, requires AGF market shares)
- Correctness of accessibility signalling (Book 15, DTVP IT-16)
- Playability of DASH streams (segments are not fetched) and functionality of HbbTV applications
- XML AITs against the official ETSI schema, unless `mis_xmlait.xsd` is provided via `--ait-xsd`

## Development

Architecture, conventions (finding codes, severities, references) and the procedure for adding
modules are described in [`CLAUDE.md`](CLAUDE.md).

```bash
pip install -e ".[dev]"
python -m pytest            # or: python -m unittest discover -s tests
```

The tests start a local mock server (`tests/mockserver.py`) that serves TV-Anytime responses,
logos, XML AITs and MPDs. The fixture `tests/fixtures/mini_sl.xml` is synthetic and contains
deliberate error cases (e.g. a regional programme listed on LCN 7 and again in block 41–49, and
a wrongly assigned regional programme on LCN 7). Without internet access a local schema
directory can be specified via `DVBI_CHECK_RESOURCES`.

```
src/dvbi_check/
  cli.py            command line
  runner.py         orchestration
  config.py         configuration (defaults < TOML < CLI)
  sl.py             service list access
  httpclient.py     HTTP with cache, retries, timing
  resources.py      XSD / classification schemes (pinned)
  epg.py            EPG gap analysis → Excel (dvbi-check epg)
  checks/           schema, a177, profile_de, contentguide, images, ait, mpd
  report/           HTML (Jinja2), JSON, CSV
```
