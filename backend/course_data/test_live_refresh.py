
from pathlib import Path
from unittest.mock import patch

from .banner_collector import retrieve_courses
from .course_service import get_course_data
from .course_cache import get_cached_course


# Keep actual Banner data separate from simulated data
LIVE_CACHE = Path(__file__).parent / "live_course_cache.json"


def display_result(result):

    print("Source:", result["source"])
    print("Stale:", result["stale"])
    print("Total sections:", len(result["sections"]))

    for course in result["sections"]:

        print("\nCourse:", course["course_code"])
        print("Semester:", course["semester"])
        print("Section:", course["section"])
        print("Delivery:", course["delivery"])
        print("Available seats:", course["available_seats"])


if __name__ == "__main__":

    with patch("backend.course_data.course_cache.CACHE_FILE", LIVE_CACHE):

        print("First course request:\n")

        result = get_course_data(
            "202701",
            "COP",
            "4331",
            retrieve_courses
        )

        display_result(result)

        if result["stale"] or not result["sections"]:

            print("\nLive retrieval was unsuccessful.")
            print("Stopping the test.")

        else:

            print("\nSecond course request:\n")

            second_result = get_course_data(
                "202701",
                "COP",
                "4331",
                retrieve_courses
            )

            display_result(second_result)

            assert second_result["source"] == "cache"
            assert second_result["stale"] is False

            record = get_cached_course(
                "202701", "COP4331"
            )

            print("\nLast updated:", record["last_updated"])

            print("\nLive automatic refresh test passed.")

