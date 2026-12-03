
from backend.syllabi.storage import validate_record
from playwright.sync_api import sync_playwright
from urllib.parse import urlparse
from test_browser_collector import collect_syllabus
from workload_analysis import analyze_workload

LIBRARY_URL = (
    "https://fau.simplesyllabus.com/en-US/syllabus-library"
)


def select_filter(page, filter_name, value):

    dropdown = page.get_by_role(
        "combobox",
        name=filter_name,
        exact=True
    )

    dropdown.wait_for(
        state="visible",
        timeout=15000
    )

    if not dropdown.is_enabled():
        raise ValueError(
            f"{filter_name} dropdown is disabled."
        )

    dropdown.click(timeout=5000)

    option = page.get_by_role(
        "option",
        name=value,
        exact=True
    )

    option.wait_for(
        state="visible",
        timeout=10000
    )

    option.click(timeout=5000)

    selected = dropdown.inner_text().strip()

    print(f"Selected {filter_name}: {selected}")

    if selected != value:
        raise ValueError(
            f"Could not verify {filter_name} selection."
        )


def discover_syllabus(
    subject,
    course_number,
    section,
    term_name
):

    with sync_playwright() as playwright:

        browser = playwright.chromium.launch(
            headless=False
        )

        try:

            page = browser.new_page()

            response = page.goto(
                LIBRARY_URL,
                wait_until="domcontentloaded",
                timeout=30000
            )

            status = response.status if response else None

            print("HTTP status:", status)

            if status != 200:
                print("Unexpected response. Stopping.")
                return None

            input(
                "\nOpen the Filters menu manually, "
                "then press Enter..."
            )

            select_filter(page, "Subject", subject)

            select_filter(
                page,
                "Course number",
                course_number
            )

            print(
                "\nCourse selected:",
                subject + course_number
            )

            input(
                "\nWait for the results to load, "
                "then press Enter..."
            )

            target_text = (
                f"{term_name} • "
                f"{subject} {course_number} {section}"
            )

            target = page.get_by_text(
                target_text,
                exact=True
            )

            print("\nTARGET SYLLABUS:")
            print(target_text)
            print("Matching results:", target.count())

            if target.count() != 1:
                print("No unique syllabus match.")
                return None

            card = page.locator(
                "app-library-doc-card"
            ).filter(
                has=target
            )

            if card.count() != 1:
                print("No unique syllabus card.")
                return None

            card.hover(timeout=5000)

            view_name = (
                "View published document in Full Page View "
                f"{subject} {course_number} {section}"
            )

            view_link = card.get_by_role(
                "link",
                name=view_name,
                exact=True
            )

            view_link.wait_for(
                state="visible",
                timeout=10000
            )

            if view_link.count() != 1:
                print("No unique View link.")
                return None

            syllabus_url = view_link.get_attribute("href")

            if not syllabus_url:
                print("No syllabus URL found.")
                return None

            parsed_url = urlparse(syllabus_url)

            if (
                parsed_url.scheme != "https"
                or parsed_url.netloc != "fau.simplesyllabus.com"
            ):
                print("Unexpected syllabus domain.")
                return None

            path_parts = parsed_url.path.strip("/").split("/")

            if "doc" not in path_parts:
                print("Invalid document URL.")
                return None

            doc_index = path_parts.index("doc")

            if len(path_parts) <= doc_index + 1:
                print("Missing document ID.")
                return None

            document_id = path_parts[doc_index + 1]

            return {
                "course_code": subject + course_number,
                "section": section,
                "term_name": term_name,
                "document_id": document_id,
                "url": syllabus_url
            }

        finally:
            browser.close()


def test_library_search():

    document = discover_syllabus(
        subject="COP",
        course_number="3530C",
        section="001",
        term_name="Spring 2027 - 1 Full Term"
    )

    if not document:
        print("Syllabus discovery unsuccessful.")
        return

    print("\nDISCOVERED SYLLABUS:")

    for key, value in document.items():
        print(f"{key}: {value}")

    print("\nDiscovery browser session closed.")

    print("\nRetrieving discovered syllabus...")

    syllabus = collect_syllabus(
        course_code=document["course_code"],
        section=document["section"],
        term_id="202701",
        term_name=document["term_name"],
        document_id=document["document_id"],
        url=document["url"]
    )

    if not syllabus:
        print("Syllabus retrieval unsuccessful.")
        return

    validation_errors = validate_record(syllabus)

    if validation_errors:
        print("\nSYLLABUS VALIDATION FAILED:")

        for error in validation_errors:
            print("-", error)

        return

    print("\nSyllabus record validation passed.")

    print("\nACADEMIC SECTIONS:")

    grading_found = False

    for academic_section in syllabus["academic_sections"]:

        print("-", academic_section["heading"])

        if academic_section["heading"] == "Course Evaluation Method":

            grading_found = True

            print("\nGRADING INFORMATION:")
            print(academic_section["text"])

            workload = analyze_workload(
                academic_section["text"]
            )

            print("\nWORKLOAD ANALYSIS:")
            print(workload)

    if not grading_found:
        print("Grading information was not found.")
        return

    print("\nDynamic discovery and retrieval completed.")


if __name__ == "__main__":
    test_library_search()
