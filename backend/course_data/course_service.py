
import json

from banner_collector import validate_response
from course_parser import parse_courses
from course_cache import (
    get_cached_course,
    store_course,
    course_needs_refresh
)
from data_refresh import current_timestamp


# Decide whether to retrieve updated course information
def get_course_data(term, subject, course_number, fetch_courses):

    course_code = (subject + course_number).upper()

    cached = get_cached_course(term, course_code)

    # Use cached information if it is current
    if cached and not course_needs_refresh(term, course_code):

        print("Using current cached data.")

        return {
            "source": "cache",
            "stale": False,
            "sections": cached["sections"]
        }

    print("Course data needs refreshing.")

    try:

        response = fetch_courses(
            term, subject, course_number
        )

        if response.get("success") is not True:
            raise ValueError("Course retrieval failed.")

        sections = parse_courses(response)

        if not sections:
            raise ValueError("No sections returned.")

        store_course(
            term,
            course_code,
            sections,
            current_timestamp().isoformat()
        )

        print("Course data updated successfully.")

        return {
            "source": "refresh",
            "stale": False,
            "sections": sections
        }

    except Exception as error:

        print("Refresh failed:", error)

        # Preserve existing information if retrieval fails
        if cached:

            print("Using previously stored data.")

            return {
                "source": "cache",
                "stale": True,
                "sections": cached["sections"]
            }

        return {
            "source": "unavailable",
            "stale": True,
            "sections": []
        }


# Simulate successful retrieval using saved Banner data
def simulated_fetch(term, subject, course_number):

    print("Simulating Banner retrieval...")

    with open(
        "banner_test.json", "r", encoding="utf-8-sig"
    ) as file:
        response = json.load(file)

    validate_response(response)

    return response


# Test automatic refresh
if __name__ == "__main__":

    print("Testing automatic refresh system:\n")

    result = get_course_data(
        "202701",
        "COP",
        "4331",
        simulated_fetch
    )

    print("Source:", result["source"])
    print("Sections:", len(result["sections"]))

    print("\nRequesting the same course again:\n")

    result = get_course_data(
        "202701",
        "COP",
        "4331",
        simulated_fetch
    )

    print("Source:", result["source"])
    print("Sections:", len(result["sections"]))

    print("\nAutomatic refresh demonstration completed.")
