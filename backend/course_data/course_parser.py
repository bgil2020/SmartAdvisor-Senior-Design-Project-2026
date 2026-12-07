import json
from html import unescape
from datetime import datetime


def format_time(value):
    if not value:
        return None

    return datetime.strptime(value, "%H%M").strftime(
        "%I:%M %p"
    ).lstrip("0")


def extract_instructors(course):
    instructors = []

    for faculty in course.get("faculty") or []:
        name = unescape(faculty.get("displayName") or "").strip()

        if name and name not in instructors:
            instructors.append(name)

    return instructors


def parse_courses(response):
    records = []

    for course in response.get("data") or []:
        meetings = []

        for meeting in course.get("meetingsFaculty") or []:
            time = meeting.get("meetingTime") or {}

            days = [
                day.capitalize()
                for day in [
                    "monday", "tuesday", "wednesday",
                    "thursday", "friday", "saturday", "sunday"
                ]
                if time.get(day)
            ]

            meetings.append({
                "days": days,
                "start_time": time.get("beginTime"),
                "end_time": time.get("endTime"),
                "display_start_time": format_time(time.get("beginTime")),
                "display_end_time": format_time(time.get("endTime")),
                "start_date": time.get("startDate"),
                "end_date": time.get("endDate")
            })

        records.append({
            "course_code": course.get("subjectCourse"),
            "course_title": unescape(course.get("courseTitle") or ""),
            "term": course.get("term"),
            "semester": course.get("termDesc"),
            "section": course.get("sequenceNumber"),
            "crn": course.get("courseReferenceNumber"),
            "delivery": course.get("instructionalMethodDescription"),
            "credits": course.get("creditHourLow"),
            "available_seats": course.get("seatsAvailable"),
            "campus": course.get("campusDescription"),
            "instructors": extract_instructors(course),
            "meetings": meetings
        })

    return records


if __name__ == "__main__":
    with open("banner_test.json", "r", encoding="utf-8-sig") as file:
        response = json.load(file)

    courses = parse_courses(response)

    print(json.dumps(courses, indent=4))

    with open("parsed_courses.json", "w", encoding="utf-8") as file:
        json.dump(courses, file, indent=4)

    print("\nParsed course data saved successfully.")