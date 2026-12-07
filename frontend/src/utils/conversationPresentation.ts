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

const STAGE_LABELS: Record<string, readonly string[]> = {
  idle: [
    'Reviewing your question',
    'Preparing your course request',
  ],
  routing: [
    'Understanding your question',
    'Matching your selected courses',
  ],
  intent_parser: [
    'Identifying what you need',
    'Checking which course to look up',
  ],
  source_cache: [
    'Checking saved syllabus records',
  ],
  saved_source: [
    'Found your saved syllabus',
  ],
  source_queue: [
    'Starting your syllabus lookup',
    'Checking for a saved copy of the syllabus',
    'Connecting to FAU syllabus records',
    'Locating your course section',
    'Opening the official syllabus',
    'Waiting for the syllabus page to load',
    'Reading syllabus sections',
    'Preparing syllabus details for your question',
  ],
  banner_syllabus: [
    'Looking up your exact section in FAU records',
    'Confirming your course, term, and CRN',
    'Retrieving the official syllabus link',
    'Following the link to your section syllabus',
    'Opening the syllabus document',
    'Waiting for the syllabus page to render',
  ],
  library_search: [
    'Searching the FAU syllabus library',
    'Scanning published course syllabi',
    'Matching your course and semester',
    'Checking section availability',
  ],
  syllabus_fetch: [
    'Opening your section syllabus',
    'Connecting to the syllabus document',
    'Waiting for the full syllabus page to render',
    'Loading course description and topics',
    'Loading grading scale and exam weights',
    'Loading required texts and course policies',
    'Scanning all syllabus headings',
    'Verifying the course, semester, and section',
    'Extracting readable syllabus sections',
    'Finalizing syllabus content for your question',
  ],
  catalog_fetch: [
    'Opening the FAU course catalog',
    'Loading the official course description',
    'Reading prerequisites and course overview',
  ],
  source_validation: [
    'Verifying the syllabus matches your section',
  ],
  source_result: [
    'Indexing syllabus sections for your question',
  ],
  retrieval: [
    'Finding the most relevant syllabus sections',
    'Matching key passages to your question',
  ],
  generation: [
    'Writing an answer from your syllabus',
    'Summarizing the key syllabus details',
    'Double-checking citations and formatting',
  ],
  answer_validation: [
    'Verifying the answer against the syllabus',
  ],
  excerpt_fallback: [
    'Pulling direct highlights from your syllabus',
  ],
};

function outcomeLabelGroup(stage: string, outcome?: string): readonly string[] | undefined {
  if (!outcome) return undefined;
  if (stage === 'source_queue' && (outcome === 'joined' || outcome === 'waiting_for_other_syllabus')) {
    return [
      'Finishing the syllabus load already in progress',
      'Connecting to FAU syllabus records',
      'Opening the official section syllabus',
      'Waiting for the syllabus page to render',
      'Loading course description and learning outcomes',
      'Loading grading scale and evaluation details',
      'Loading required texts and course policies',
      'Reading through syllabus headings',
      'Verifying your section and semester match',
      'Preparing syllabus sections for your question',
    ];
  }
  if (stage === 'banner_syllabus') {
    if (outcome === 'banner_exact_source_selected' || outcome === 'banner_public_handoff_selected') {
      return [
        'Found your official section syllabus link',
        'Opening your section syllabus',
        'Waiting for the syllabus page to load',
      ];
    }
    if (outcome === 'resolving_selected_section') {
      return [
        'Looking up your section in FAU Banner',
        'Confirming your CRN and section match',
        'Retrieving the official syllabus link',
        'Connecting to the syllabus host',
      ];
    }
  }
  if (stage === 'library_search') {
    if (['starting_playwright', 'launching_chromium', 'creating_browser_context', 'opening_library'].includes(outcome)) {
      return [
        'Connecting to the FAU syllabus library',
        'Starting the syllabus library browser',
        'Loading the syllabus library portal',
      ];
    }
    if (['navigating_library', 'library_dom_ready'].includes(outcome)) {
      return [
        'Opening the FAU syllabus library',
        'Waiting for library filters to load',
        'Preparing the semester and course search',
      ];
    }
    if (
      ['waiting_for_enabled_term_control', 'opening_term_dropdown', 'opening_term_dropdown_by_keyboard', 'waiting_for_term_dropdown_to_close'].includes(outcome)
      || outcome.includes('term_group_')
    ) {
      return [
        'Selecting your semester in the library',
        'Filtering syllabi by term',
        'Waiting for semester results to update',
      ];
    }
    if ([
      'subject_filter', 'waiting_for_filter_controls', 'opening_filters_panel', 'waiting_for_subject_control',
      'opening_subject_dropdown', 'typing_subject_prefix', 'selecting_subject_option', 'course_number_filter',
    ].includes(outcome)) {
      return [
        'Filtering by your course subject',
        'Narrowing results to your course number',
        'Updating the syllabus search filters',
      ];
    }
    if (['filling_search_input', 'typing_search_query', 'submitting_search', 'searching_without_term_filter'].includes(outcome)) {
      return [
        'Searching for your course syllabus',
        'Submitting the syllabus library query',
        'Loading matching course results',
      ];
    }
    if (['scrolling_to_library_results', 'waiting_for_exact_result', 'checking_filtered_results', 'next_results_page'].includes(outcome)) {
      return [
        'Scanning matching syllabi for your section',
        'Checking section numbers in the results',
        'Confirming the exact syllabus match',
      ];
    }
    if (['hovering_exact_result_card', 'exact_result_link_found', 'course_result_links_found'].includes(outcome)) {
      return [
        'Found your matching section syllabus',
        'Preparing to open the syllabus document',
      ];
    }
  }
  return undefined;
}

