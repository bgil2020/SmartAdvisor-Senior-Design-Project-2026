
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
import pandas as pd
import os
from pathlib import Path
from dotenv import load_dotenv
from .course_data.banner_collector import SearchTooBroad, retrieve_courses
from .course_data.course_parser import parse_courses
from .course_data.scheduling_adapter import convert_section, get_live_scheduling_catalog
from requests import RequestException
from .course_data.semester_collector import retrieve_semesters
from .course_data.subject_collector import retrieve_subjects

# Load local environment variables from .env if present
load_dotenv()
SERVE_FRONTEND = os.getenv("SMARTADVISOR_SERVE_FRONTEND", "false").strip().casefold() == "true"

from .alternative_section_search import find_alternative_sections
from .compatibility_router import router as compatibility_router
from .conversational_router import banner_syllabus_available, router as conversational_router
from .logging_config import get_api_logger
from .dars_router import router as dars_router
from .information_sources import approved_information_sources
from .source_cache import prefetch_enabled

app = FastAPI(
    title="SmartAdvisor API",
    description="Backend API for retrieving FAU course and section data.",
    version="1.0.0",
)
app.include_router(dars_router)

api_logger = get_api_logger()


def configured_cors_origins(raw_origins: str | None = None) -> list[str]:
    """Return the exact configured browser origins, ignoring blank entries."""
    value = raw_origins if raw_origins is not None else os.getenv(
        "SMARTADVISOR_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000",
    )
    return [origin.strip() for origin in value.split(",") if origin.strip()]


class ApiLoggingMiddleware:
    """Pure ASGI request logging without buffering response bodies."""

    def __init__(self, app, logger):
        self.app = app
        self.logger = logger

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        status_code = 500

        async def send_with_status(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        except Exception:
            self._write(scope, 500, "api_error", "UNHANDLED_EXCEPTION")
            raise
        else:
            category = "SERVER_ERROR" if status_code >= 500 else "CLIENT_ERROR" if status_code >= 400 else None
            self._write(scope, status_code, "api_request", category)

    def _write(self, scope, status_code, event, category):
        route = scope.get("route")
        self.logger.info(
            "API request completed",
            extra={
                "event": event,
                "method": scope.get("method"),
                "endpoint": getattr(route, "path", "unmatched_route"),
                "status_code": status_code,
                "error_category": category,
            },
        )


app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.add_middleware(ApiLoggingMiddleware, logger=api_logger)

app.include_router(compatibility_router)
app.include_router(conversational_router)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"


def find_dataset():
    if not DATA_DIR.exists():
        raise RuntimeError(
            f"Data folder was not found: {DATA_DIR}"
        )

    files = list(DATA_DIR.glob("*.xlsx"))
    files += list(DATA_DIR.glob("*.xls"))
    files += list(DATA_DIR.glob("*.csv"))

    if not files:
        raise RuntimeError(
            "No Excel or CSV course dataset was found inside the data folder."
        )

    return files[0]


def load_courses():
    file_path = find_dataset()

    if file_path.suffix.lower() == ".csv":
        dataframe = pd.read_csv(file_path)
    else:
        dataframe = pd.read_excel(file_path)

    dataframe.columns = [
        str(column).strip()
        for column in dataframe.columns
    ]

    return dataframe


courses = load_courses()

DEFAULT_CONVERSATION_REQUEST_TIMEOUT_SECONDS = 75
MIN_CONVERSATION_REQUEST_TIMEOUT_SECONDS = 30
MAX_CONVERSATION_REQUEST_TIMEOUT_SECONDS = 120


def conversation_request_timeout_seconds(raw_value: str | None = None) -> int:
    """Return a bounded, non-secret browser request deadline."""
    configured = raw_value if raw_value is not None else os.getenv("CONVERSATION_REQUEST_TIMEOUT_SECONDS")
    try:
        seconds = int(configured) if configured is not None else DEFAULT_CONVERSATION_REQUEST_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        seconds = DEFAULT_CONVERSATION_REQUEST_TIMEOUT_SECONDS
    return max(MIN_CONVERSATION_REQUEST_TIMEOUT_SECONDS, min(seconds, MAX_CONVERSATION_REQUEST_TIMEOUT_SECONDS))


def health_payload(records_loaded: int) -> dict[str, str | int]:
    return {
        "application": "SmartAdvisor",
        "message": "SmartAdvisor API is running.",
        "records_loaded": records_loaded,
    }


def register_health_routes(
    target_app: FastAPI,
    *,
    serve_frontend: bool,
    records_loaded: int,
) -> None:
    """Register stable health routes without shadowing the container SPA."""

    def health():
        return health_payload(records_loaded)

    target_app.add_api_route("/health", health, methods=["GET"])
    if not serve_frontend:
        target_app.add_api_route("/", health, methods=["GET"])


register_health_routes(
    app,
    serve_frontend=SERVE_FRONTEND,
    records_loaded=len(courses),
)


@app.get("/runtime-config")
def get_runtime_config():
    """Expose bounded public UI settings; never return credentials or feature secrets."""
    return {
        "conversation_request_timeout_ms": conversation_request_timeout_seconds() * 1000,
        "source_prefetch_enabled": prefetch_enabled(),
        "banner_syllabus_available": banner_syllabus_available(),
    }


def clean_value(value):
    if pd.isna(value):
        return None

    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass

    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass

    return value


def dataframe_to_records(dataframe):
    records = []

    for _, row in dataframe.iterrows():
        record = {}

        for column in dataframe.columns:
            record[column] = clean_value(row[column])

        records.append(record)

    return records


def get_column(*possible_names):
    column_map = {
        str(column).strip().upper(): column
        for column in courses.columns
    }

    for name in possible_names:
        normalized_name = name.strip().upper()

        if normalized_name in column_map:
            return column_map[normalized_name]

    return None


def require_column(*possible_names):
    column = get_column(*possible_names)

    if column is None:
        raise HTTPException(
            status_code=500,
            detail=(
                "Required dataset column was not found. "
                f"Expected one of: {possible_names}"
            ),
        )

    return column


def text_filter(dataframe, column, value):
    return dataframe[
        dataframe[column]
        .fillna("")
        .astype(str)
        .str.strip()
        .str.casefold()
        == value.strip().casefold()
    ]

@app.get("/semesters")
def get_semesters():
    try:
        semesters = retrieve_semesters()

        return {
            "count": len(semesters),
            "semesters": semesters,
        }

    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail="Semester information is currently unavailable.",
        ) from error
