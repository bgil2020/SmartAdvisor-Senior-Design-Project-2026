import requests

from .banner_collector import (
    create_session,
    build_term_payload,
    BROWSE_URL,
    TERM_URL
)


SUBJECT_URL = (
    "https://bannerxe.fau.edu/StudentRegistrationSsb"
    "/ssb/classSearch/get_subject"
)


def retrieve_subjects(term, search_term=""):

    with create_session() as session:

        # Establish a Banner session
        response = session.get(
            BROWSE_URL,
            timeout=30
        )
        response.raise_for_status()

        # Set the selected semester
        response = session.post(
            TERM_URL,
            data=build_term_payload(term),
            timeout=30
        )
        response.raise_for_status()

        # Retrieve matching subjects
        response = session.get(
            SUBJECT_URL,
            params={
                "searchTerm": search_term.strip(),
                "term": str(term),
                "offset": 1,
                "max": 10
            },
            timeout=30
        )
        response.raise_for_status()

        data = response.json()

        # Validate the response
        if not isinstance(data, list):
            raise ValueError("Invalid subject response.")

        subjects = []
        seen_codes = set()

        for item in data:

            if not isinstance(item, dict):
                raise ValueError("Invalid subject record.")

            code = item.get("code")
            description = item.get("description")

            if not isinstance(code, str) or not code.strip():
                raise ValueError("Missing subject code.")

            if not isinstance(description, str) or not description.strip():
                raise ValueError("Missing subject description.")

            if code not in seen_codes:

                subjects.append({
                    "code": code,
                    "description": description
                })

                seen_codes.add(code)

        return subjects


if __name__ == "__main__":

    try:

        subjects = retrieve_subjects(
            "202701",
            "computer"
        )

        print("\nMatching subjects:")
        print("Subjects retrieved:", len(subjects))

        for subject in subjects:
            print(
                subject["code"],
                "-",
                subject["description"]
            )

    except (requests.RequestException, ValueError) as error:

        print("Subject retrieval failed:", error)