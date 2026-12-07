
import requests
from urllib.parse import urlencode
from time import monotonic
from .course_parser import parse_courses
import json


BASE_URL = (
    "https://bannerxe.fau.edu/StudentRegistrationSsb"
    "/ssb/searchResults/searchResults"
)

TERM_URL = (
    "https://bannerxe.fau.edu/StudentRegistrationSsb"
    "/ssb/term/search?mode=search"
)

BROWSE_URL = (
    "https://bannerxe.fau.edu/StudentRegistrationSsb"
    "/ssb/classSearch/classSearch"
)

PAGE_SIZE = 10


def create_session():
    return requests.Session()


def build_term_payload(term):
    return {
        "term": term,
        "studyPath": "",
        "studyPathText": "",
        "startDatepicker": "",
        "endDatepicker": ""
    }


def build_course_url(term, subject, course_number, offset=0):
    params = {
        "txt_subject": subject,
        "txt_courseNumber": course_number,
        "txt_term": term,
        "startDatepicker": "",
        "endDatepicker": "",
        "pageOffset": offset,
        "pageMaxSize": PAGE_SIZE,
        "sortColumn": "subjectDescription",
        "sortDirection": "asc"
    }

    return BASE_URL + "?" + urlencode(params)


# Validate the response before processing it
def validate_response(response):

    if not isinstance(response, dict):
        raise ValueError("Invalid Banner response.")

    if response.get("success") is not True:
        raise ValueError("Banner course retrieval failed.")

    total = response.get("totalCount")

    if type(total) is not int or total < 0:
        raise ValueError("Invalid section count.")

    data = response.get("data")

    if data is None and total == 0:
        return []

    if not isinstance(data, list):
        raise ValueError("Invalid course data.")

    if len(data) > PAGE_SIZE:
        raise ValueError("Unexpected page size.")

    if total > 0 and not data:
        raise ValueError("Incomplete course response.")

    return data


# Collect all pages using a supplied retrieval function
class SearchTooBroad(ValueError):
    """Banner reported more candidates than a filtered request can inspect."""


def collect_all_pages(fetch_page, *, max_sections=None):

    all_sections = []
    seen_sections = set()
    offset = 0
    expected_total = None

    while True:

        response = fetch_page(offset)
        sections = validate_response(response)
        total = response["totalCount"]

        if expected_total is None:
            expected_total = total
            if max_sections is not None and total > max_sections:
                raise SearchTooBroad

        elif total != expected_total:
            raise ValueError(
                "Section count changed during retrieval."
            )

        for section in sections:

            if not isinstance(section, dict):
                raise ValueError("Invalid section record.")

            term = section.get("term")
            crn = section.get("courseReferenceNumber")

            if not term or not crn:
                raise ValueError("Missing section identifier.")

            key = (term, crn)

            if key in seen_sections:
                raise ValueError("Duplicate section detected.")

            seen_sections.add(key)
            all_sections.append(section)

        print(
            "Offset:", offset,
            "| Retrieved:", len(sections),
            "| Total collected:", len(all_sections)
        )

        if len(all_sections) > expected_total:
            raise ValueError("Unexpected number of sections.")

        if len(all_sections) == expected_total:
            break

        if len(sections) != PAGE_SIZE:
            raise ValueError("Incomplete page of results.")

        offset += PAGE_SIZE

    return {
        "success": True,
        "totalCount": expected_total,
        "data": all_sections
    }


# Live retrieval function
# Not enabled until automated access is verified
def retrieve_courses(term, subject, course_number, *, max_sections=None):
    deadline = monotonic() + 25 if max_sections is not None else None

    def timeout():
        if deadline is None:
            return 30
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise requests.Timeout("Section search deadline expired")
        return min(remaining / 2, 8)

    with create_session() as session:

        response = session.get(BROWSE_URL, timeout=timeout())
        response.raise_for_status()

        response = session.post(
            TERM_URL,
            data=build_term_payload(term),
            timeout=timeout()
        )
        response.raise_for_status()

        def fetch_page(offset):

            response = session.get(
                build_course_url(
                    term, subject, course_number, offset
                ),
                timeout=timeout()
            )

            response.raise_for_status()
            return response.json()

        return collect_all_pages(fetch_page, max_sections=max_sections)


# Test pagination without contacting FAU
def test_pagination():

    simulated_sections = [
        {
            "term": "202701",
            "courseReferenceNumber": str(10000 + i)
        }
        for i in range(25)
    ]

    def simulated_fetch(offset):

        return {
            "success": True,
            "totalCount": len(simulated_sections),
            "data": simulated_sections[
                offset:offset + PAGE_SIZE
            ]
        }

    print("\nTesting pagination:")

    result = collect_all_pages(simulated_fetch)

    assert len(result["data"]) == 25

    print("Pagination test passed.")


# Test error handling
def test_error_handling():

    print("\nTesting error handling:")

    try:
        validate_response({
            "success": False,
            "totalCount": 0,
            "data": None
        })

    except ValueError as error:
        print("Error correctly detected:", error)

    else:
        raise AssertionError("Failed response was accepted.")

    empty_result = validate_response({
        "success": True,
        "totalCount": 0,
        "data": None
    })

    assert empty_result == []

    print("Empty response handled correctly.")
    print("Error handling tests passed.")


# Test existing parser using saved Banner data
def test_offline():

    with open(
        "banner_test.json", "r", encoding="utf-8-sig"
    ) as file:

        data = json.load(file)

    validate_response(data)

    courses = parse_courses(data)

    print("\nOffline parser test successful.")
    print("Sections processed:", len(courses))


if __name__ == "__main__":

    test_offline()
    test_pagination()
    test_error_handling()

    print("\nAll offline tests completed successfully.")

