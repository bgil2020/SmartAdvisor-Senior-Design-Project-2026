\# SmartAdvisor — Dynamic Course Data Prototype



\## Purpose



This prototype addresses the feedback from our second demonstration regarding outdated course information. The goal is to allow SmartAdvisor to automatically retrieve and update course information from FAU Banner instead of relying on static semester-specific Excel files.



\## Current Implementation



\- Course information extraction from Banner JSON data.

\- Dynamic course search URL generation.

\- Semester initialization and HTTP session handling.

\- Pagination for courses with multiple sections.

\- Local course data caching.

\- Automatic data freshness checks.

\- On-demand data refresh using simulated retrieval.

\- Fallback logic for unsuccessful retrieval.



\## Files



| File | Purpose |

|---|---|

| banner\_collector.py | Course data retrieval and pagination |

| course\_parser.py | Extracts and organizes course information |

| data\_refresh.py | Determines whether stored data needs updating |

| course\_cache.py | Stores and retrieves cached course information |

| course\_service.py | Coordinates retrieval, parsing, caching, and refresh |

| test\_refresh\_failure.py | Tests unsuccessful retrieval scenarios |

| banner\_test.json | Synthetic course data for offline testing |



\## Testing Instructions



Navigate to the backend/course\_data folder in a terminal.



Install the requests dependency if necessary:



`python -m pip install requests`



Run the following commands individually:



`python banner\_collector.py`



`python course\_parser.py`



`python data\_refresh.py`



`python course\_cache.py`



`python course\_service.py`



`python test\_refresh\_failure.py`



These tests use local or simulated data and do not require a live connection to FAU Banner.



\## Testing Results



\- Course parsing: Passed

\- Pagination simulation: Passed

\- Data freshness checks: Passed

\- Local caching: Passed

\- Simulated automatic refresh: Passed

\- Failed retrieval with existing cached data: Passed

\- Failed retrieval without existing cached data: Passed



\## Remaining Tasks



\- Confirm permitted automated access to FAU Banner.

\- Test live automatic course data retrieval.

\- Implement dynamic semester selection.

\- Integrate with Supabase and FastAPI.

\- Connect to the existing Scheduling Conflict Resolver.

\- Determine integration requirements for the other SmartAdvisor features.



\## Current Limitations



Live automatic retrieval has not yet been verified.



The prototype currently uses a local JSON cache with a provisional one-hour refresh interval.



The included JSON file contains synthetic test data and should not be used as actual registration information.



This prototype is isolated from the existing SmartAdvisor implementation. No existing features have been modified.

