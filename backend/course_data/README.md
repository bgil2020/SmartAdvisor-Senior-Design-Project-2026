
# SmartAdvisor Dynamic Course Data

## Purpose

Retrieve semester-specific course information from FAU
Banner instead of relying on static semester files.

## Available functionality

- Retrieve available semesters.
- Retrieve course sections for a selected semester.
- Retrieve meeting times, delivery methods and seat availability.
- Refresh cached course information after one hour.
- Preserve previous information if retrieval fails.
- Identify stale or unavailable information.

## Backend integration

Run from the repository root.

Install the required dependency:

    python -m pip install requests

Import the semester retrieval function:

    from backend.course_data.semester_collector import retrieve_semesters

    semesters = retrieve_semesters()

Import the course retrieval function:

    from backend.course_data.semester_service import get_semester_courses

    results = get_semester_courses(
        "202701",
        ["COP4331", "EEL3111"]
    )

202701 represents Spring 2027.

The semester code and course codes should eventually
come from the student's selections in SmartAdvisor.

## Returned information

Each retrieved course contains:

- source: cache, refresh or unavailable
- stale: True or False
- sections: list of course sections

The application must check the stale status before
presenting information as current.

If retrieval fails, further course requests stop.
The application must also check for omitted courses.

## Testing

Run the offline failure tests:

    python -m backend.course_data.test_refresh_failure

Run the interactive semester retrieval demonstration:

    python -m backend.course_data.semester_service

## Data storage

Live course information is stored locally in
live_course_cache.json.

Generated cache files are excluded from GitHub.
Simulated test data is isolated from the live cache.

## Current status

Live Spring 2027 retrieval was successfully tested
before packaging.

Backend imports and offline failure tests passed
after packaging.

Live retrieval after packaging, integration with
SmartAdvisor's existing features, frontend integration
and deployment verification remain pending.

## AI disclosure

Generative AI (ChatGPT) assisted with code generation,
debugging, documentation and implementation.

The student defined the project requirements, directed
development, conducted testing and evaluated results.
