import json
from pathlib import Path
from .storage import validate_record

ACCEPTED_FILE = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "syllabi"
    / "accepted.json"
)


def get_syllabus(course_code, term_id, section, term_name):

    course_code = "".join(course_code.split()).upper()

    with ACCEPTED_FILE.open("r", encoding="utf-8") as file:
        dataset = json.load(file)

    matches = []

    for record in dataset["records"]:
        if (
            record["course_code"] == course_code
            and record["term_scope"]["term_id"] == term_id
            and record["term_scope"]["term_name"] == term_name
            and record["section_scope"]["section"] == section
        ):
            matches.append(record)

    if len(matches) != 1:
        return {
            "status": "unavailable" if not matches else "ambiguous",
            "syllabus": None
        }

    errors = validate_record(matches[0])

    if errors:
        return {
            "status": "invalid",
            "syllabus": None,
            "errors": errors
        }

    return {
        "status": "available",
        "syllabus": matches[0]
    }