export function conversationProgressLabel(stage: string, outcome?: string, subStep = 0): string | undefined {
  if (!stage) {
    const idleLabels = STAGE_LABELS.idle;
    return idleLabels[Math.min(subStep, idleLabels.length - 1)];
  }
  const labels = outcomeLabelGroup(stage, outcome) ?? STAGE_LABELS[stage];
  if (!labels?.length) return undefined;
  return labels[Math.min(Math.max(0, subStep), labels.length - 1)];
}

const conversationMilestones: Record<string, number> = {
  routing: 10,
  intent_parser: 16,
  source_cache: 22,
  source_queue: 27,
  banner_syllabus: 34,
  library_search: 30,
  syllabus_fetch: 57,
  catalog_fetch: 57,
  source_validation: 69,
  saved_source: 73,
  source_result: 76,
  retrieval: 82,
  generation: 89,
  excerpt_fallback: 93,
  answer_validation: 97,
  complete: 100,
};

const libraryOutcomeMilestones: Record<string, number> = {
  starting_playwright: 31,
  launching_chromium: 33,
  creating_browser_context: 35,
  opening_library: 37,
  navigating_library: 39,
  library_dom_ready: 41,
  waiting_for_enabled_term_control: 43,
  opening_term_dropdown: 43,
  opening_term_dropdown_by_keyboard: 43,
  waiting_for_term_dropdown_to_close: 45,
  subject_filter: 46,
  waiting_for_filter_controls: 46,
  opening_filters_panel: 47,
  waiting_for_subject_control: 47,
  opening_subject_dropdown: 48,
  typing_subject_prefix: 48,
  selecting_subject_option: 49,
  course_number_filter: 49,
  filling_search_input: 50,
  typing_search_query: 50,
  submitting_search: 51,
  searching_without_term_filter: 50,
  scrolling_to_library_results: 52,
  waiting_for_exact_result: 52,
  checking_filtered_results: 52,
  next_results_page: 53,
  hovering_exact_result_card: 54,
  exact_result_link_found: 55,
  course_result_links_found: 54,
};

const stageCeilings: Record<string, number> = {
  '': 9,
  routing: 14,
  intent_parser: 20,
  source_cache: 25,
  source_queue: 31,
  banner_syllabus: 54,
  library_search: 55,
  syllabus_fetch: 67,
  catalog_fetch: 67,
  source_validation: 72,
  saved_source: 75,
  source_result: 80,
  retrieval: 87,
  generation: 95,
  excerpt_fallback: 96,
  answer_validation: 99,
};

function outcomeMilestone(stage: string, outcome?: string): number {
  if (!outcome) return conversationMilestones[stage] ?? 0;
  if (stage === 'banner_syllabus' && (outcome === 'banner_exact_source_selected' || outcome === 'banner_public_handoff_selected')) {
    return 52;
  }
  if (stage === 'library_search') {
    if (outcome in libraryOutcomeMilestones) return libraryOutcomeMilestones[outcome];
    if (outcome.includes('term_group_')) return 44;
  }
  return conversationMilestones[stage] ?? 0;
}

export function advanceConversationProgress(previous: number, stage: string): number {
  return Math.max(previous, conversationMilestones[stage] ?? 0);
}

export function advanceConversationProgressEvent(previous: number, stage: string, outcome?: string): number {
  return Math.max(previous, outcomeMilestone(stage, outcome));
}

export function nudgeConversationProgress(previous: number, stage: string, outcome?: string): number {
  const joinedSyllabusWait = stage === 'source_queue' && (outcome === 'joined' || outcome === 'waiting_for_other_syllabus');
  const ceiling = joinedSyllabusWait ? 70 : (stageCeilings[stage] ?? 95);
  if (previous >= ceiling) return previous;
  const step = joinedSyllabusWait ? 4 : 2;
  return Math.min(ceiling, previous + step);
}
