import { useEffect, useId, useMemo, useRef, useState } from 'react';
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
  const filterId = useId();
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
  const knownSections = [...availableSections, ...selectedSections];
  const uniqueOptions = (items: (string | null | undefined)[]) =>
    [...new Set(items.map((item) => item?.trim()).filter((item): item is string => Boolean(item)))].sort();
  const subjectsByCode = new Map<string, string>();
  const courseNumbers: string[] = [];
  for (const course of courses) {
    const code = course.COURSE.replace(/\s+/g, '').toUpperCase();
    subjectsByCode.set(code.slice(0, 3), code.slice(0, 3));
    if (code.startsWith(subject)) courseNumbers.push(code.slice(3));
  }
  for (const item of subjects) subjectsByCode.set(item.code, item.description);
  const filterOptions = {
    course: uniqueOptions(courseNumbers),
    campus: uniqueOptions([...courses.map((item) => item.CAMPUS), ...knownSections.map((item) => item.CAMPUS)]),
    instructor: uniqueOptions(knownSections.flatMap((item) => item.INSTRUCTOR?.split(';') ?? [])),
    keyword: uniqueOptions([...courses.map((item) => item.TITLE), ...knownSections.map((item) => item.TITLE)]),
    modality: uniqueOptions(['In-Person', 'Online', 'Hybrid', ...knownSections.map((item) => item.METHOD)]),
  };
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

        <form className="section-search-form" onSubmit={(event) => {
          event.preventDefault();
          if (!selectedTerm || !/^[A-Z]{3}$/.test(subject) || !validCourseNumber || loadingSections) return;
          onSearchSections({
            subject, course_number: courseNumber.trim(), campus: campus.trim(),
            instructor: instructor.trim(), keyword: keyword.trim(), modality, open_only: openOnly,
          });
        }}>
          <h3>Filter sections</h3>
          <p>Choose a subject to search. The other filters are optional.</p>
          <div className="section-search-grid">
            <label className="planning-label">
              Subject
              <input className="planning-control" value={subjectSearch} list={`${filterId}-subject`} maxLength={50}
                placeholder="e.g. COP or Computer Science"
                onChange={(event) => { subjectRequestId.current += 1; setLoadingSubjects(false); setSubjectSearch(event.target.value); }} />
            </label>
            <label className="planning-label">
              Course number
              <input className="planning-control" value={courseNumber} list={`${filterId}-course`} maxLength={5}
                placeholder="e.g. 3530C" onChange={(event) => setCourseNumber(event.target.value.toUpperCase())} />
            </label>
            <label className="planning-label">
              Campus
              <input className="planning-control" value={campus} list={`${filterId}-campus`} maxLength={80}
                placeholder="e.g. Boca Raton" onChange={(event) => setCampus(event.target.value)} />
            </label>
            <label className="planning-label">
              Instructor
              <input className="planning-control" value={instructor} list={`${filterId}-instructor`} maxLength={80}
                placeholder="Name" onChange={(event) => setInstructor(event.target.value)} />
            </label>
            <label className="planning-label">
              Title keywords
              <input className="planning-control" value={keyword} list={`${filterId}-keyword`} maxLength={120}
                placeholder="e.g. data science" onChange={(event) => setKeyword(event.target.value)} />
            </label>
            <label className="planning-label">
              Delivery method
              <input className="planning-control" value={modality} list={`${filterId}-modality`}
                maxLength={80} placeholder="Any method" onChange={(event) => setModality(event.target.value)} />
            </label>
          </div>
          <datalist id={`${filterId}-subject`}>
            {[...subjectsByCode].map(([code, label]) => <option key={code} value={code} label={label} />)}
          </datalist>
          {Object.entries(filterOptions).map(([field, options]) => (
            <datalist key={field} id={`${filterId}-${field}`}>
              {options.map((option) => <option key={option} value={option} />)}
            </datalist>
          ))}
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

        {coursesError && <div className="planning-alert planning-alert-error">{coursesError}</div>}
        <label className="planning-label" htmlFor="course-select-dropdown">Suggested course</label>
        <select
          id="course-select-dropdown"
          value={courses.some((course) => course.COURSE === selectedCourseCode) ? selectedCourseCode : ''}
          onChange={(event) => onSelectCourse(event.target.value)}
          disabled={!selectedTerm || loadingCourses || courses.length === 0}
          className="planning-control"
        >
          <option value="">-- Choose a Course to View Sections --</option>
          {courses.map((course) => (
            <option key={course.COURSE} value={course.COURSE}>{course.COURSE} - {course.TITLE}</option>
          ))}
        </select>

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


        <div className="planning-quick-select" aria-label="Quick-select courses">
          <span>Common courses</span>
          {QUICK_COURSES.map((code) => (
            <button
              key={code}
              type="button"
              id={`quick-select-${code.replace(/\s+/g, '-')}`}
              className={selectedCourseCode === code ? 'active' : ''}
              onClick={() => onSelectCourse(code)}
              disabled={!selectedTerm}
            >
              {code}
            </button>
          ))}
        </div>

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
                    <article className="section-option" key={crn}>
                      <div>
                        <strong>{section.COURSE} · Section {section.SECT}</strong>
                        {sectionSearchActive && <span>{section.TITLE} · {section['ENRL REMN'] ?? 'Unknown'} seats open</span>}
                        <span>CRN {crn} . {formatGroupedMeetingDisplay(records)}</span>
                        <span>{section.METHOD || 'In-Person'} . {section.CAMPUS || 'Campus TBA'} . {section.INSTRUCTOR || 'Instructor TBA'}</span>
                      </div>
                      <button type="button" onClick={() => onAddSectionGroup(records)} disabled={selected}>
                        {selected ? 'Selected' : '+ Add'}
                      </button>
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