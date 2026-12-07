/**
 * SmartAdvisor Frontend API Client
 * Connects browser components to FastAPI backend endpoints.
 */

// Same-origin in production; Vite proxies these routes during local development.
const API_BASE_URL = (import.meta.env?.VITE_API_URL || '').replace(/\/$/, '');

export interface RawCourseRecord {
  COURSE: string;
  TITLE: string;
  INFORMATION_SOURCE_MAPPINGS?: Array<'course_description' | 'syllabus'>;
  INFORMATION_SOURCES?: Array<'course_description' | 'syllabus'>;
  INFORMATION_SOURCE_DISCOVERY?: Array<'syllabus'>;
  DEPT?: string;
  METHOD?: string;
  CAMPUS?: string;
  [key: string]: unknown;
}

export interface RawSectionRecord {
  CRN: number | string;
  COURSE: string;
  SECT: string;
  TITLE: string;
  DAYS?: string | null;
  'BEG TIME'?: string | null;
  'END TIME'?: string | null;
  METHOD?: string | null;
  CAMPUS?: string | null;
  'ENRL REMN'?: number | string | null;
  INSTRUCTOR?: string | null;
  TERM?: number | string | null;
  [key: string]: unknown;
}

export interface CoursesResponse {
  count: number;
  filters: {
    term: string | null;
    department: string | null;
    modality: string | null;
  };
  courses: RawCourseRecord[];
}

export interface SectionsResponse {
  count: number;
  filters: {
    course?: string | null;
    crn?: string | null;
    term?: string | null;
    modality?: string | null;
  };
  sections: RawSectionRecord[];
}

export interface AlternativesResponse {
  requested_crn: string;
  count: number;
  alternatives: RawSectionRecord[];
}
export interface SubjectRecord {
  code: string;
  description: string;
}

export interface SubjectsResponse {
  term: string;
  search: string;
  count: number;
  subjects: SubjectRecord[];
}

export async function getSubjects(
  term: string,
  search: string
): Promise<SubjectsResponse> {
  const params = new URLSearchParams({
    term,
    search
  });

  const res = await fetch(
    `${API_BASE_URL}/subjects?${params.toString()}`
  );

  return handleResponse<SubjectsResponse>(res);
}

export interface SemesterRecord {
  code: string;
  description: string;
}

export interface SemestersResponse {
  count: number;
  semesters: SemesterRecord[];
}

export async function getSemesters(): Promise<SemestersResponse> {
  const res = await fetch(`${API_BASE_URL}/semesters`);
  return handleResponse<SemestersResponse>(res);
}
export interface RuntimeConfigResponse {
  conversation_request_timeout_ms: number;
  source_prefetch_enabled?: boolean;
  banner_syllabus_available?: boolean;
}

export async function getRuntimeConfig(): Promise<RuntimeConfigResponse> {
  const res = await fetch(`${API_BASE_URL}/runtime-config`);
  return handleResponse<RuntimeConfigResponse>(res);
}
export interface CompatibilityRequest {
  student_id: string;
  proposed_courses: string[];
  recent_difficulty: number;
  satisfied_with_performance: 'yes' | 'mostly' | 'no';
  work_hours: number;
  preferred_max_credits?: number | null;
  recent_courses?: string[] | null;
}

export interface MatchedCourseCombination {
  course_a?: string;
  course_b?: string;
  courses?: string[];
  baseline_rating: string | number;
  personalized_guidance: string;
  factors: string[];
  reasoning: string;
}

export function matchedCourseCodes(combination: MatchedCourseCombination): string[] {
  if (Array.isArray(combination.courses) && combination.courses.length > 0) {
    return combination.courses;
  }
  return [combination.course_a, combination.course_b].filter(
    (course): course is string => typeof course === 'string' && course.length > 0,
  );
}

export interface CompatibilityResponse {
  success: boolean;
  student_id: string;
  student_name: string;
  major: string;
  proposed_courses: string[];
  proposed_credits: number;
  recent_credits?: number | null;
  assessment: string;
  matched_course_combinations: MatchedCourseCombination[];
  completed_courses?: string[];
  previously_completed_courses?: string[];
  repeat_course_warning?: string | null;
  recommendations: string[];
  data_warnings?: string[];
  disclaimer?: string;
  error?: string;
}

