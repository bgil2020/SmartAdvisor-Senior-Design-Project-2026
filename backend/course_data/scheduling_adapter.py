import pandas as pd

from .semester_service import get_semester_courses


DAY_MAP = {
    "Monday": "M",
    "Tuesday": "T",
    "Wednesday": "W",
    "Thursday": "R",
    "Friday": "F",
    "Saturday": "S",
    "Sunday": "U",
}


COLUMNS = [
    "ENRL STAT",
    "TERM",
    "CRN",
    "COURSE",
    "SECT",
    "TITLE",
    "CAMPUS",
    "DAYS",
    "BEG TIME",
    "END TIME",
    "ENRL REMN",
    "INSTRUCTOR",
    "METHOD",
    "MEETINGS",
    "TIMING LIMITATION",
]


def convert_section(section):
    meetings = section.get("meetings") or []

    days = ""
    start_time = ""
    end_time = ""
    limitation = ""

    if len(meetings) == 1:
        meeting = meetings[0]

        days = "".join(
            DAY_MAP[day]
            for day in meeting.get("days", [])
            if day in DAY_MAP
        )

        start_time = meeting.get("display_start_time") or ""
        end_time = meeting.get("display_end_time") or ""

        if not days or not start_time or not end_time:
            limitation = "Meeting timing is unverified."

    elif len(meetings) > 1:
        limitation = "Multiple meeting records require evaluation."

    else:
        limitation = "No meeting records available."

    seats = section.get("available_seats")

    return {
        "ENRL STAT": "",
        "TERM": int(section["term"]),
        "CRN": str(section["crn"]),
        "COURSE": section["course_code"],
        "SECT": str(section["section"]),
        "TITLE": section.get("course_title") or "",
        "CAMPUS": section.get("campus") or "",
        "DAYS": days,
        "BEG TIME": start_time,
        "END TIME": end_time,
        "ENRL REMN": int(seats) if seats is not None else 0,
       "INSTRUCTOR": "; ".join(section.get("instructors") or []),
        "METHOD": section.get("delivery") or "",
        "MEETINGS": meetings,
        "TIMING LIMITATION": limitation,
    }


def build_scheduling_dataframe(results):
    rows = []

    for course_code, result in results.items():

        if result.get("stale") is not False:
            raise ValueError(
                f"Current data unavailable for {course_code}."
            )

        for section in result["sections"]:
            rows.append(convert_section(section))

    return pd.DataFrame(rows, columns=COLUMNS)


def get_live_scheduling_catalog(term, course_codes):
    course_codes = list(dict.fromkeys(
        code.strip().upper() for code in course_codes
    ))

    if not course_codes:
        raise ValueError("No course codes provided.")

    results = get_semester_courses(
        str(term),
        course_codes
    )

    missing = [
        code for code in course_codes
        if code not in results
    ]

    if missing:
        raise ValueError(
            "Course retrieval incomplete: "
            + ", ".join(missing)
        )

    return build_scheduling_dataframe(results)