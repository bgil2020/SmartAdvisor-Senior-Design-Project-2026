
from datetime import datetime, timedelta, timezone


# Refresh interval in minutes
REFRESH_INTERVAL = 60


# Get the current UTC timestamp
def current_timestamp():
    return datetime.now(timezone.utc)


# Determine whether stored data needs updating
def needs_refresh(last_updated):

    if last_updated is None:
        return True

    if last_updated.tzinfo is None:
        return True

    age = current_timestamp() - last_updated

    if age < timedelta(0):
        return True

    return age >= timedelta(minutes=REFRESH_INTERVAL)


# Determine the status of stored data
def check_data_status(last_updated):

    if last_updated is None:
        return "Missing data"

    if needs_refresh(last_updated):
        return "Refresh required"

    return "Data is current"


# Test the refresh logic
if __name__ == "__main__":

    now = current_timestamp()

    test_cases = [
        ("Missing data", None, True),
        ("Recently updated", now, False),
        ("30 minutes old", now - timedelta(minutes=30), False),
        ("1 hour old", now - timedelta(hours=1), True),
        ("2 hours old", now - timedelta(hours=2), True),
        ("1 day old", now - timedelta(days=1), True)
    ]

    print("Testing automatic data freshness checks:\n")

    for name, timestamp, expected in test_cases:

        result = needs_refresh(timestamp)

        print(name + ":")
        print("Status:", check_data_status(timestamp))
        print("Needs refresh:", result)

        assert result == expected

        print("Test passed.\n")

    print("All data freshness tests passed.")

