import { useEffect, useMemo, useRef, useState } from 'react';
import { PlanningCombobox } from './PlanningCombobox';
import { getSubjects, type SectionSearchFilters } from '../services/api';
import type {
  RawCourseRecord,
  RawSectionRecord,
  SemesterRecord,
  SubjectRecord
} from '../services/api';
import { MOCK_SECTIONS } from '../types/schedule';
import {
  DAYS,
  END_HOUR,
  START_HOUR,
  calculateBlockStyle,
  formatHourLabel,
  formatTime12Hour,
  formatGroupedMeetingDisplay,
  getConflictingSectionIds,
  groupRawSectionsByCrn,
  mapGroupedSectionToCourseSection,
  type CourseSection,
} from '../utils/scheduleUtils';

interface Props {
  semesters: SemesterRecord[];
  selectedTerm: string;
  semestersError: string | null;
  onSelectSemester: (term: string) => void;
  courses: RawCourseRecord[];
  loadingCourses: boolean;
  coursesError: string | null;
  selectedCourseCode: string;
  onSelectCourse: (courseCode: string) => void;
  onSearchSections: (filters?: SectionSearchFilters) => void;
  sectionSearchActive: boolean;
  courseWarning?: string | null;
  availableSections: RawSectionRecord[];
  loadingSections: boolean;
  sectionsError: string | null;
  selectedSections: RawSectionRecord[];
  onAddSectionGroup: (records: RawSectionRecord[]) => void;
  onRemoveSection: (crn: string | number) => void;
  compact?: boolean;
  headingPrefix?: string;
  showDemoSchedule?: boolean;
  onShowDemoScheduleChange?: (show: boolean) => void;
  onFindAlternatives?: (section: RawSectionRecord) => void;
  alternativesTarget?: RawSectionRecord | null;
  alternativesList?: RawSectionRecord[];
  loadingAlternatives?: boolean;
  alternativesError?: string | null;
  onCloseAlternatives?: () => void;
  onSwapAlternativeGroup?: (records: RawSectionRecord[]) => void;
}

function splitCourseCode(code: string) {
  const compact = code.replace(/\s+/g, '').toUpperCase();
  return { subject: compact.slice(0, 3), number: compact.slice(3) };
}

function textMatches(value: string | null | undefined, filter: string) {
  return filter.trim().toLowerCase().split(/\s+/).every((word) => (value ?? '').toLowerCase().includes(word));
}

function optionsFor(values: (string | null | undefined)[]) {
  return [...new Set(values.map((value) => value?.trim()).filter((value): value is string => Boolean(value)))]
    .sort((a, b) => a.localeCompare(b)).map((value) => ({ value }));
}

const QUICK_COURSES = ['CAP 4773', 'MAP 3305', 'CDA 4240C', 'MAC 2313'];
const hours = Array.from({ length: END_HOUR - START_HOUR }, (_, index) => index + START_HOUR);

