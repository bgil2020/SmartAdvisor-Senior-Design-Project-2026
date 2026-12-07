import type { ConversationResponse } from '../services/api';
import type { ConversationSectionContext } from './planningSelection';

export const DEFAULT_CONVERSATION_REQUEST_TIMEOUT_MS = 75_000;
const MIN_CONVERSATION_REQUEST_TIMEOUT_MS = 30_000;
const MAX_CONVERSATION_REQUEST_TIMEOUT_MS = 120_000;

export function normalizeConversationRequestTimeoutMs(value: unknown): number {
  const parsed = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(parsed)) return DEFAULT_CONVERSATION_REQUEST_TIMEOUT_MS;
  return Math.max(MIN_CONVERSATION_REQUEST_TIMEOUT_MS, Math.min(Math.trunc(parsed), MAX_CONVERSATION_REQUEST_TIMEOUT_MS));
}

export function responseDetailLabel(response: ConversationResponse): string {
  if (response.response_code === 'SOURCE_SCOPE_INCOMPLETE' || response.response_code === 'SOURCE_SCOPE_AMBIGUOUS') {
    return 'Course details needed';
  }
  const labels: Record<string, string> = {
    future_informational_rag: 'Course content lookup',
    scheduling_engine: 'Schedule check',
    course_compatibility_engine: 'Course workload check',
    online_override_eligibility_engine: 'Online-course screening',
    academic_advisor: 'Advisor assistance',
  };
  return labels[response.target_handler] ?? 'SmartAdvisor response';
}

export function missingContextLabel(value: string): string {
  return ({ course_code: 'course', term_id: 'semester', section: 'section', crn: 'planner section' } as Record<string, string>)[value] ?? value.replaceAll('_', ' ');
}

function selectedCourses(sections: ConversationSectionContext[]): string[] {
  return [...new Set(sections.map((section) => section.course.trim()).filter(Boolean))];
}

export type InformationSourcesByCourse = Record<string, readonly string[]>;

function normalizedCourse(value: string): string {
  return value.replace(/\s+/g, '').toUpperCase();
}

export function quickPromptsForSelection(
  sections: ConversationSectionContext[],
  informationSources?: InformationSourcesByCourse,
  bannerSyllabusAvailable = false,
): string[] {
  const courses = selectedCourses(sections);
  if (courses.length === 0) {
    return [
      'Do [COURSE 1] and [COURSE 2] conflict?',
      'Can I take [COURSE 1] and [COURSE 2] together?',
      'What topics are covered in [COURSE]?',
    ];
  }
  const hasBannerScope = (course: string) => {
    if (!bannerSyllabusAvailable) return false;
    const matches = sections.filter((item) => normalizedCourse(item.course) === normalizedCourse(course));
    return matches.length === 1 && /^[0-9]{5}$/.test(matches[0].crn)
      && /^[0-9]{6}$/.test(String(matches[0].term)) && /^[A-Za-z0-9]{1,4}$/.test(matches[0].section);
  };
  if (courses.length === 1) {
    if (!informationSources) return [`What topics are covered in ${courses[0]}?`, `What grading information is in the syllabus for ${courses[0]}?`];
    const sources = informationSources[normalizedCourse(courses[0])] ?? [];
    const hasSyllabus = sources.includes('syllabus') || hasBannerScope(courses[0]);
    const hasCourseContentSource = sources.includes('course_description') || hasSyllabus;
    return [
      ...(hasCourseContentSource ? [`What topics are covered in ${courses[0]}?`] : []),
      ...(hasSyllabus ? [`What grading information is in the syllabus for ${courses[0]}?`] : []),
    ];
  }
  const prompts = [
    'Do these classes conflict?',
    `Can I take ${courses[0]} and ${courses[1]} together?`,
  ];
  const firstSources = informationSources?.[normalizedCourse(courses[0])];
  if (!informationSources || hasBannerScope(courses[0]) || firstSources?.some((source) => source === 'course_description' || source === 'syllabus')) prompts.push(`What topics are covered in ${courses[0]}?`);
  return prompts;
}

export function clarificationCourseLimit(responseCode: string): number {
  if (responseCode === 'SOURCE_SCOPE_AMBIGUOUS') return 1;
  if (['MISSING_COURSE_CODES', 'MISSING_SECOND_COURSE', 'EXCESS_SECTIONS_DETECTED'].includes(responseCode)) return 2;
  return 0;
}

export function draftWithClarifiedCourse(question: string, draft: string, course: string, limit: number): string {
  const prefix = `${question.trim()}\nFor: `;
  const named = new Set([...question.matchAll(/\b([a-z]{3})[\s-]*(\d{4}[a-z]?)\b/gi)]
    .map((match) => normalizedCourse(match[1] + match[2])));
  const chosen = limit > 1 && draft.startsWith(prefix) ? draft.slice(prefix.length).split(' and ') : [];
  if (chosen.includes(course) || named.has(normalizedCourse(course))) return draft || question;
  const capacity = Math.max(1, limit - named.size);
  const next = [...chosen.slice(0, capacity - 1), course];
  return prefix + next.join(' and ');
}

export function conversationProgressLabel(stage: string): string | undefined {
  switch (stage) {
    case 'routing': return 'Checking your question…';
    case 'source_cache': return 'Checking for available source evidence…';
    case 'saved_source': return 'Using previously retrieved source evidence…';
    case 'source_queue': return 'Waiting for a source lookup…';
    case 'banner_syllabus': return 'Finding the syllabus for your selected section…';
    case 'library_search': return 'Searching the public syllabus library…';
    case 'syllabus_fetch': return 'Opening the syllabus…';
    case 'catalog_fetch': return 'Opening the official catalog description…';
    case 'source_validation': return 'Validating the source…';
    case 'retrieval': return 'Finding the relevant passages…';
    case 'generation': return 'Generating an answer…';
    case 'answer_validation': return 'Checking the answer against its citations…';
    case 'excerpt_fallback': return 'Preparing cited source excerpts…';
  }
}

const conversationMilestones: Record<string, number> = {
  routing: 8,
  intent_parser: 16,
  source_cache: 22,
  source_queue: 28,
  banner_syllabus: 38,
  library_search: 38,
  syllabus_fetch: 53,
  catalog_fetch: 53,
  source_validation: 69,
  saved_source: 73,
  source_result: 75,
  retrieval: 80,
  generation: 88,
  excerpt_fallback: 92,
  answer_validation: 96,
  complete: 100,
};

export function advanceConversationProgress(previous: number, stage: string): number {
  return Math.max(previous, conversationMilestones[stage] ?? 0);
}
