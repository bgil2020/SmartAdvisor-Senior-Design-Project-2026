from .section_retriever import (
    get_section_by_crn,
    get_sections_for_course,
)

from .overlap_detector import get_conflict_details

from .meeting_time_normalizer import (
    get_schedule_status,
    SCHEDULE_STATUS_UNKNOWN,
)


def section_is_open(section):
    try:
        return int(section["ENRL REMN"]) > 0
    except (TypeError, ValueError, KeyError):
        return False


def section_is_online(section):
    method = str(section.get("METHOD", "")).strip().lower()
    campus = str(section.get("CAMPUS", "")).strip().lower()

    online_words = (
        "online",
        "fully online",
        "distance learning",
        "remote",
        "web",
    )

    return any(
        word in method or word in campus
        for word in online_words
    )


def has_verified_timing(section):
    limitation = section.get("TIMING LIMITATION") or ""

    if limitation:
        return False

    return get_schedule_status(section) != SCHEDULE_STATUS_UNKNOWN


def find_alternative_sections(
    courses,
    conflicted_crn,
    selected_crns,
    max_results=3,
):
    conflicted_crn = str(conflicted_crn).strip()

    conflicted_section = get_section_by_crn(
        courses,
        conflicted_crn,
    )

    if conflicted_section is None:
        raise ValueError(
            f"CRN {conflicted_crn} was not found."
        )

    course_id = conflicted_section["COURSE"]
    term = conflicted_section["TERM"]

    other_selected = []
    selected_ids = set()

    for crn in selected_crns:
        crn = str(crn).strip()

        if crn == conflicted_crn or crn in selected_ids:
            continue

        section = get_section_by_crn(courses, crn)

        if section is None:
            raise ValueError(
                f"Selected CRN {crn} was not found. "
                "The complete schedule cannot be evaluated."
            )

        if str(section["TERM"]) != str(term):
            raise ValueError(
                f"Selected CRN {crn} belongs to a different semester."
            )

        if not has_verified_timing(section):
            raise ValueError(
                f"Meeting times for selected CRN {crn} "
                "are unverified. The complete schedule "
                "cannot be evaluated."
            )

        other_selected.append(section)
        selected_ids.add(crn)

    candidates = get_sections_for_course(
        courses,
        course_id=course_id,
        term=term,
    )

    alternatives = []

    for _, candidate in candidates.iterrows():
        candidate_crn = str(candidate["CRN"]).strip()

        if candidate_crn == conflicted_crn:
            continue

        if candidate_crn in selected_ids:
            continue

        if not section_is_open(candidate):
            continue

        if not has_verified_timing(candidate):
            continue

        verified_no_conflict = True

        for selected in other_selected:
            details = get_conflict_details(
                candidate,
                selected,
            )

            if details.get("conflict") != "No":
                verified_no_conflict = False
                break

        if verified_no_conflict:
            alternatives.append(candidate)

    alternatives.sort(
        key=lambda row: int(row["ENRL REMN"]),
        reverse=True,
    )

    return alternatives[:max_results]