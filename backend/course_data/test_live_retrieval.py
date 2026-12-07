
import requests
from .banner_collector import retrieve_courses
from .course_parser import parse_courses


def test_semester(term, semester_name):

    print("\n" + "=" * 50)
    print("Semester:", semester_name)
    print("Term code:", term)
    print("Requested course: COP4331")
    print("=" * 50)

    response = retrieve_courses(term, "COP", "4331")

    courses = parse_courses(response)

    print("Total sections retrieved:", len(courses))

    if not courses:
        print("No sections returned. Availability is unverified.")
        return

    for course in courses:

        if course["term"] != term:
            raise ValueError("Incorrect semester returned.")

        if course["course_code"] != "COP4331":
            raise ValueError("Incorrect course returned.")

        print("\nCourse:", course["course_code"])
        print("Title:", course["course_title"])
        print("Semester:", course["semester"])
        print("Section:", course["section"])
        print("CRN:", course["crn"])
        print("Delivery:", course["delivery"])
        print("Available seats:", course["available_seats"])
        print("Campus:", course["campus"])

        for meeting in course["meetings"]:

            print("Days:", ", ".join(meeting["days"]))
            print("Start time:", meeting["display_start_time"])
            print("End time:", meeting["display_end_time"])

    print("\nSemester verification passed.")


if __name__ == "__main__":

    try:

        test_semester("202608", "Fall 2026")
        test_semester("202701", "Spring 2027")

        print("\nLive retrieval test completed.")

    except (requests.RequestException, ValueError, KeyError) as error:

        print("\nRetrieval failed:", error)
        print("Stopping further requests.")