export class ApiError extends Error {
  status: number;
  data: unknown;

  constructor(message: string, status: number, data?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

function formatErrorDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (typeof item === 'object' && item !== null && 'msg' in item) {
          const loc = Array.isArray((item as { loc?: unknown[] }).loc)
            ? (item as { loc: unknown[] }).loc.filter((part) => part !== 'body').join('.')
            : '';
          return loc ? `${loc}: ${(item as { msg: string }).msg}` : (item as { msg: string }).msg;
        }
        return JSON.stringify(item);
      })
      .join('; ');
  }
  if (typeof detail === 'object' && detail !== null) {
    if ('error' in detail && typeof (detail as { error: unknown }).error === 'string') {
      return (detail as { error: string }).error;
    }
    return JSON.stringify(detail);
  }
  return String(detail);
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let errData: unknown;
    try {
      errData = await res.json();
    } catch {
      errData = await res.text();
    }
    let message = `Request failed with status ${res.status}`;
    if (typeof errData === 'object' && errData !== null && 'detail' in errData) {
      message = formatErrorDetail((errData as { detail: unknown }).detail);
    } else if (typeof errData === 'string' && errData.trim()) {
      message = errData;
    }
    throw new ApiError(message, res.status, errData);
  }
  return res.json() as Promise<T>;
}

/**
 * Fetch all available course records from the backend.
 */
export async function getCourses(filters?: {
  term?: string;
  department?: string;
  modality?: string;
}): Promise<CoursesResponse> {
  const params = new URLSearchParams();
  if (filters?.term) params.append('term', filters.term);
  if (filters?.department) params.append('department', filters.department);
  if (filters?.modality) params.append('modality', filters.modality);

  const query = params.toString();
  const url = `${API_BASE_URL}/courses${query ? `?${query}` : ''}`;
  const res = await fetch(url);
  return handleResponse<CoursesResponse>(res);
}

/**
 * Fetch sections for a course using the supported query parameter `course`.
 */
export interface SectionSearchFilters {
  subject: string;
  course_number?: string;
  campus?: string;
  instructor?: string;
  keyword?: string;
  modality?: string;
  open_only?: boolean;
}

export async function searchSections(term: string, filters: SectionSearchFilters): Promise<SectionsResponse> {
  const params = new URLSearchParams({ term });
  for (const [key, value] of Object.entries(filters)) {
    if (value) params.set(key, String(value));
  }
  return handleResponse(await fetch(`${API_BASE_URL}/sections/search?${params}`));
}

export async function getSections(
  course: string,
  filters?: { crn?: string; term?: string; modality?: string }
): Promise<SectionsResponse> {
  const params = new URLSearchParams();
  params.append('course', course);
  if (filters?.crn) params.append('crn', filters.crn);
  if (filters?.term) params.append('term', filters.term);
  if (filters?.modality) params.append('modality', filters.modality);

  const url = `${API_BASE_URL}/sections?${params.toString()}`;
  const res = await fetch(url);
  return handleResponse<SectionsResponse>(res);
}

/**
 * Fetch alternative non-conflicting sections for a conflicted CRN.
 */
export async function getAlternatives(
  crn: string | number,
  selectedCrns: (string | number)[],
  term: string,
  courseCodes: string[]
): Promise<AlternativesResponse> {
  const params = new URLSearchParams();

  params.append('crn', String(crn));
  params.append('term', term);
  params.append('course_codes', courseCodes.join(','));

  if (selectedCrns.length > 0) {
    params.append('selected_crns', selectedCrns.map(String).join(','));
  }

  const url = `${API_BASE_URL}/alternatives?${params.toString()}`;
  const res = await fetch(url);

  return handleResponse<AlternativesResponse>(res);
}
/**
 * Evaluate workload and course combination compatibility via the backend engine.
 */
export async function checkCompatibility(
  payload: CompatibilityRequest
): Promise<CompatibilityResponse> {
  const url = `${API_BASE_URL}/compatibility`;
  const res = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  });
  return handleResponse<CompatibilityResponse>(res);
}

export interface ConversationHistoryTurn {
  role: 'user' | 'assistant';
  text: string;
  courses?: string[];
}