@app.get("/subjects")
def get_subjects(
    term: str,
    search: str = Query(..., min_length=2, max_length=50)
):
    try:
        subjects = retrieve_subjects(term, search)

        return {
            "term": term,
            "search": search,
            "count": len(subjects),
            "subjects": subjects
        }

    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail="Current subject information is unavailable."
        ) from error
@app.get("/courses")
def get_courses(
    term: str | None = Query(default=None),
    department: str | None = Query(default=None),
    modality: str | None = Query(default=None),
):
    results = courses.copy()

    if term:
        term_column = require_column("TERM")

        results = text_filter(
            results,
            term_column,
            term,
        )

    if department:
        course_column = require_column(
            "COURSE",
            "COURSE ID",
        )

        department = department.strip().upper()

        results = results[
            results[course_column]
            .fillna("")
            .astype(str)
            .str.strip()
            .str.upper()
            .str.startswith(department)
        ]

    if modality:
        method_column = get_column(
            "METHOD",
            "INSTRUCTION METHOD",
            "INSTRUCTIONAL METHOD",
            "MODALITY",
        )

        campus_column = get_column("CAMPUS")

        if method_column is None and campus_column is None:
            raise HTTPException(
                status_code=500,
                detail="The dataset does not contain a method/modality column.",
            )

        modality_text = modality.strip()

        method_match = pd.Series(
            False,
            index=results.index,
        )

        campus_match = pd.Series(
            False,
            index=results.index,
        )

        if method_column is not None:
            method_match = (
                results[method_column]
                .fillna("")
                .astype(str)
                .str.contains(
                    modality_text,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        if campus_column is not None:
            campus_match = (
                results[campus_column]
                .fillna("")
                .astype(str)
                .str.contains(
                    modality_text,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        results = results[
            method_match | campus_match
        ]

    records = dataframe_to_records(results)
    information_sources = approved_information_sources()
    enabled_source_categories: set[str] = set()
    if os.getenv("CATALOG_ACQUISITION_ENABLED", "false").casefold() == "true":
        enabled_source_categories.add("course_description")
    if os.getenv("SYLLABUS_ACQUISITION_ENABLED", "false").casefold() == "true":
        enabled_source_categories.add("syllabus")
    automatic_syllabus_discovery = (
        "syllabus" in enabled_source_categories
        and os.getenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "false").casefold() == "true"
    )
    for record in records:
        code = str(record.get("COURSE", "")).replace(" ", "").upper()
        mappings = information_sources.get(code, ())
        record["INFORMATION_SOURCE_MAPPINGS"] = list(mappings)
        available = [category for category in mappings if category in enabled_source_categories]
        if automatic_syllabus_discovery and "syllabus" not in available:
            available.append("syllabus")
        record["INFORMATION_SOURCES"] = available
        record["INFORMATION_SOURCE_DISCOVERY"] = ["syllabus"] if automatic_syllabus_discovery else []

    return {
        "count": len(records),
        "filters": {
            "term": term,
            "department": department,
            "modality": modality,
        },
        "courses": records,
    }


@app.get("/sections/search")
def search_sections(
    term: str = Query(pattern=r"^[0-9]{6}$"),
    subject: str = Query(pattern=r"^[A-Za-z]{3}$"),
    course_number: str | None = Query(default=None, pattern=r"^[0-9]{4}[A-Za-z]?$"),
    campus: str = Query(default="", max_length=80),
    instructor: str = Query(default="", max_length=80),
    keyword: str = Query(default="", max_length=120),
    modality: str = Query(default="", max_length=80),
    open_only: bool = False,
):
    """Search all bounded Banner pages for a subject, then apply section filters."""
    subject = subject.upper()
    number = (course_number or "").upper()
    try:
        sections = parse_courses(retrieve_courses(term, subject, number, max_sections=300))
    except SearchTooBroad as error:
        raise HTTPException(status_code=422, detail="Too many sections for this subject. Add a course number and search again.") from error
    except (RequestException, ValueError, KeyError, TypeError) as error:
        raise HTTPException(status_code=503, detail="Current section information is unavailable.") from error

    filters = {"campus": campus.strip().casefold(), "delivery": modality.strip().casefold()}
    instructor_words = instructor.casefold().split()
    keyword_words = keyword.casefold().split()
    records = []
    for section in sections:
        code = str(section.get("course_code") or "").replace(" ", "").upper()
        if str(section.get("term")) != term or not code.startswith(subject) or (number and code != subject + number):
            continue
        if any(value not in (section.get(field) or "").casefold() for field, value in filters.items()):
            continue
        names = " ".join(section["instructors"]).casefold()
        if not all(word in names for word in instructor_words):
            continue
        searchable = f"{code} {section['course_title']}".casefold()
        if not all(word in searchable for word in keyword_words):
            continue
        if open_only and not (section["available_seats"] or 0) > 0:
            continue
        records.append(convert_section(section))
    return {"count": len(records), "sections": records}


@app.get("/sections")
def get_sections(
    course: str | None = Query(default=None),
    crn: str | None = Query(default=None),
    term: str | None = Query(default=None),
    modality: str | None = Query(default=None),
):
    if course and term:
        try:
            course = "".join(course.split()).upper()

            results = get_live_scheduling_catalog(
                term,
                [course],
            )

            results = results.drop(
                columns=["MEETINGS"],
                errors="ignore",
            )

        except Exception as error:
            raise HTTPException(
                status_code=503,
                detail="Current course information is unavailable.",
            ) from error

    elif term:
        raise HTTPException(
            status_code=400,
            detail="A course code is required for dynamic section retrieval.",
        )

    else:
        results = courses.copy()
    if course and not term:
        wanted = "".join(course.split()).upper()
        results = results[results["COURSE"].fillna("").astype(str).str.replace(r"\s+", "", regex=True).str.upper() == wanted]
    if crn:
        crn_column = require_column("CRN")

        results = results[
            results[crn_column]
            .fillna("")
            .astype(str)
            .str.replace(".0", "", regex=False)
            .str.strip()
            == str(crn).strip()
        ]

    if term:
        term_column = require_column("TERM")

        results = text_filter(
            results,
            term_column,
            term,
        )

    if modality:
        method_column = get_column(
            "METHOD",
            "INSTRUCTION METHOD",
            "INSTRUCTIONAL METHOD",
            "MODALITY",
        )

        campus_column = get_column("CAMPUS")

        if method_column is None and campus_column is None:
            raise HTTPException(
                status_code=500,
                detail="The dataset does not contain a method/modality column.",
            )

        modality_text = modality.strip()

        method_match = pd.Series(
            False,
            index=results.index,
        )

        campus_match = pd.Series(
            False,
            index=results.index,
        )

        if method_column is not None:
            method_match = (
                results[method_column]
                .fillna("")
                .astype(str)
                .str.contains(
                    modality_text,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        if campus_column is not None:
            campus_match = (
                results[campus_column]
                .fillna("")
                .astype(str)
                .str.contains(
                    modality_text,
                    case=False,
                    na=False,
                    regex=False,
                )
            )

        results = results[
            method_match | campus_match
        ]

    records = dataframe_to_records(results)

    return {
        "count": len(records),
        "filters": {
            "course": course,
            "crn": crn,
            "term": term,
            "modality": modality,
        },
        "sections": records,
    }


@app.get("/alternatives")
def get_alternatives(
    crn: str = Query(..., pattern=r"^[0-9]+$"),
    selected_crns: str | None = Query(default=None),
    term: str | None = Query(default=None, pattern=r"^[0-9]{6}$"),
    course_codes: str | None = Query(default=None),
):
    selected = [value.strip() for value in (selected_crns or "").split(",") if value.strip()]
    if (term is None) != (course_codes is None):
        raise HTTPException(status_code=400, detail="Provide both term and course codes for current section data.")

    catalog = courses
    if term is not None:
        requested_courses = list(dict.fromkeys(
            "".join(code.split()).upper()
            for code in (course_codes or "").split(",")
            if code.strip()
        ))
        if not requested_courses:
            raise HTTPException(status_code=400, detail="Course codes are required.")
        try:
            catalog = get_live_scheduling_catalog(term, requested_courses)
        except Exception as error:
            raise HTTPException(
                status_code=503,
                detail="Current course information is unavailable.",
            ) from error

    try:
        alternatives = find_alternative_sections(
            catalog,
            conflicted_crn=crn,
            selected_crns=selected,
            max_results=3,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=404 if term is None else 422,
            detail=str(error),
        ) from error

    records = []

    for section in alternatives:
        record = {}

        for column in catalog.columns:
            if column == "MEETINGS":
                continue

            record[column] = clean_value(
                section[column]
            )

        records.append(record)

    if not records:
        return {
            "requested_crn": crn,
            "term": term,
            "count": 0,
            "alternatives": [],
            "message": (
                "No verified non-conflicting open alternatives "
                "were found. Sections with unverified meeting "
                "times are excluded."
            ),
        }

    return {
        "requested_crn": crn,
        "term": term,
        "count": len(records),
        "alternatives": records,
        "message": "Verified non-conflicting alternatives found.",
    }


# The container copies the Vite build here. Mounting last preserves all API
# route precedence while making the reviewed artifact a single-origin app.
FRONTEND_DIST = BASE_DIR / "frontend" / "dist"


class SpaStaticFiles(StaticFiles):
    """Serve index.html for extensionless client routes after API routing."""

    client_routes = {"forms", "chatbot"}

    async def get_response(self, path, scope):
        leaf = Path(path).name
        is_client_route = path.strip("/") in self.client_routes
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as error:
            if (
                error.status_code == 404
                and scope.get("method") in {"GET", "HEAD"}
                and is_client_route
            ):
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404 and scope.get("method") in {"GET", "HEAD"} and is_client_route:
            return await super().get_response("index.html", scope)
        return response


if FRONTEND_DIST.exists() and SERVE_FRONTEND:
    app.mount("/", SpaStaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
