
import re
import requests

from pathlib import Path
from unittest.mock import patch

from .semester_collector import retrieve_semesters
from .banner_collector import retrieve_courses
from .course_service import get_course_data


LIVE_CACHE = Path(__file__).parent / "live_course_cache.json"


# Retrieve multiple courses for a selected semester
def get_semester_courses(term, course_codes):

    results = {}

    for course_code in dict.fromkeys(course_codes):

        course_code = course_code.strip().upper()

        match = re.fullmatch(
            r"([A-Z]{3})([0-9]{4}[A-Z]?)",
            course_code
        )

        if not match:

            print("Invalid course code:", course_code)
            continue

        subject, course_number = match.groups()

        print("\nRetrieving:", course_code)

        result = get_course_data(
            term,
            subject,
            course_number,
            retrieve_courses
        )

        results[course_code] = result

        # Stop further requests if retrieval fails
        if result["stale"]:

            print("Retrieval unsuccessful.")
            print("Stopping further course requests.")
            break

    return results


if __name__ == "__main__":

    try:

        semesters = retrieve_semesters()

        print("\nAvailable semesters:\n")

        for semester in semesters:

            print(
                semester["code"],
                "-",
                semester["description"]
            )

        term = input("\nEnter semester code: ").strip()

        selected = next(
            (s for s in semesters if s["code"] == term),
            None
        )

        if selected is None:

            print("Invalid semester code.")

        else:

            print("Selected semester:", selected["description"])

            entered = input(
                "\nEnter course codes separated by commas: "
            )

            course_codes = [
                code.strip().upper()
                for code in entered.split(",")
                if code.strip()
            ]

            if not course_codes or len(course_codes) > 3:

                print("Enter between one and three courses.")

            else:

                with patch(
                    "backend.course_data.course_cache.CACHE_FILE",
                    LIVE_CACHE
                ):

                    results = get_semester_courses(
                        term,
                        course_codes
                    )

                print("\nSEMESTER COURSE RESULTS")
                print("=" * 50)

                for code, result in results.items():

                    print("\nCourse:", code)
                    print("Source:", result["source"])
                    print("Stale:", result["stale"])
                    print("Sections:", len(result["sections"]))

                    for section in result["sections"]:

                        print(
                            "Section:", section["section"],
                            "| Delivery:", section["delivery"],
                            "| Seats:", section["available_seats"]
                        )

                print("\nSemester retrieval completed.")

    except (requests.RequestException, ValueError, KeyError) as error:

        print("Retrieval failed:", error)