export interface ConversationRequest {
  use_live_schedule?: boolean;
  message: string;
  student_id?: string | null;
  recent_difficulty?: number | null;
  satisfied_with_performance?: 'yes' | 'mostly' | 'no' | null;
  work_hours?: number | null;
  preferred_max_credits?: number | null;
  recent_courses?: string[] | null;
  term?: string | number | null;
  sections?: import('../utils/planningSelection').ConversationSectionContext[] | null;
  selected_sections?: import('../utils/planningSelection').ConversationSectionContext[] | null;
  session_evidence?: import('../utils/sessionEvidence').SessionEvidenceRecord[];
  session_context?: import('../utils/sessionEvidence').SessionSourceContext | null;
  conversation_history?: ConversationHistoryTurn[];
}

export interface ConversationResponse {
  status:
    | 'engine_executed'
    | 'clarification'
    | 'escalation'
    | 'rag_inactive'
    | 'unsupported'
    | 'engine_unavailable'
    | 'engine_error'
    | 'grounded_answer'
    | 'general_chat'
    | 'acquisition_failed'
    | 'no_relevant_evidence';
  raw_message: string;
  disposition: string;
  target_handler: string;
  response_code: string;
  response_text: string;
  actionable_guidance?: string | null;
  safe_to_route: boolean;
  missing_context: string[];
  extracted_courses: string[];
  engine_executed: boolean;
  engine_result?: Record<string, unknown> | null;
  disclaimer: string;
  model_id?: string | null;
  acquired_evidence?: import('../utils/sessionEvidence').SessionEvidenceRecord[];
  citations?: Array<Record<string, unknown>>;
  source_scope?: import('../utils/sessionEvidence').SessionSourceContext | null;
  acquisition?: Record<string, unknown> | null;
  rag_executed?: boolean;
  generation_source?: 'provider' | 'source_excerpt_fallback' | 'none' | null;
  generation_fallback_used?: boolean;
  generation_fallback_reason?: string | null;
  rag_sources?: Array<Record<string, unknown>>;
  retrieved_evidence_count?: number;
}

/**
 * Send natural-language student message to deterministic conversational assistant.
 * If intent is course compatibility and student context is provided, executes compatibility engine.
 */
export async function sendConversationMessage(
  payload: ConversationRequest,
  signal?: AbortSignal,
  onProgress?: (event: ConversationProgress) => void,
): Promise<ConversationResponse> {
  const options: RequestInit = {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
    signal,
  };
  if (!onProgress) return handleResponse<ConversationResponse>(await fetch(`${API_BASE_URL}/conversation`, options));
  const res = await fetch(`${API_BASE_URL}/conversation/stream`, options);
  if (res.status === 404 || res.status === 405) {
    return handleResponse<ConversationResponse>(await fetch(`${API_BASE_URL}/conversation`, options));
  }
  if (!res.ok) return handleResponse<ConversationResponse>(res);
  if (!res.body || !res.headers.get('content-type')?.includes('application/x-ndjson')) {
    throw new Error('Unexpected conversation response format');
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      pending += decoder.decode(value, { stream: true });
      let newline = pending.indexOf('\n');
      while (newline !== -1) {
        const event = JSON.parse(pending.slice(0, newline));
        pending = pending.slice(newline + 1);
        if (event.type === 'progress') onProgress(event);
        if (event.type === 'result') return event.response;
        if (event.type === 'error') throw new Error('Conversation processing failed');
        newline = pending.indexOf('\n');
      }
    }
    throw new Error('Conversation ended before returning an answer');
  } finally {
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export interface ConversationProgress {
  request_id: string;
  stage: string;
  outcome: string;
  elapsed_ms: number;
}

export async function prefetchConversationSource(
  section: import('../utils/planningSelection').ConversationSectionContext,
  signal: AbortSignal,
): Promise<{ status: string; sources?: Record<string, string> }> {
  const res = await fetch(`${API_BASE_URL}/conversation/prefetch`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      course: section.course, term: String(section.term), section: section.section,
      crn: /^[0-9]{5}$/.test(section.crn) ? section.crn : undefined,
    }),
    signal,
  });
  return handleResponse(res);
}

