"""Dependency-free lexical retriever with strict applicability filters."""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Protocol

from .corpus import load_corpus
from .grade_relationships import asks_about_grade_components, extract_grade_relationships, requested_letter_grade
from .models import EvidenceChunk, RetrievedEvidence

TOKEN_RE = re.compile(r"[a-z0-9]+")
STOP = {
    "a", "about", "an", "and", "are", "class", "course", "does", "for", "in", "is", "it",
    "of", "on", "say", "says", "source", "syllabus", "that", "the", "this", "to", "what", "which", "with",
}


def _stem_token(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 3 and token.endswith("ed"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def tokens(text: str) -> list[str]:
    return [token for token in TOKEN_RE.findall(text.casefold()) if token not in STOP and len(token) > 1]


def _stemmed_tokens(text: str) -> list[str]:
    return [_stem_token(token) for token in tokens(text)]


_COURSE_TOPICS_QUESTION = re.compile(
    r"\b(?:what\s+(?:topics?|subjects?|materials?|content)\s+(?:are|is|will\s+be)\s+(?:covered|taught|included|in)|"
    r"what\s+are\s+(?:the\s+)?(?:topics?|subjects?|objectives?|learning\s+outcomes?)|"
    r"what\s+(?:does|do|will)\b[^?.!]{0,60}\bcover|"
    r"what\s+(?:will|would|can|do)\s+(?:i|we)\s+(?:learn|cover)|"
    r"what\s+is\s+(?:this|the)\s+(?:class|course)\s+about)\b",
    re.I,
)
_COURSE_TOPICS_HEADING = re.compile(
    r"\b(?:course\s+description|course\s+objectives?|objectives?|(?:student\s+)?learning\s+outcomes?|"
    r"course\s+goals?|course\s+content|course\s+topics?|topics?(?:\s+covered)?|course\s+outline|"
    r"course\s+overview|course\s+summary|catalog\s+description|weekly\s+schedule|course\s+schedule)\b",
    re.I,
)
_GRADING_OVERVIEW_QUESTION = re.compile(
    r"\b(?:grading(?:\s+(?:information|policy|details|scale))?|grade\s+breakdown|how\s+am\s+i\s+graded)\b",
    re.I,
)
_GRADING_OVERVIEW_HEADING = re.compile(
    r"\b(?:evaluation\s+methods?|assessment(?:\s+methods?|\s+weights?)?|grading\s+(?:scale|breakdown|components|weights|criteria|policy))\b",
    re.I,
)
_TEXTBOOK_QUESTION = re.compile(r"\b(?:textbooks?|books?|required\s+(?:texts?|materials?|readings?))\b", re.I)
_TEXTBOOK_HEADING = re.compile(r"\b(?:required\s+texts?(?:/materials?)?|textbooks?|course\s+materials?)\b", re.I)


def asks_about_course_topics(question: str) -> bool:
    return bool(_COURSE_TOPICS_QUESTION.search(question))


class Retriever(Protocol):
    def search(self, query: str, *, course_codes: list[str] | None = None, term_id: str | None = None, section: str | None = None, limit: int = 4) -> list[RetrievedEvidence]: ...


class LexicalRetriever:
    def __init__(self, chunks: list[EvidenceChunk]):
        self.chunks = chunks
        self._terms = [Counter(tokens(f"{c.course_code} {c.title} {c.locator} {c.text}")) for c in chunks]
        self._stemmed_terms = [Counter(_stemmed_tokens(f"{c.course_code} {c.title} {c.locator} {c.text}")) for c in chunks]
        document_frequency = Counter(term for counts in self._terms for term in counts)
        self._idf = {term: math.log((1 + len(chunks)) / (1 + count)) + 1 for term, count in document_frequency.items()}
        stemmed_df = Counter(term for counts in self._stemmed_terms for term in counts)
        self._stemmed_idf = {term: math.log((1 + len(chunks)) / (1 + count)) + 1 for term, count in stemmed_df.items()}

    @classmethod
    def from_path(cls, path: Path) -> "LexicalRetriever":
        corpus = load_corpus(path)
        return cls([EvidenceChunk.model_validate(item) for item in corpus["chunks"]])

    def search(self, query: str, *, course_codes: list[str] | None = None, term_id: str | None = None, section: str | None = None, limit: int = 4) -> list[RetrievedEvidence]:
        query_terms = Counter(tokens(query))
        stemmed_query = Counter(_stemmed_tokens(query))
        letter_grade = requested_letter_grade(query)
        grade_components = asks_about_grade_components(query)
        course_topics = asks_about_course_topics(query)
        grading_overview = bool(_GRADING_OVERVIEW_QUESTION.search(query))
        textbook_question = bool(_TEXTBOOK_QUESTION.search(query))
        requested = {re.sub(r"[^A-Z0-9]", "", code.upper()) for code in course_codes or []}
        # Course identity is an applicability filter, not evidence that an
        # unrelated fact is present in the course source.
        for code in requested:
            query_terms.pop(code.casefold(), None)
            stemmed_query.pop(_stem_token(code.casefold()), None)
            for component in re.findall(r"[a-z]+|[0-9]+", code.casefold()):
                query_terms.pop(component, None)
                stemmed_query.pop(_stem_token(component), None)
        ranked: list[RetrievedEvidence] = []
        for chunk, counts, stem_counts in zip(self.chunks, self._terms, self._stemmed_terms):
            if requested and chunk.course_code not in requested:
                continue
            if term_id and chunk.record_category == "syllabus" and chunk.term_id != str(term_id):
                continue
            if section and chunk.record_category == "syllabus" and chunk.section != str(section):
                continue
            matched = sorted(set(query_terms) & set(counts))
            stemmed_matched = sorted(set(stemmed_query) & set(stem_counts))
            score = sum(self._idf.get(term, 0) * min(query_terms[term], counts[term]) for term in matched)
            if not matched and stemmed_matched:
                score = sum(0.85 * self._stemmed_idf.get(term, 0) * min(stemmed_query[term], stem_counts[term]) for term in stemmed_matched)
                matched = stemmed_matched
            if letter_grade:
                if chunk.record_category != "syllabus" or not any(
                    relationship["grade"] == letter_grade for relationship in extract_grade_relationships(chunk.text)
                ):
                    continue
                score += 1
            elif grade_components:
                heading = chunk.locator.casefold().removeprefix("heading:").strip()
                if chunk.record_category != "syllabus" or not re.search(
                    r"\b(?:evaluation methods?|assessment(?: methods?| weights?)?|"
                    r"grading (?:breakdown|components|weights|criteria|policy))\b", heading,
                ):
                    continue
                score += 1
            elif course_topics:
                heading = chunk.locator.casefold().removeprefix("heading:").strip()
                if _COURSE_TOPICS_HEADING.search(heading):
                    score += 2
                elif not matched:
                    continue
            elif grading_overview:
                heading = chunk.locator.casefold().removeprefix("heading:").strip()
                if _GRADING_OVERVIEW_HEADING.search(heading):
                    score += 2
                elif not matched:
                    continue
            elif textbook_question and not matched:
                heading = chunk.locator.casefold().removeprefix("heading:").strip()
                if not _TEXTBOOK_HEADING.search(heading):
                    continue
                score += 1
            elif not matched:
                continue
            if score > 0:
                ranked.append(RetrievedEvidence(**chunk.model_dump(), score=round(score, 6), matched_terms=matched))
        ranked.sort(key=lambda item: (-item.score, item.chunk_id))
        return ranked[:limit]
