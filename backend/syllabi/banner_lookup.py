"""Resolve a public Banner syllabus tab to an exact Simple Syllabus document."""
from html.parser import HTMLParser
import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

import requests

from backend.conversation_progress import progress
from backend.course_data.banner_collector import BROWSE_URL, TERM_URL, build_term_payload
from backend.source_cache import AcquisitionCancelled, current_acquisition_cancelled
from .discovery import term_name_from_id

BANNER_ORIGIN = "https://bannerxe.fau.edu"
TAB_URL = BANNER_ORIGIN + "/StudentRegistrationSsb/ssb/searchResults/getSyllabus"


class BannerPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.token = None
        self.links = []
        self.fields = {}
        self._field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("name") == "synchronizerToken":
            self.token = attrs.get("content")
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "span":
            self._field = attrs.get("id")
            if self._field:
                self.fields[self._field] = ""

    def handle_data(self, data):
        if self._field:
            self.fields[self._field] += data

    def handle_endtag(self, tag):
        if tag == "span":
            self._field = None


def resolve_banner_syllabus(course, term, section, crn, *, session_factory=requests.Session):
    """Use one anonymous session, no retries and no syllabus body downloads."""
    term_name = term_name_from_id(term)
    if not term_name or not re.fullmatch(r"[0-9]{5}", crn):
        return {"status": "banner_scope_invalid", "request_count": 0}

    started = monotonic()
    count = 0
    mapping = None
    status = "banner_lookup_unavailable"

    def request(method, url, **kwargs):
        nonlocal count
        if current_acquisition_cancelled():
            raise AcquisitionCancelled("Prefetch preempted by foreground query")
        remaining = 15 - (monotonic() - started)
        if remaining <= 0:
            raise TimeoutError
        count += 1
        return session.request(method, url, timeout=min(remaining / 2, 5),
                               allow_redirects=False, stream=True, **kwargs)

    def html(response, cap):
        body = bytearray()
        for chunk in response.iter_content(8192):
            if current_acquisition_cancelled():
                raise AcquisitionCancelled("Prefetch preempted by foreground query")
            body.extend(chunk)
            if len(body) > cap or monotonic() - started > 15:
                raise ValueError("Banner response limit exceeded")
        page = BannerPage()
        page.feed(body.decode("utf-8", "replace"))
        page.close()
        return page

    def lookup():
        url = BROWSE_URL
        for _ in range(3):
            with request("GET", url) as response:
                if response.status_code == 200:
                    token = html(response, 512 * 1024).token
                    break
                if not response.is_redirect:
                    return "banner_lookup_unavailable", None
                url = urljoin(url, response.headers["Location"])
                parsed = urlsplit(url)
                if parsed.scheme != "https" or parsed.netloc != "bannerxe.fau.edu":
                    return "banner_redirect_rejected", None
        else:
            return "banner_redirect_rejected", None
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token):
            return "banner_session_unavailable", None
        headers = {"X-Synchronizer-Token": token, "X-Requested-With": "XMLHttpRequest",
                   "Origin": BANNER_ORIGIN, "Referer": BROWSE_URL}
        with request("POST", TERM_URL, data=build_term_payload(term), headers=headers) as response:
            if response.status_code != 200:
                return "banner_lookup_unavailable", None
        with request("POST", TAB_URL, data={"term": term, "courseReferenceNumber": crn}, headers=headers) as response:
            if response.status_code != 200:
                return "banner_lookup_unavailable", None
            page = html(response, 32 * 1024)

        wanted = {"term": term, "courseReferenceNumber": crn, "sectionNumber": section.upper()}
        if any(page.fields.get(key, "").strip().upper() != value for key, value in wanted.items()):
            return "banner_identity_mismatch", None
        subject = page.fields.get("subject", "").split("-", 1)[0].strip().upper()
        number = page.fields.get("courseNumber", "").strip().upper()
        if subject + number != course:
            return "banner_identity_mismatch", None
        pathname = rf"/syllabus/syllabussearch/pdf/{term}[0-9]{crn}"
        links = {link for link in page.links if re.fullmatch(r"https://lmsapps\.fau\.edu" + pathname, link)}
        if len(links) != 1:
            return "banner_syllabus_link_unavailable", None

        link = links.pop()
        with request("GET", link) as response:
            if not response.is_redirect:
                content_type = str(response.headers.get("Content-Type", "")).casefold()
                if response.status_code == 200 and (not content_type or "html" in content_type):
                    doc_suffix = urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1]
                    return "banner_exact_source_selected", {
                        "course_code": course, "term_id": term, "term_name": term_name, "section": section,
                        "source_document_id": f"lmsapps-{doc_suffix}",
                        "view_url": link,
                    }
                return "banner_redirect_rejected", None
            following = urlsplit(response.headers["Location"])
            if following.scheme != "https" or following.netloc != "fau.simplesyllabus.com":
                return "banner_redirect_rejected", None
            document = re.fullmatch(r"/(?:en-US/)?doc/([A-Za-z0-9_-]+)(?:/[^/]+)?", following.path)
            if not document and following.path not in {"/ui/syllabus-redirect", "/en-US/ui/syllabus-redirect"}:
                return "banner_redirect_rejected", None
            return ("banner_exact_source_selected" if document else "banner_public_handoff_selected"), {
                "course_code": course, "term_id": term, "term_name": term_name, "section": section,
                "source_document_id": document.group(1) if document else "",
                "view_url": following.geturl(),
            }

    progress("banner_syllabus", "resolving_selected_section")
    try:
        with session_factory() as session:
            status, mapping = lookup()
    except AcquisitionCancelled:
        status, mapping = "prefetch_preempted", None
    except (requests.RequestException, TimeoutError, ValueError, KeyError):
        pass
    progress("banner_syllabus", status)
    return {"status": status, "mapping": mapping, "request_count": count,
            "logical_navigations": 0, "selection_strategy": "banner_exact_section",
            "duration_ms": round((monotonic() - started) * 1000)}
