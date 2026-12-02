"""Map Snowflake course summary rows into the existing API response shape."""

from itertools import groupby

from opaque_keys import InvalidKeyError

from analytics_data_api.constants import enrollment_modes
from analytics_data_api.insights_snowflake.course_ids import get_course_id_variants, get_response_course_id

COUNT_FIELDS = ('count', 'cumulative_count', 'count_change_7_days', 'passing_users')
# Learners who enrolled through a company (B2B) or on their own (B2C), and learners whose enrollment is on a paid
# subscription or was paid for as a single (à la carte) purchase, by the learner or an organization; free learners are
# in neither of the last two. Summed per course run only, not per mode.
SALES_COUNT_FIELDS = ('b2b_count', 'b2c_count', 'subscription_count', 'alacarte_count')
SALES_MODEL_LABELS = (('b2b_count', 'B2B'), ('b2c_count', 'B2C'))
FUNDING_MODEL_LABELS = (('alacarte_count', 'À la carte'), ('subscription_count', 'Subscription'))
SUMMARY_META_FIELDS = (
    'catalog_course_title',
    'catalog_course',
    'start_time',
    'end_time',
    'pacing_type',
    'availability',
)
# Per course run values repeated on each mode row, so they are read once rather than summed.
COURSE_RUN_FIELDS = ('total_engagements',)


def _row_value(row, name):
    """Return a row value from dictionary rows produced by the Snowflake client."""
    if name in row:
        return row[name]
    return row[name.upper()]


def _count_value(row, name):
    """Return an integer count, treating missing nullable Snowflake counts as zero."""
    return int(_row_value(row, name) or 0)


def _optional_row_value(row, name):
    """Return a row value when present, otherwise None for defensive deduplication."""
    return row.get(name, row.get(name.upper()))


def _course_id(row):
    """Return the canonical course ID from a Snowflake row."""
    return get_response_course_id(_row_value(row, 'course_id'))


def _drop_legacy_rows_when_canonical_exists(rows, scope_fields):
    """Drop duplicate legacy rows while preserving specialized and invalid IDs."""
    rows = list(rows or [])
    canonical_keys = set()
    row_details = []

    for row in rows:
        raw_course_id = _row_value(row, 'course_id')
        try:
            canonical_course_id, legacy_course_id = get_course_id_variants(raw_course_id)
        except (InvalidKeyError, TypeError):
            row_details.append((row, raw_course_id, None, None, None))
            continue

        scope = tuple(_optional_row_value(row, field) for field in scope_fields)
        row_details.append((row, raw_course_id, canonical_course_id, legacy_course_id, scope))
        if legacy_course_id is not None and raw_course_id == canonical_course_id:
            canonical_keys.add((canonical_course_id, scope))

    return [
        row for row, raw_course_id, canonical_course_id, legacy_course_id, scope in row_details
        if not (legacy_course_id is not None and
                raw_course_id == legacy_course_id and
                (canonical_course_id, scope) in canonical_keys)
    ]


def _base_course_summary(course_id):
    """Return the default course summary shape used by the existing API."""
    summary = {
        'course_id': course_id,
        'created': None,
        'enrollment_modes': {},
    }
    summary.update({field: 0 for field in COUNT_FIELDS + SALES_COUNT_FIELDS})
    summary.update({field: None for field in COURSE_RUN_FIELDS})
    summary['enrollment_modes'].update({
        mode: {
            count_field: 0 for count_field in COUNT_FIELDS
        } for mode in enrollment_modes.ALL
    })
    return summary


def _model(summary, labels):
    """
    Return the label of the one count in `labels` the course run has learners in, Mixed when it has learners in both,
    or None when it has none.
    """
    present = [label for field, label in labels if summary[field] > 0]
    if len(present) > 1:
        return 'Mixed'
    return present[0] if present else None


def _programs_by_course(program_rows):
    """Return program IDs grouped by course ID."""
    programs = {}
    program_rows = _drop_legacy_rows_when_canonical_exists(program_rows, ('program_id',))
    for row in program_rows:
        programs.setdefault(_course_id(row), []).append(_row_value(row, 'program_id'))
    return programs


def _recent_counts_by_course(recent_rows):
    """Return recent enrollment counts keyed by course ID."""
    recent_rows = _drop_legacy_rows_when_canonical_exists(recent_rows, ('date',))
    return {
        _course_id(row): _count_value(row, 'count')
        for row in recent_rows or []
    }


def _engagement_rate(total_engagements, count):
    """Return engaged learners as a fraction of current enrollment, or None when it can't be computed."""
    if total_engagements is None or not count:
        return None
    return round(total_engagements / count, 4)


def _postprocess_course_summary(summary, exclude=None):
    """Apply existing course summary response compatibility rules."""
    modes = summary['enrollment_modes']
    prof_no_id_mode = modes.pop(enrollment_modes.PROFESSIONAL_NO_ID, {})
    prof_mode = modes[enrollment_modes.PROFESSIONAL]
    for count_key in COUNT_FIELDS:
        prof_mode[count_key] = prof_mode.get(count_key, 0) + prof_no_id_mode.pop(count_key, 0)

    summary['engagement_rate'] = _engagement_rate(summary['total_engagements'], summary['count'])

    if summary['availability'] == 'Starting Soon':
        summary['availability'] = 'Upcoming'

    for field in exclude or []:
        for mode in summary['enrollment_modes']:
            summary['enrollment_modes'][mode].pop(field, None)

    return summary


def map_course_summary_rows(summary_rows, program_rows=None, recent_rows=None, exclude=None):
    """Group course summary rows into one API item per course."""
    summary_rows = _drop_legacy_rows_when_canonical_exists(summary_rows, ('enrollment_mode',))
    rows = sorted(
        summary_rows or [],
        key=lambda row: (
            _course_id(row) or '',
            _row_value(row, 'enrollment_mode') or '',
        ),
    )
    programs = _programs_by_course(program_rows) if program_rows is not None else None
    recent_counts = _recent_counts_by_course(recent_rows) if recent_rows is not None else None
    summaries = []

    for course_id, group in groupby(rows, _course_id):
        summary = _base_course_summary(course_id)

        for row in group:
            for field in SUMMARY_META_FIELDS:
                summary[field] = _row_value(row, field)
            for field in COURSE_RUN_FIELDS:
                value = _optional_row_value(row, field)
                if value is not None:
                    summary[field] = int(value)

            mode = _row_value(row, 'enrollment_mode')
            summary['enrollment_modes'][mode] = {field: _count_value(row, field) for field in COUNT_FIELDS}
            created = _row_value(row, 'created')
            summary['created'] = max(created, summary['created']) if summary['created'] else created
            summary.update({
                field: summary[field] + _count_value(row, field)
                for field in COUNT_FIELDS + SALES_COUNT_FIELDS
            })

        summary['sales_model'] = _model(summary, SALES_MODEL_LABELS)
        summary['funding_model'] = _model(summary, FUNDING_MODEL_LABELS)

        if recent_counts is not None:
            summary['recent_count_change'] = summary['count'] - recent_counts.get(course_id, 0)

        if programs is not None:
            summary['programs'] = programs.get(course_id, [])

        summaries.append(_postprocess_course_summary(summary, exclude=exclude))

    return summaries