export function CoursePlanningWorkspace({
  semesters,
  selectedTerm,
  semestersError,
  onSelectSemester,
  courses,
  loadingCourses,
  coursesError,
  selectedCourseCode,
  onSelectCourse,
  onSearchSections,
  sectionSearchActive,
  courseWarning = null,
  availableSections,
  loadingSections,
  sectionsError,
  selectedSections,
  onAddSectionGroup,
  onRemoveSection,
  compact = false,
  headingPrefix = '',
  showDemoSchedule = false,
  onShowDemoScheduleChange,
  onFindAlternatives,
  alternativesTarget = null,
  alternativesList = [],
  loadingAlternatives = false,
  alternativesError = null,
  onCloseAlternatives,
  onSwapAlternativeGroup,
}: Props) {
  const [subjectSearch, setSubjectSearch] = useState('');
  const [subjects, setSubjects] = useState<SubjectRecord[]>([]);
  const [courseSearch, setCourseSearch] = useState(selectedCourseCode);
  const [courseNumber, setCourseNumber] = useState('');
  const [campus, setCampus] = useState('');
  const [instructor, setInstructor] = useState('');
  const [keyword, setKeyword] = useState('');
  const [modality, setModality] = useState('');
  const [openOnly, setOpenOnly] = useState(false);
  const [subjectError, setSubjectError] = useState<string | null>(null);
  const [loadingSubjects, setLoadingSubjects] = useState(false);
  const subjectRequestId = useRef(0);

  const [previousTerm, setPreviousTerm] = useState(selectedTerm);
  if (previousTerm !== selectedTerm) {
    setPreviousTerm(selectedTerm);
    setCourseSearch('');
    setSubjectSearch('');
    setSubjects([]);
    setCourseNumber('');
    setCampus('');
    setInstructor('');
    setKeyword('');
    setModality('');
    setOpenOnly(false);
    setSubjectError(null);
    setLoadingSubjects(false);
  }

  useEffect(() => {
    return () => { subjectRequestId.current += 1; };
  }, [selectedTerm]);

  async function searchSubjects() {
    const search = subjectSearch.trim();
    if (!selectedTerm || search.length < 2 || loadingSubjects) return;
    const requestId = ++subjectRequestId.current;
    setLoadingSubjects(true);
    setSubjectError(null);
    setSubjects([]);
    try {
      const result = await getSubjects(selectedTerm, search);
      if (requestId !== subjectRequestId.current) return;
      setSubjects(result.subjects);
      if (result.subjects.length === 1) setSubjectSearch(result.subjects[0].code);
      if (result.subjects.length === 0) setSubjectError('No matching subjects found. Try another search.');
    } catch (error) {
      if (requestId === subjectRequestId.current) {
        setSubjectError(error instanceof Error ? error.message : 'Subject search failed.');
      }
    } finally {
      if (requestId === subjectRequestId.current) setLoadingSubjects(false);
    }
  }

  const subject = subjectSearch.trim().toUpperCase();
  const knownSections = [...availableSections, ...selectedSections]
    .filter((item) => String(item.TERM) === selectedTerm);
  const referenceCourses = [...courses, ...knownSections];
  type Facet = 'subject' | 'number' | 'campus' | 'instructor' | 'keyword' | 'modality';
  function matchingOptions(facet: Facet) {
    const needsSections = (facet !== 'instructor' && instructor.trim()) || openOnly;
    const candidates = needsSections || facet === 'instructor' ? knownSections : referenceCourses;
    return candidates.filter((item) => {
      const code = splitCourseCode(item.COURSE);
      const row = item as RawSectionRecord;
      return (facet === 'subject' || code.subject.startsWith(subject))
        && (facet === 'number' || code.number.startsWith(courseNumber.trim()))
        && (facet === 'campus' || (item.CAMPUS ?? '').toLowerCase().includes(campus.trim().toLowerCase()))
        && (facet === 'instructor' || textMatches(row.INSTRUCTOR, instructor))
        && (facet === 'keyword' || textMatches(`${code.subject}${code.number} ${item.TITLE}`, keyword))
        && (facet === 'modality' || (item.METHOD ?? '').toLowerCase().includes(modality.trim().toLowerCase()))
        && (!openOnly || Number(row['ENRL REMN']) > 0);
    });
  }

  const allSubjects = new Map(referenceCourses.map((course) => {
    const code = splitCourseCode(course.COURSE).subject;
    return [code, ''];
  }));
  for (const item of subjects) allSubjects.set(item.code, item.description);
  const narrowedSubjects = new Set(matchingOptions('subject').map((course) => splitCourseCode(course.COURSE).subject));
  const hasOtherFilters = Boolean(courseNumber || campus || instructor || keyword || modality || openOnly);
  const subjectOptions = [...allSubjects.entries()]
    .filter(([code]) => !hasOtherFilters || narrowedSubjects.has(code))
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([value, detail]) => ({ value, detail }));
  const directOptions = [...new Map(courses.map((course) => {
    const { subject, number } = splitCourseCode(course.COURSE);
    const value = [subject, number].join(' ');
    return [value, { value, detail: course.TITLE }];
  })).values()].sort((left, right) => left.value.localeCompare(right.value));
  const validDirectCode = /^[A-Z]{3}\s*[0-9]{4}[A-Z]?$/i.test(courseSearch.trim());

  function submitCourse(value: string) {
    const code = splitCourseCode(value);
    const formatted = [code.subject, code.number].join(' ');
    setCourseSearch(formatted);
    onSelectCourse(formatted);
  }

  const validCourseNumber = !courseNumber.trim() || /^[0-9]{4}[A-Z]?$/.test(courseNumber.trim());

  function clearSearch() {
    subjectRequestId.current += 1;
    setSubjectSearch('');
    setSubjects([]);
    setCourseNumber('');
    setCampus('');
    setInstructor('');
    setKeyword('');
    setModality('');
    setOpenOnly(false);
    setSubjectError(null);
    setLoadingSubjects(false);
    onSearchSections();
  }

  const availableGroups = useMemo(() => groupRawSectionsByCrn(availableSections), [availableSections]);
  const selectedGroups = useMemo(() => groupRawSectionsByCrn(selectedSections), [selectedSections]);
  const mappedSections = useMemo(
    () => selectedGroups.map((group) => mapGroupedSectionToCourseSection(group).section),
    [selectedGroups],
  );
  const inGrid = mappedSections.filter((section) => section.meetingCategory === 'in_grid');
  const outsideGrid = mappedSections.filter((section) => section.meetingCategory !== 'in_grid');
  const displaySections: CourseSection[] = showDemoSchedule ? MOCK_SECTIONS : inGrid;
  const conflictSections = showDemoSchedule ? MOCK_SECTIONS : mappedSections;
  const conflictingIds = getConflictingSectionIds(conflictSections);
  const alternativeGroups = useMemo(() => groupRawSectionsByCrn(alternativesList), [alternativesList]);

  return (
    <div className={`planning-workspace ${compact ? 'planning-workspace-compact' : ''}`}>
      <section id="course-picker" tabIndex={-1} className="planning-card" aria-labelledby="course-selection-heading">
        <div className="planning-heading-row">
          <div>
            <h2 id="course-selection-heading">{headingPrefix}Course &amp; Section Search</h2>
            <p>Choose a semester, find a course, then add a section to your plan.</p>
          </div>
        </div>
{semestersError && (
  <div className="planning-alert planning-alert-error">
    {semestersError}
  </div>
)}

<label className="planning-label">
  Semester
  <select
    value={selectedTerm}
    onChange={(event) => onSelectSemester(event.target.value)}
    disabled={semesters.length === 0}
    className="planning-control"
  >
    <option value="">-- Select a Semester --</option>

    {semesters.map((semester) => (
      <option key={semester.code} value={semester.code}>
        {semester.description}
      </option>
    ))}
  </select>
</label>

        <form className="direct-course-search" onSubmit={(event) => {
          event.preventDefault();
          if (selectedTerm && validDirectCode) submitCourse(courseSearch);
        }}>
          <div className="direct-course-fields">
            <PlanningCombobox label="Find a course by code" value={courseSearch}
              options={directOptions} onChange={setCourseSearch} onSelect={submitCourse}
              disabled={!selectedTerm} placeholder="e.g. MAP 3305 or Engineering Mathematics" maxLength={120} />
            <button className="section-search-primary" type="submit" disabled={!selectedTerm || !validDirectCode}>Find sections</button>
          </div>
          <p>{loadingCourses ? 'Loading course suggestions…' : 'Enter a course code or pick a suggestion. Use the filters below to browse multiple courses.'}</p>
          {coursesError && <div className="planning-alert planning-alert-error">{coursesError}</div>}
        </form>
        <div className="planning-quick-select" aria-label="Quick-select courses">
          <span>Common courses</span>
          {QUICK_COURSES.map((code) => (
            <button
              key={code}
              type="button"
              id={`quick-select-${code.replace(/\s+/g, '-')}`}
              className={selectedCourseCode === code ? 'active' : ''}
              onClick={() => submitCourse(code)}
              disabled={!selectedTerm}
            >
              {code}
            </button>
          ))}
        </div>

        <form className="section-search-form" onSubmit={(event) => {
          event.preventDefault();
          if (!selectedTerm || !/^[A-Z]{3}$/.test(subject) || !validCourseNumber || loadingSections) return;
          onSearchSections({
            subject, course_number: courseNumber.trim(), campus: campus.trim(),
            instructor: instructor.trim(), keyword: keyword.trim(), modality, open_only: openOnly,
          });
        }}>
          <h3>Browse sections with filters</h3>
          <p>Choose a subject and add any filters. Suggestions reflect courses and sections already loaded.</p>
          <div className="section-search-grid">
            <PlanningCombobox label="Subject" value={subjectSearch} options={subjectOptions} maxLength={50}
              placeholder="e.g. COP or Computer Science"
              onChange={(value) => {
                subjectRequestId.current += 1;
                setLoadingSubjects(false);
                setSubjectSearch(value);
              }} />
            <PlanningCombobox label="Course number" value={courseNumber}
              options={optionsFor(matchingOptions('number').map((item) => splitCourseCode(item.COURSE).number))}
              placeholder="e.g. 3530C" maxLength={5} onChange={(value) => setCourseNumber(value.toUpperCase())} />
            <PlanningCombobox label="Campus" value={campus} onChange={setCampus}
              options={optionsFor(matchingOptions('campus').map((item) => item.CAMPUS))}
              placeholder="e.g. Boca Raton" maxLength={80} />
            <PlanningCombobox label="Instructor" value={instructor} onChange={setInstructor}
              options={optionsFor(matchingOptions('instructor').flatMap((item) => (item as RawSectionRecord).INSTRUCTOR?.split(';') ?? []))}
              placeholder="Name" maxLength={80} />
            <PlanningCombobox label="Title keywords" value={keyword} onChange={setKeyword}
              options={optionsFor(matchingOptions('keyword').map((item) => item.TITLE))}
              placeholder="e.g. data science" maxLength={120} />
            <PlanningCombobox label="Delivery method" value={modality} onChange={setModality}
              options={optionsFor(matchingOptions('modality').map((item) => item.METHOD))}
              placeholder="Any method" maxLength={80} />
          </div>
          {subjectError && <div className="planning-alert planning-alert-error" role="alert">{subjectError}</div>}
          <div className="section-search-actions">
            <label><input type="checkbox" checked={openOnly} onChange={(event) => setOpenOnly(event.target.checked)} /> Open sections only</label>
            <button type="button" onClick={searchSubjects}
              disabled={!selectedTerm || loadingSubjects || subjectSearch.trim().length < 2}>
              {loadingSubjects ? 'Finding subjects…' : 'Find more subjects'}
            </button>
            <button type="button" onClick={clearSearch}>Clear filters</button>
            <button className="section-search-primary" type="submit"
              disabled={!selectedTerm || !/^[A-Z]{3}$/.test(subject) || !validCourseNumber || loadingSections}>
              {loadingSections && sectionSearchActive ? 'Searching…' : 'Search sections'}
            </button>
          </div>
        </form>

{courseWarning && (
  <div
    role="alert"
    style={{
      marginTop: '12px',
      padding: '14px 16px',
      backgroundColor: '#fff7ed',
      border: '1px solid #f59e0b',
      borderRadius: '8px',
      color: '#92400e'
    }}
  >
    <strong>  Previously Completed Course</strong>
    <p style={{ margin: '6px 0' }}>
      {courseWarning}
    </p>
    <small>
      Please review your academic history before
      adding this course to your schedule.
    </small>
  </div>
)}


        {(sectionSearchActive || selectedCourseCode) && (
          <div className="section-results">
            <h3>{sectionSearchActive ? 'Matching sections' : `Available sections for ${selectedCourseCode}`}</h3>
            {!loadingSections && !sectionsError && availableGroups.length > 0 && (
              <p role="status">{availableGroups.length} sections found</p>
            )}
            {loadingSections && <p role="status">Loading sections from backend...</p>}
            {sectionsError && <div className="planning-alert planning-alert-error">{sectionsError}</div>}
            {!loadingSections && !sectionsError && availableGroups.length === 0 && <p>{sectionSearchActive ? 'No sections match these filters. Try removing a filter.' : 'No sections found for this course.'}</p>}
            {availableGroups.length > 0 && (
              <div className="section-list" aria-label={sectionSearchActive ? "Matching sections" : `Available sections for ${selectedCourseCode}`}>
                {availableGroups.map((records) => {
                  const section = records[0];
                  const crn = String(section.CRN);
                  const selected = selectedGroups.some((group) => String(group[0].CRN) === crn);
                  return (
                    <article className="section-option section-result-card" key={crn}>
                      <div className="section-result-main">
                        <strong>{section.TITLE || section.COURSE}</strong>
                        <span>{section.COURSE} · Section {section.SECT} · CRN {crn}</span>
                        <dl className="section-result-details">
                          <div><dt>Meets</dt><dd>{formatGroupedMeetingDisplay(records)}</dd></div>
                          <div><dt>Campus</dt><dd>{section.CAMPUS || 'TBA'}</dd></div>
                          <div><dt>Instructor</dt><dd>{section.INSTRUCTOR || 'TBA'}</dd></div>
                        </dl>
                      </div>
                      <div className="section-result-actions">
                        {section['ENRL REMN'] != null && <span className="section-seat-count">{section['ENRL REMN']} seats open</span>}
                        <button type="button" onClick={() => onAddSectionGroup(records)} disabled={selected}
                          aria-label={selected ? undefined : `Add ${section.COURSE} section ${section.SECT}`}>
                          {selected ? 'Selected' : '+ Add'}
                        </button>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </section>

      <section className="planning-card" aria-labelledby="schedule-heading">
        <div className="planning-heading-row">
          <div>
            <h2 id="schedule-heading">{headingPrefix}Proposed Schedule</h2>
            <p>{selectedGroups.length === 0 ? 'No sections selected yet.' : `${selectedGroups.length} section(s) selected and shared across Forms and Chatbot.`}</p>
          </div>
          {onShowDemoScheduleChange && (
            <label className="demo-toggle"><input type="checkbox" checked={showDemoSchedule} onChange={(event) => onShowDemoScheduleChange(event.target.checked)} /> Simulated demo data</label>
          )}
        </div>

        {!showDemoSchedule && selectedGroups.length > 0 && (
          <div className="selected-section-list" aria-label="Selected classes">
            {selectedGroups.map((group) => {
              const section = group[0];
              const crn = String(section.CRN);
              const conflict = conflictingIds.has(crn);
              return (
                <article className={`selected-section-card ${conflict ? 'conflict' : ''}`} key={crn}>
                  <div>
                    <strong>{section.COURSE} · Section {section.SECT}</strong>
                    <span>CRN {crn}</span>
                    <span>{formatGroupedMeetingDisplay(group)}</span>
                  </div>
                  <div className="selected-section-actions">
                    {conflict && <span className="conflict-badge">Conflict</span>}
                    {onFindAlternatives && <button type="button" onClick={() => onFindAlternatives(section)}>Alternatives</button>}
                    <button type="button" className="danger" onClick={() => onRemoveSection(crn)}>Remove</button>
                  </div>
                </article>
              );
            })}
          </div>
        )}

        <div className="calendar-scroll" aria-label="Weekly schedule calendar">
          <div className="weekly-calendar">
            <div className="calendar-header">Time</div>
            {DAYS.map((day) => <div className="calendar-header" key={day}>{day}</div>)}
            <div className="calendar-time-column">
              {hours.map((hour) => <div key={hour}>{formatHourLabel(hour)}</div>)}
            </div>
            {DAYS.map((day) => (
              <div className="calendar-day" key={day} style={{ height: `${hours.length * 42}px` }}>
                {hours.map((hour) => <div className="calendar-hour" key={hour} />)}
                {displaySections.flatMap((section) => section.meetings.filter((meeting) => meeting.day === day).map((meeting, index) => {
                  const conflict = conflictingIds.has(section.id);
                  const conflictColumn = displaySections.findIndex((item) => item.id === section.id) % 2;
                  return (
                    <div
                      className={`calendar-event ${conflict ? 'conflict' : ''}`}
                      key={`${section.id}-${index}`}
                      style={{
                        ...calculateBlockStyle(meeting.startTime, meeting.endTime),
                        ...(conflict ? { left: conflictColumn === 0 ? '4%' : '52%', width: '44%' } : {}),
                      }}
                    >
                      <strong>{section.courseCode}</strong>
                      <span>{formatTime12Hour(meeting.startTime)}-{formatTime12Hour(meeting.endTime)}</span>
                      {conflict && <span>Conflict</span>}
                    </div>
                  );
                }))}
              </div>
            ))}
          </div>
        </div>

        {!showDemoSchedule && outsideGrid.length > 0 && (
          <div className="outside-schedule" aria-label="Sections outside the daytime calendar">
            <h3>Outside the Mon-Fri 8 AM-8 PM calendar</h3>
            {outsideGrid.map((section) => (
              <article key={section.id}>
                <div><strong>{section.courseCode} . Sec {section.sect || 'TBA'}</strong><span>{section.scheduleNote}</span></div>
                <span className={`schedule-kind ${section.meetingCategory}`}>{section.meetingCategory === 'asynchronous' ? 'Asynchronous' : section.meetingCategory === 'unknown_tba' ? 'Time TBA' : 'Evening / weekend'}</span>
              </article>
            ))}
          </div>
        )}

        {alternativesTarget && onCloseAlternatives && onSwapAlternativeGroup && (
          <div className="alternatives-panel">
            <div className="planning-heading-row"><h3>Alternatives for {alternativesTarget.COURSE} . CRN {String(alternativesTarget.CRN)}</h3><button type="button" onClick={onCloseAlternatives}>Close</button></div>
            {loadingAlternatives && <p role="status">Searching backend alternatives...</p>}
            {alternativesError && <div className="planning-alert planning-alert-error">{alternativesError}</div>}
            {!loadingAlternatives && !alternativesError && alternativeGroups.length === 0 && <p>No non-conflicting open replacements were found.</p>}
            {alternativeGroups.map((group) => (
              <article className="section-option" key={String(group[0].CRN)}>
                <div><strong>Sec {group[0].SECT} . CRN {String(group[0].CRN)}</strong><span>{formatGroupedMeetingDisplay(group)}</span></div>
                <button type="button" onClick={() => onSwapAlternativeGroup(group)}>Use section</button>
              </article>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
