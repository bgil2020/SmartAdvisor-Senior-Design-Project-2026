# Automatic syllabus discovery

SmartAdvisor can optionally resolve a selected course, term, and section through
FAU's rendered public Simple Syllabus library when no tracked exact mapping is
available. This is an opt-in extension of the existing headed-browser acquisition
path, not an unrestricted crawler.

## Runtime contract

Enable both source acquisition and discovery:

```text
SYLLABUS_ACQUISITION_ENABLED=true
SYLLABUS_AUTO_DISCOVERY_ENABLED=true
ACQUISITION_BROWSER_MODE=headed
```

Optional bounds are `SYLLABUS_DISCOVERY_TIMEOUT_SECONDS` (default 20),
`SYLLABUS_DISCOVERY_MAX_RESPONSES` (default 60), and
`SYLLABUS_DISCOVERY_MAX_RENDERED_HTML_BYTES` (default 2 MiB). Existing
`ACQUISITION_TEST_SYLLABUS_BUDGET` accounting is claimed before discovery; one
token covers the library search and selected document acquisition together.

The public library search includes Current, Future, and Historic term groups,
filters by subject and course number when available, and scans rendered result
links under the shared discovery deadline. A verified course/semester/section
match takes precedence regardless of its position. Only after accounting for a
complete result list may the resolver use a same-course reference. It prefers
an earlier offering of the same section, then another section of the requested
term, then another earlier section. Instructor matches in visible link text and
recency break ties. Later semesters and similar titles with different course
codes are ineligible.

A reference answer identifies the actual source semester and section before
the answer. Document validation, signing, retrieval and citations use that
offering's identity. A reference is never cached as an exact selection.
Timeouts, incomplete pagination, access errors and validation failures stop
lookup. No private endpoints or synthesized document IDs are used.

## Existing tracked mappings

Tracked mappings remain preferred and avoid a discovery navigation:

- CAP4773 / 202608 / 001 / `fjhz2vvga`
- COP4331 / 202608 / 002 / `sb4d8l8wb`
- EEL3111 / 202608 / 001 / `a4bh2nqsq`
- MAP3305 / 202608 / 003 / `3z3jnww7o` (exact document verified locally; hosted direct acquisition pending)

Automatic discovery is verified offline with rendered synthetic library results.
A bounded live validation is still required before enabling it in a hosted demo.

## Verifying discovery and measuring chat

- Run `python -m pytest -q tests/test_syllabus_discovery.py tests/test_syllabus_collector.py tests/test_course_content_routing.py tests/test_session_evidence.py` offline. The search-driver fixture supplies unrelated links first and an exact link later. The route and cache fixtures verify source routing, progress events, evidence reuse, and zero extra acquisition on a cache hit.
- Start FastAPI on localhost port 8000 and run `npm run dev` in `frontend/`. In DevTools Console enable **Verbose** and filter for **SmartAdvisor**. The development UI logs an opaque request ID, stage, outcome, and elapsed milliseconds. In Network, the `POST /conversation/stream` response carries progress events even with a production frontend build. Inspect individual diagnostic fields rather than copying the full response, which may contain signed evidence.
- For a supervised live discovery check, first confirm the exact course, term, and section are listed in the public library under anonymous access. Use an unmapped exact section so the test exercises discovery. CAP 4773 section 001 is a mapped control. MAP 3305 section 003 is a mapped control for direct document acquisition, not automatic discovery. Submit a syllabus-specific question for the selected section. Keep the syllabus budget at one and use `RAG_GENERATION_MODE=fallback` to isolate discovery. Success requires an exact selected result, acquisition status `acquired`, and a scoped citation. A warm follow-up should report zero additional acquisition. If the search cannot confirm results, that is inconclusive about whether the syllabus exists.
- `SOURCE_PREFETCH_ENABLED=true` enables prefetch 850 ms after adding or swapping to a section with a tracked public mapping or an enabled Banner lookup and an eight-record, five-minute, process-local cache. Leave it off when isolating a discovery run. It uses the same acquisition budgets as foreground chat and shares work for the same source. Prefetch does not call the model or search the library.

Measure cold and warm requests with the same question and scope. Compare
`library_search`, `syllabus_fetch`, `retrieval`, `generation`, and `complete`
event timestamps. Include queue time and client-observed time separately.


## Exact Banner section lookup

`SYLLABUS_BANNER_LOOKUP_ENABLED=true` enables a separate resolver for an
unmapped syllabus requested with one exact planner selection and CRN.
It uses a fresh anonymous Banner session and the public Syllabus tab,
validates the returned term, CRN, course and section, and follows the
approved FAU handoff with the normal document browser. The final document
must pass the ordinary parser, provenance and citation checks. The lookup
shares the existing syllabus acquisition budget. A failed Banner lookup
does not automatically retry via the library. Tracked mappings keep
precedence. Prefetch may also use Banner when the section has a CRN and both flags are enabled.
