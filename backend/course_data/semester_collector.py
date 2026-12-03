
import requests

TERMS_URL = (
    "https://bannerxe.fau.edu/"
    "StudentRegistrationSsb/ssb/classSearch/getTerms"
)


def retrieve_semesters():

    params = {
        "searchTerm": "",
        "offset": 1,
        "max": 10
    }

    response = requests.get(
        TERMS_URL,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    semesters = response.json()

    if not isinstance(semesters, list):
        raise ValueError("Unexpected semester data format.")

    return semesters


if __name__ == "__main__":

    print("Retrieving available FAU semesters...\n")

    try:

        semesters = retrieve_semesters()

        for semester in semesters:

            print(
                semester["code"],
                "-",
                semester["description"]
            )

        print("\nTotal semesters retrieved:", len(semesters))

    except (requests.RequestException, ValueError, KeyError) as error:

        print("Semester retrieval failed:", error)

