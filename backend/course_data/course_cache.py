
import json
from pathlib import Path
from datetime import datetime
from .data_refresh import current_timestamp, needs_refresh
from .course_parser import parse_courses


CACHE_FILE = Path(__file__).parent / "live_course_cache.json"


# Load existing cached information
def load_cache():

    if not CACHE_FILE.exists():
        return {}

    with open(CACHE_FILE, "r", encoding="utf-8") as file:
        return json.load(file)


# Save cached information
def save_cache(cache):

    temporary_file = CACHE_FILE.with_suffix(".tmp")

    with open(temporary_file, "w", encoding="utf-8") as file:
        json.dump(cache, file, indent=4)

    temporary_file.replace(CACHE_FILE)


# Create a unique identifier for each course and semester
def cache_key(term, course_code):
    return f"{term}:{course_code.upper()}"


# Store course information
def store_course(term, course_code, courses, last_updated):

    if not courses:
        raise ValueError("Cannot replace cached data with empty results.")

    for course in courses:
        if (
            course.get("term") != term
            or course.get("course_code") != course_code.upper()
        ):
            raise ValueError("Course or semester does not match.")

    cache = load_cache()

    key = cache_key(term, course_code)

    cache[key] = {
        "term": term,
        "course_code": course_code.upper(),
        "last_updated": last_updated,
        "sections": courses
    }

    save_cache(cache)

    print("Course saved:", key)


# Retrieve cached course information
def get_cached_course(term, course_code):

    cache = load_cache()

    return cache.get(cache_key(term, course_code))


# Check whether a cached course needs refreshing
def course_needs_refresh(term, course_code):

    record = get_cached_course(term, course_code)

    if record is None:
        return True

    if record["last_updated"] is None:
        return True

    last_updated = datetime.fromisoformat(
        record["last_updated"]
    )

    return needs_refresh(last_updated)


# Test the local cache
if __name__ == "__main__":

    with open(
        "banner_test.json", "r", encoding="utf-8-sig"
    ) as file:
        response = json.load(file)

    courses = parse_courses(response)

    print("Testing local course cache:\n")

    # Saved sample data has not been freshly retrieved.
    store_course("202701", "COP4331", courses, None)

    record = get_cached_course("202701", "COP4331")

    print("Course:", record["course_code"])
    print("Semester:", record["term"])
    print("Last updated:", record["last_updated"])
    print("Stored sections:", len(record["sections"]))

    print(
        "Needs refresh:",
        course_needs_refresh("202701", "COP4331")
    )

    print(
        "Missing course needs refresh:",
        course_needs_refresh("202701", "EEL3111")
    )

    assert len(record["sections"]) == 2
    assert course_needs_refresh("202701", "COP4331")
    assert course_needs_refresh("202701", "EEL3111")

    print("\nAll cache tests passed.")


