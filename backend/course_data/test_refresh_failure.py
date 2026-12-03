
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from .course_service import get_course_data, simulated_fetch
from .course_cache import (
    get_cached_course,
    store_course
)


# Simulate an unavailable Banner server
def failed_fetch(term, subject, course_number):

    print("Simulating Banner connection failure...")

    raise ConnectionError("Banner is temporarily unavailable.")


if __name__ == "__main__":

    # Use a separate temporary cache for testing
    with TemporaryDirectory() as folder:

        test_cache = Path(folder) / "test_cache.json"

        with patch("backend.course_data.course_cache.CACHE_FILE", test_cache):

            # Prepare sample cached data
            response = get_course_data(
                "202701", "COP", "4331", simulated_fetch
            )

            record = get_cached_course("202701", "COP4331")

            # Mark the stored data as outdated
            store_course(
                "202701",
                "COP4331",
                record["sections"],
                None
            )

            print("\nTest 1: Outdated data and failed retrieval\n")

            result = get_course_data(
                "202701", "COP", "4331", failed_fetch
            )

            print("Source:", result["source"])
            print("Stale:", result["stale"])
            print("Sections:", len(result["sections"]))

            assert result["source"] == "cache"
            assert result["stale"] is True
            assert len(result["sections"]) == 2

            print("Test 1 passed.")

            print("\nTest 2: Missing data and failed retrieval\n")

            result = get_course_data(
                "202701", "EEL", "3111", failed_fetch
            )

            print("Source:", result["source"])
            print("Stale:", result["stale"])
            print("Sections:", len(result["sections"]))

            assert result["source"] == "unavailable"
            assert result["stale"] is True
            assert len(result["sections"]) == 0

            print("Test 2 passed.")

    print("\nAll refresh failure tests passed.")

