"""Tests for Snowflake-backed Insights endpoint helpers."""

import datetime
import re
import sqlite3
from contextlib import nullcontext
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, override_settings
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey
from rest_framework.response import Response

from analytics_data_api.constants import country, enrollment_modes, genders
from analytics_data_api.insights_snowflake.client import fetch_all, get_qualified_table_name
from analytics_data_api.insights_snowflake.course_ids import (
    build_preferred_course_id_filter,
    build_unfiltered_course_id_filter,
    get_course_id_variants,
    get_response_course_id,
)
from analytics_data_api.insights_snowflake.mappers.activity import map_course_activity_weekly_rows
from analytics_data_api.insights_snowflake.mappers.course_summaries import map_course_summary_rows
from analytics_data_api.insights_snowflake.mappers.enrollment import (
    map_course_enrollment_daily_rows,
    map_course_enrollment_education_rows,
    map_course_enrollment_gender_rows,
    map_course_enrollment_location_rows,
    map_course_enrollment_mode_rows,
)
from analytics_data_api.insights_snowflake.mappers.performance import (
    map_course_problem_rows,
    map_problem_answer_distribution_rows,
)
from analytics_data_api.insights_snowflake.mappers.programs import map_program_metadata_rows
from analytics_data_api.insights_snowflake.mappers.videos import map_course_video_rows, map_video_timeline_rows
from analytics_data_api.insights_snowflake.queries.activity import get_course_activity_weekly_rows
from analytics_data_api.insights_snowflake.queries.course_summaries import (
    COURSE_ENGAGED_LEARNERS_DAILY_TABLE,
    COURSE_ENROLLMENT_DAILY_TABLE,
    COURSE_ENROLLMENT_MODE_DAILY_TABLE,
    COURSE_META_SUMMARY_ENROLLMENT_TABLE,
)
from analytics_data_api.insights_snowflake.queries.course_summaries import \
    COURSE_PROGRAM_METADATA_TABLE as COURSE_SUMMARY_PROGRAM_METADATA_TABLE
from analytics_data_api.insights_snowflake.queries.course_summaries import (
    get_course_enrollment_latest_date,
    get_course_range_engagement_rows,
    get_course_range_enrollment_rows,
    get_course_range_mode_enrollment_rows,
    get_course_recent_enrollment_rows,
    get_course_summary_program_rows,
    get_course_summary_rows,
)
from analytics_data_api.insights_snowflake.queries.enrollment import (
    COURSE_ENROLLMENT_EDUCATION_LEVEL_CURRENT_TABLE,
    COURSE_ENROLLMENT_GENDER_DAILY_TABLE,
    COURSE_ENROLLMENT_LOCATION_CURRENT_TABLE,
    get_course_enrollment_daily_rows,
    get_course_enrollment_education_rows,
    get_course_enrollment_gender_rows,
    get_course_enrollment_location_rows,
    get_course_enrollment_mode_rows,
)
from analytics_data_api.insights_snowflake.queries.performance import (
    PROBLEM_ANSWER_DISTRIBUTION_TABLE,
    get_course_problem_rows,
    get_problem_answer_distribution_rows,
)
from analytics_data_api.insights_snowflake.queries.programs import (
    COURSE_PROGRAM_METADATA_TABLE,
    get_program_metadata_rows,
)
from analytics_data_api.insights_snowflake.queries.videos import (
    VIDEO_TABLE,
    VIDEO_TIMELINE_TABLE,
    get_course_video_rows,
    get_video_timeline_rows,
)
from analytics_data_api.insights_snowflake.response_headers import (
    DATA_SOURCE_HEADER,
    DATA_SOURCE_SNOWFLAKE,
    InsightsDataSourceResponseMixin,
)
from analytics_data_api.insights_snowflake.service import (
    get_course_activity_weekly,
    get_course_enrollment,
    get_course_enrollment_education,
    get_course_enrollment_gender,
    get_course_enrollment_location,
    get_course_enrollment_mode,
    get_course_problems,
    get_course_summaries,
    get_course_videos,
    get_problem_answer_distribution,
    get_program_metadata,
    get_video_timeline,
    resolve_date_window,
)
from analytics_data_api.insights_snowflake.toggles import (
    COURSE_ACTIVITY_SNOWFLAKE_FLAG,
    ENGAGEMENT_SNOWFLAKE_FLAG,
    INSIGHTS_SNOWFLAKE_FLAG,
    is_course_activity_snowflake_enabled,
    is_engagement_snowflake_enabled,
    is_insights_snowflake_enabled,
    is_insights_snowflake_group_enabled,
)
from analytics_data_api.snowflake_client import (
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    SnowflakeConfigurationError,
    SnowflakeQueryTimeoutError,
)

COURSE_ID = 'course-v1:edX+DemoX+Demo_Course'
LEGACY_COURSE_ID = 'edX/DemoX/Demo_Course'
SECOND_COURSE_ID = 'course-v1:edX+DemoX+Demo_2014'
CCX_COURSE_ID = 'ccx-v1:edx+1.005x-CCX+rerun+ccx@15'
SECOND_LEGACY_COURSE_ID = 'edX/DemoX/Demo_2014'
BRANCH_COURSE_ID = 'course-v1:MITx+6.002x+2012+branch@draft'
BRANCH_LEGACY_COURSE_ID = 'MITx/6.002x/2012'
VERSION_COURSE_ID = 'course-v1:HarvardX+CS50+2015+version@519665f6223ebd6980884f2b'
VERSION_LEGACY_COURSE_ID = 'HarvardX/CS50/2015'
COURSE_ID_PARAMS = {
    'course_id_0_canonical': COURSE_ID,
    'course_id_0_legacy': LEGACY_COURSE_ID,
}


def select_course_rows(rows, course_ids):
    """Return the rows that the preferred course ID filter selects, run on SQLite.

    EQUAL_NULL and CONCAT behave like their Snowflake versions.
    """
    connection = sqlite3.connect(':memory:')
    connection.create_function(
        'EQUAL_NULL', 2, lambda left, right: left is right if left is None or right is None else left == right,
    )
    connection.create_function(
        'CONCAT', 2, lambda left, right: None if left is None or right is None else left + right,
    )
    connection.execute('CREATE TABLE course_rows (course_id TEXT, enrollment_mode TEXT)')
    connection.executemany('INSERT INTO course_rows VALUES (?, ?)', rows)
    course_filter, params = build_preferred_course_id_filter(
        'course_rows', 'course_id', course_ids, scope_columns=('enrollment_mode',),
    )
    sql = 'SELECT course_id, enrollment_mode FROM course_rows AS source {}'.format(course_filter)
    try:
        return set(connection.execute(re.sub(r'%\((\w+)\)s', r':\1', sql), params).fetchall())
    finally:
        connection.close()


class InsightsSnowflakeCourseIdTests(SimpleTestCase):
    """Cover canonical and legacy course identifier query handling."""

    def setUp(self):
        super().setUp()
        get_course_id_variants.cache_clear()

    def tearDown(self):
        get_course_id_variants.cache_clear()
        super().tearDown()

    def test_get_course_id_variants_normalizes_legacy_and_canonical_values(self):
        self.assertEqual(get_course_id_variants(COURSE_ID), (COURSE_ID, LEGACY_COURSE_ID))
        self.assertEqual(get_course_id_variants(LEGACY_COURSE_ID), (COURSE_ID, LEGACY_COURSE_ID))

    @patch('analytics_data_api.insights_snowflake.course_ids.CourseKey.from_string')
    def test_get_course_id_variants_falls_back_for_unrepresentable_legacy_values(self, mock_from_string):
        legacy_course_id = 'edX/Demo%20X/run'
        mock_from_string.side_effect = [
            Mock(org='edX', course='Demo%20X', run='run'),
            InvalidKeyError(CourseKey, legacy_course_id),
        ]

        self.assertEqual(get_course_id_variants(legacy_course_id), (legacy_course_id, None))

    def test_get_course_id_variants_preserves_specialized_course_keys(self):
        self.assertEqual(get_course_id_variants(CCX_COURSE_ID), (CCX_COURSE_ID, None))

    def test_get_course_id_variants_keeps_more_course_runs_than_the_old_cache_size(self):
        # Repeated passes over more course runs than the previous cache size (4096) parse each key only once.
        course_ids = ['course-v1:edX+Course{}+run'.format(index) for index in range(5000)]
        for _ in range(2):
            for course_id in course_ids:
                get_course_id_variants(course_id)

        self.assertEqual(get_course_id_variants.cache_info().misses, len(course_ids))

    def test_get_response_course_id_preserves_invalid_stored_values(self):
        self.assertIsNone(get_response_course_id(None))
        self.assertEqual(get_response_course_id('not-a-course-key'), 'not-a-course-key')

    def test_build_preferred_course_id_filter_without_course_ids_adds_no_filter(self):
        course_filter, params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY',
            'course_id',
            [],
        )

        self.assertEqual(course_filter, '')
        self.assertEqual(params, {})

    def test_build_preferred_course_id_filter_prefers_canonical_rows(self):
        course_filter, params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY',
            'course_id',
            [COURSE_ID, LEGACY_COURSE_ID],
        )

        self.assertEqual(course_filter.count('course_id_0_canonical'), 2)
        self.assertNotIn('course_id_1_canonical', course_filter)
        self.assertEqual(params, COURSE_ID_PARAMS)
        self.assertIn('NOT EXISTS', course_filter)

    def test_build_preferred_course_id_filter_scopes_canonical_preference(self):
        course_filter, _params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY',
            'course_id',
            [COURSE_ID],
            scope_columns=('"DATE"',),
        )

        self.assertIn('EQUAL_NULL(canonical_0."DATE", source."DATE")', course_filter)

    def test_build_preferred_course_id_filter_uses_null_safe_scope_comparison(self):
        course_filter, _params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_GENDER_DAILY',
            'course_id',
            [COURSE_ID],
            scope_columns=('gender',),
        )

        self.assertIn('EQUAL_NULL(canonical_0.gender, source.gender)', course_filter)

    def test_build_preferred_course_id_filter_does_not_convert_specialized_keys(self):
        course_filter, params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY',
            'course_id',
            [CCX_COURSE_ID],
        )

        self.assertIn('source.course_id = %(course_id_0_canonical)s', course_filter)
        self.assertNotIn('course_id_0_legacy', course_filter)
        self.assertEqual(params, {'course_id_0_canonical': CCX_COURSE_ID})

    def test_build_unfiltered_course_id_filter_prefers_canonical_rows(self):
        course_filter, _params = build_unfiltered_course_id_filter(
            'PROD.INSIGHTS.COURSE_META_SUMMARY_ENROLLMENT',
            'course_id',
            scope_columns=('enrollment_mode',),
        )

        self.assertIn("POSITION('/' IN source.course_id)", course_filter)
        self.assertIn("CONCAT('course-v1:', REPLACE(source.course_id, '/', '+'))", course_filter)
        self.assertIn('EQUAL_NULL(canonical.enrollment_mode, source.enrollment_mode)', course_filter)

    def test_build_preferred_course_id_filter_groups_multiple_clauses(self):
        course_filter, _params = build_preferred_course_id_filter(
            'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY',
            'course_id',
            [COURSE_ID, SECOND_COURSE_ID],
            prefix='AND',
        )

        self.assertTrue(course_filter.startswith('AND ('))
        self.assertTrue(course_filter.endswith(')'))
        self.assertIn('(source.course_id IN (%(course_id_0_canonical)s, %(course_id_1_canonical)s)', course_filter)
        self.assertEqual(course_filter.count('NOT EXISTS'), 1)

    def test_build_preferred_course_id_filter_prefers_canonical_rows_per_listed_course(self):
        rows = [
            (COURSE_ID, 'audit'),
            (COURSE_ID, None),
            (LEGACY_COURSE_ID, 'audit'),
            (LEGACY_COURSE_ID, None),
            (LEGACY_COURSE_ID, 'verified'),
            (SECOND_COURSE_ID, 'verified'),
            (SECOND_LEGACY_COURSE_ID, 'audit'),
            (SECOND_LEGACY_COURSE_ID, 'verified'),
            (BRANCH_COURSE_ID, 'audit'),
            (BRANCH_LEGACY_COURSE_ID, 'audit'),
            (BRANCH_LEGACY_COURSE_ID, 'verified'),
            ('course-v1:HarvardX+Other+2015', 'audit'),
            (None, 'audit'),
        ]

        selected = select_course_rows(rows, [COURSE_ID, SECOND_LEGACY_COURSE_ID, BRANCH_COURSE_ID, COURSE_ID])

        self.assertEqual(selected, {
            (COURSE_ID, 'audit'),
            (COURSE_ID, None),
            # The only legacy row of this course whose scope has no canonical row, NULL included.
            (LEGACY_COURSE_ID, 'verified'),
            (SECOND_COURSE_ID, 'verified'),
            # The canonical audit row belongs to another course, so this legacy row stays.
            (SECOND_LEGACY_COURSE_ID, 'audit'),
            (BRANCH_COURSE_ID, 'audit'),
            # The branch course is compared with its own canonical ID, not the plain course-v1 form.
            (BRANCH_LEGACY_COURSE_ID, 'verified'),
        })

    def test_build_preferred_course_id_filter_handles_lists_without_plain_courses(self):
        rows = [
            (CCX_COURSE_ID, 'audit'),
            (VERSION_COURSE_ID, 'audit'),
            (VERSION_LEGACY_COURSE_ID, 'audit'),
            (VERSION_LEGACY_COURSE_ID, 'verified'),
            (BRANCH_COURSE_ID, 'audit'),
            (BRANCH_LEGACY_COURSE_ID, 'verified'),
        ]

        with self.subTest('specialized and version keys'):
            self.assertEqual(select_course_rows(rows, [CCX_COURSE_ID, VERSION_COURSE_ID]), {
                (CCX_COURSE_ID, 'audit'),
                (VERSION_COURSE_ID, 'audit'),
                (VERSION_LEGACY_COURSE_ID, 'verified'),
            })
        with self.subTest('branch and version keys only'):
            self.assertEqual(select_course_rows(rows, [BRANCH_COURSE_ID, VERSION_COURSE_ID]), {
                (VERSION_COURSE_ID, 'audit'),
                (VERSION_LEGACY_COURSE_ID, 'verified'),
                (BRANCH_COURSE_ID, 'audit'),
                (BRANCH_LEGACY_COURSE_ID, 'verified'),
            })


VALID_CONFIG = {
    'ACCOUNT': 'edx.us-east-1',
    'USER': 'INSIGHTS_API_SERVICE_USER',
    'ROLE': 'INSIGHTS_API_SERVICE_ROLE',
    'WAREHOUSE': 'INSIGHTS_API_SERVICE',
    'DATABASE': 'PROD',
    'SCHEMA': 'INSIGHTS',
    'PRIVATE_KEY': '-----BEGIN PRIVATE KEY-----\\nkey\\n-----END PRIVATE KEY-----',
    'PRIVATE_KEY_PASSPHRASE': None,
}


class InsightsSnowflakeClientTests(SimpleTestCase):
    """Cover endpoint-safe Snowflake client helpers without real Snowflake calls."""

    @override_settings(INSIGHTS_SNOWFLAKE=VALID_CONFIG)
    def test_get_qualified_table_name(self):
        self.assertEqual(get_qualified_table_name('course_activity_weekly'), 'PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY')

    def test_fetch_all_rejects_non_select_sql(self):
        with self.assertRaisesRegex(SnowflakeConfigurationError, 'Only SELECT queries are allowed'):
            fetch_all('DELETE FROM PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY')

    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_returns_dictionary_rows_and_closes_resources(self, mock_connect_to_insights_snowflake):
        cursor = Mock()
        cursor.description = [('COURSE_ID',), ('ACTIVITY_COUNT',)]
        cursor.fetchall.return_value = [('course-v1:edX+DemoX+Demo_Course', 3)]
        connection = Mock()
        connection.cursor.return_value = cursor
        mock_connect_to_insights_snowflake.return_value = connection
        params = {'course_id': 'course-v1:edX+DemoX+Demo_Course'}

        rows = fetch_all('SELECT course_id, count FROM PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY', params)

        self.assertEqual(rows, [{'course_id': 'course-v1:edX+DemoX+Demo_Course', 'activity_count': 3}])
        cursor.execute.assert_called_once_with(
            'SELECT course_id, count FROM PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY',
            params,
            timeout=DEFAULT_QUERY_TIMEOUT_SECONDS,
        )
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    @patch('analytics_data_api.insights_snowflake.client.trace_snowflake_query')
    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_preserves_connection_error(
        self,
        mock_connect_to_insights_snowflake,
        mock_trace_snowflake_query,
    ):
        mock_connect_to_insights_snowflake.side_effect = RuntimeError('Snowflake unavailable')

        with self.assertRaisesRegex(RuntimeError, 'Snowflake unavailable'):
            fetch_all('SELECT 1', table_name='COURSE_ACTIVITY_WEEKLY')

        mock_trace_snowflake_query.assert_not_called()

    @patch('analytics_data_api.insights_snowflake.client.trace_snowflake_query')
    @patch('analytics_data_api.insights_snowflake.client.trace_snowflake_connection')
    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_traces_connection_before_query(
        self,
        mock_connect_to_insights_snowflake,
        mock_trace_snowflake_connection,
        mock_trace_snowflake_query,
    ):
        events = []

        def recording_context(name):
            context = MagicMock()
            context.__enter__.side_effect = lambda: events.append('{} enter'.format(name))
            context.__exit__.side_effect = lambda *_args: events.append('{} exit'.format(name)) or False
            return context

        mock_trace_snowflake_connection.return_value = recording_context('connection')
        mock_trace_snowflake_query.return_value = recording_context('query')
        cursor = Mock(description=[('COUNT',)])
        cursor.fetchall.return_value = [(3,)]
        connection = Mock()
        connection.cursor.return_value = cursor

        def connect_to_snowflake():
            events.append('connect')
            return connection

        def execute_query(*_args, **_kwargs):
            events.append('execute')

        mock_connect_to_insights_snowflake.side_effect = connect_to_snowflake
        cursor.execute.side_effect = execute_query

        self.assertEqual(fetch_all('SELECT COUNT(*) FROM table', table_name='TABLE'), [{'count': 3}])

        self.assertEqual(
            events,
            [
                'connection enter',
                'connect',
                'connection exit',
                'query enter',
                'execute',
                'query exit',
            ],
        )
        mock_trace_snowflake_connection.assert_called_once_with('TABLE')
        mock_trace_snowflake_query.assert_called_once_with('TABLE')

    @patch('analytics_data_api.insights_snowflake.client.trace_snowflake_query')
    @patch('analytics_data_api.insights_snowflake.client.trace_snowflake_connection')
    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_closes_resources_when_query_fails(
        self,
        mock_connect_to_insights_snowflake,
        mock_trace_snowflake_connection,
        mock_trace_snowflake_query,
    ):
        mock_trace_snowflake_connection.return_value = nullcontext()
        mock_trace_snowflake_query.return_value = nullcontext()
        cursor = Mock()
        cursor.execute.side_effect = RuntimeError('Snowflake query failed')
        connection = Mock()
        connection.cursor.return_value = cursor
        mock_connect_to_insights_snowflake.return_value = connection

        with self.assertRaisesRegex(RuntimeError, 'Snowflake query failed'):
            fetch_all('SELECT 1', table_name='TABLE')

        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    @override_settings(INSIGHTS_SNOWFLAKE={**VALID_CONFIG, 'QUERY_TIMEOUT_SECONDS': 15})
    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_uses_configured_query_timeout(self, mock_connect_to_insights_snowflake):
        cursor = Mock(description=[('COUNT',)])
        cursor.fetchall.return_value = [(3,)]
        mock_connect_to_insights_snowflake.return_value.cursor.return_value = cursor

        fetch_all('SELECT 1', table_name='TABLE')

        cursor.execute.assert_called_once_with('SELECT 1', {}, timeout=15)

    @patch('analytics_data_api.insights_snowflake.client.connect_to_insights_snowflake')
    def test_fetch_all_raises_timeout_error_when_snowflake_cancels_the_query(self, mock_connect_to_insights_snowflake):
        canceled = Exception('000604 (57014): SQL execution canceled')
        canceled.sqlstate = '57014'
        cursor = Mock()
        cursor.execute.side_effect = canceled
        connection = Mock()
        connection.cursor.return_value = cursor
        mock_connect_to_insights_snowflake.return_value = connection

        with self.assertRaisesRegex(SnowflakeQueryTimeoutError, 'Snowflake canceled the TABLE query') as context:
            fetch_all('SELECT 1', table_name='TABLE')

        self.assertIs(context.exception.__cause__, canceled)
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()


class InsightsSnowflakeActivityQueryTests(SimpleTestCase):
    """Cover course activity query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.activity.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.activity.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY')
    )
    def test_get_course_activity_weekly_rows_uses_latest_week_query_without_dates(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]

        rows = get_course_activity_weekly_rows('course-v1:edX+DemoX+Demo_Course')

        self.assertEqual(rows, [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('SELECT MAX(interval_end)', sql)
        self.assertIn('source.course_id = %(course_id_0_canonical)s', sql)
        self.assertIn('latest.course_id = %(course_id_0_canonical)s', sql)
        self.assertEqual(params, COURSE_ID_PARAMS)

    @patch('analytics_data_api.insights_snowflake.queries.activity.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.activity.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ACTIVITY_WEEKLY')
    )
    def test_get_course_activity_weekly_rows_uses_date_range_query_with_dates(self, mock_fetch_all):
        start_date = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        end_date = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)

        get_course_activity_weekly_rows(
            'course-v1:edX+DemoX+Demo_Course',
            start_date=start_date,
            end_date=end_date,
        )

        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('interval_start >= %(start_date)s', sql)
        self.assertIn('interval_end < %(end_date)s', sql)
        self.assertEqual(params, {
            **COURSE_ID_PARAMS,
            'start_date': start_date,
            'end_date': end_date,
        })


class InsightsSnowflakeEnrollmentQueryTests(SimpleTestCase):
    """Cover enrollment query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.enrollment.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.enrollment.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY')
    )
    def test_get_course_enrollment_daily_rows_uses_latest_date_query_without_dates(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]

        rows = get_course_enrollment_daily_rows('course-v1:edX+DemoX+Demo_Course')

        self.assertEqual(rows, [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('SELECT MAX("DATE")', sql)
        self.assertIn('source.course_id = %(course_id_0_canonical)s', sql)
        self.assertIn('latest.course_id = %(course_id_0_canonical)s', sql)
        self.assertEqual(params, COURSE_ID_PARAMS)

    @patch('analytics_data_api.insights_snowflake.queries.enrollment.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.enrollment.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_MODE_DAILY')
    )
    def test_get_course_enrollment_mode_rows_uses_date_range_query_with_dates(self, mock_fetch_all):
        start_date = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        end_date = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)

        get_course_enrollment_mode_rows(
            'course-v1:edX+DemoX+Demo_Course',
            start_date=start_date,
            end_date=end_date,
        )

        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('"DATE" >= %(start_date)s', sql)
        self.assertIn('"DATE" < %(end_date)s', sql)
        self.assertEqual(params, {
            **COURSE_ID_PARAMS,
            'start_date': start_date.date(),
            'end_date': end_date.date(),
        })

    @patch('analytics_data_api.insights_snowflake.queries.enrollment.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.enrollment.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY')
    )
    def test_get_course_enrollment_daily_rows_accepts_date_objects(self, mock_fetch_all):
        start_date = datetime.date(2014, 1, 1)
        end_date = datetime.date(2014, 1, 8)

        get_course_enrollment_daily_rows(
            'course-v1:edX+DemoX+Demo_Course',
            start_date=start_date,
            end_date=end_date,
        )

        _sql, params = mock_fetch_all.call_args[0]
        self.assertEqual(params, {
            **COURSE_ID_PARAMS,
            'start_date': start_date,
            'end_date': end_date,
        })

    @patch('analytics_data_api.insights_snowflake.queries.enrollment.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.enrollment.get_qualified_table_name')
    def test_enrollment_query_functions_use_expected_tables(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.ENROLLMENT_TABLE'
        course_id = 'course-v1:edX+DemoX+Demo_Course'

        query_functions = [
            (get_course_enrollment_education_rows, COURSE_ENROLLMENT_EDUCATION_LEVEL_CURRENT_TABLE, 'education_level'),
            (get_course_enrollment_gender_rows, COURSE_ENROLLMENT_GENDER_DAILY_TABLE, 'gender'),
            (get_course_enrollment_location_rows, COURSE_ENROLLMENT_LOCATION_CURRENT_TABLE, 'country_code'),
        ]

        for query_function, table, expected_column in query_functions:
            mock_get_table_name.reset_mock()
            _mock_fetch_all.reset_mock()

            query_function(course_id)

            mock_get_table_name.assert_called_once_with(table)
            sql, params = _mock_fetch_all.call_args[0]
            self.assertIn(expected_column, sql)
            self.assertEqual(params, COURSE_ID_PARAMS)


class InsightsSnowflakeCourseSummaryQueryTests(SimpleTestCase):
    """Cover course summary query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_META_SUMMARY_ENROLLMENT')
    )
    def test_get_course_summary_rows_uses_expected_table_without_ids(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]

        rows = get_course_summary_rows()

        self.assertEqual(rows, [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('FROM PROD.INSIGHTS.COURSE_META_SUMMARY_ENROLLMENT', sql)
        self.assertIn('total_engaged_learners AS total_engagements', sql)
        self.assertIn('b2b_count,', sql)
        self.assertIn('b2c_count,', sql)
        self.assertIn('subscription_count,', sql)
        self.assertIn('alacarte_count,', sql)
        self.assertNotIn('WHERE course_id IN', sql)
        self.assertIn("POSITION('/' IN source.course_id)", sql)
        self.assertEqual(params, {})

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name')
    def test_course_summary_query_functions_use_expected_tables(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.COURSE_SUMMARY_TABLE'
        course_ids = ['course-v1:edX+DemoX+Demo_Course', 'course-v1:edX+DemoX+Demo_2014']

        query_functions = [
            (get_course_summary_rows, COURSE_META_SUMMARY_ENROLLMENT_TABLE),
            (get_course_summary_program_rows, COURSE_SUMMARY_PROGRAM_METADATA_TABLE),
        ]

        for query_function, table in query_functions:
            mock_get_table_name.reset_mock()
            _mock_fetch_all.reset_mock()

            query_function(course_ids=course_ids)

            mock_get_table_name.assert_called_once_with(table)
            sql, params = _mock_fetch_all.call_args[0]
            self.assertIn('source.course_id IN (%(course_id_0_canonical)s, %(course_id_1_canonical)s)', sql)
            self.assertEqual(params, {
                'course_id_0_canonical': course_ids[0],
                'course_id_0_legacy': 'edX/DemoX/Demo_Course',
                'course_id_1_canonical': course_ids[1],
                'course_id_1_legacy': 'edX/DemoX/Demo_2014',
            })

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY')
    )
    def test_get_course_recent_enrollment_rows_accepts_datetime_recent_date(self, mock_fetch_all):
        recent_date = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)

        get_course_recent_enrollment_rows(
            course_ids=['course-v1:edX+DemoX+Demo_Course'],
            recent_date=recent_date,
        )

        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('FROM PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY', sql)
        self.assertIn('AND (source.course_id = %(course_id_0_canonical)s', sql)
        self.assertIn('EQUAL_NULL(canonical_0."DATE", source."DATE")', sql)
        self.assertEqual(params, {
            'recent_date': recent_date.date(),
            **COURSE_ID_PARAMS,
        })

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY')
    )
    def test_get_course_recent_enrollment_rows_groups_multiple_course_filters(self, mock_fetch_all):
        recent_date = datetime.date(2014, 1, 1)

        get_course_recent_enrollment_rows(
            course_ids=[COURSE_ID, SECOND_COURSE_ID],
            recent_date=recent_date,
        )

        sql, _params = mock_fetch_all.call_args[0]
        self.assertIn('WHERE "DATE" = %(recent_date)s\nAND (', sql)
        self.assertIn('\nAND (source.course_id IN (%(course_id_0_canonical)s, %(course_id_1_canonical)s)', sql)
        self.assertTrue(sql.split('ORDER BY')[0].rstrip().endswith('))'))

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name')
    def test_get_course_recent_enrollment_rows_uses_expected_table(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY'
        recent_date = datetime.date(2014, 1, 1)

        get_course_recent_enrollment_rows(recent_date=recent_date)

        mock_get_table_name.assert_called_once_with(COURSE_ENROLLMENT_DAILY_TABLE)
        sql, params = _mock_fetch_all.call_args[0]
        self.assertNotIn('AND course_id IN', sql)
        self.assertIn("POSITION('/' IN source.course_id)", sql)
        self.assertEqual(params, {'recent_date': recent_date})


class InsightsSnowflakeProgramQueryTests(SimpleTestCase):
    """Cover program metadata query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.programs.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.programs.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_PROGRAM_METADATA')
    )
    def test_get_program_metadata_rows_uses_expected_table_without_ids(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'program_id': 'program-1'}]

        rows = get_program_metadata_rows()

        self.assertEqual(rows, [{'program_id': 'program-1'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('FROM PROD.INSIGHTS.COURSE_PROGRAM_METADATA', sql)
        self.assertNotIn('WHERE program_id IN', sql)
        self.assertEqual(params, {})

    @patch('analytics_data_api.insights_snowflake.queries.programs.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.programs.get_qualified_table_name')
    def test_get_program_metadata_rows_filters_program_ids(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.COURSE_PROGRAM_METADATA'
        program_ids = ['program-1', 'program-2']

        get_program_metadata_rows(program_ids=program_ids)

        mock_get_table_name.assert_called_once_with(COURSE_PROGRAM_METADATA_TABLE)
        sql, params = _mock_fetch_all.call_args[0]
        self.assertIn('WHERE program_id IN (%(program_id_0)s, %(program_id_1)s)', sql)
        self.assertEqual(params, {
            'program_id_0': program_ids[0],
            'program_id_1': program_ids[1],
        })


class InsightsSnowflakeVideoQueryTests(SimpleTestCase):
    """Cover video query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.videos.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.videos.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.VIDEO')
    )
    def test_get_course_video_rows_uses_expected_table(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'pipeline_video_id': 'video-1'}]
        course_id = 'course-v1:edX+DemoX+Demo_Course'

        rows = get_course_video_rows(course_id)

        self.assertEqual(rows, [{'pipeline_video_id': 'video-1'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('FROM PROD.INSIGHTS.VIDEO', sql)
        self.assertIn('courserun_key AS course_id', sql)
        self.assertIn('source.courserun_key = %(course_id_0_canonical)s', sql)
        self.assertEqual(params, COURSE_ID_PARAMS)

    @patch('analytics_data_api.insights_snowflake.queries.videos.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.videos.get_qualified_table_name')
    def test_video_query_functions_use_expected_tables(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.VIDEO_TABLE'

        get_course_video_rows('course-v1:edX+DemoX+Demo_Course')

        mock_get_table_name.assert_called_once_with(VIDEO_TABLE)
        sql, params = _mock_fetch_all.call_args[0]
        self.assertIn('ORDER BY pipeline_video_id', sql)
        self.assertEqual(params, COURSE_ID_PARAMS)

        mock_get_table_name.reset_mock()
        _mock_fetch_all.reset_mock()

        get_video_timeline_rows('video-1')

        mock_get_table_name.assert_called_once_with(VIDEO_TIMELINE_TABLE)
        sql, params = _mock_fetch_all.call_args[0]
        self.assertIn('WHERE pipeline_video_id = %(video_id)s', sql)
        self.assertIn('ORDER BY segment', sql)
        self.assertEqual(params, {'video_id': 'video-1'})


class InsightsSnowflakePerformanceQueryTests(SimpleTestCase):
    """Cover performance query construction with mocked Snowflake execution."""

    @patch('analytics_data_api.insights_snowflake.queries.performance.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.performance.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.PROBLEM_ANSWER_DISTRIBUTION')
    )
    def test_get_course_problem_rows_uses_expected_table(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'module_id': 'problem-1'}]
        course_id = 'course-v1:edX+DemoX+Demo_Course'

        rows = get_course_problem_rows(course_id)

        self.assertEqual(rows, [{'module_id': 'problem-1'}])
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('FROM PROD.INSIGHTS.PROBLEM_ANSWER_DISTRIBUTION', sql)
        self.assertIn('LISTAGG(DISTINCT part_id', sql)
        self.assertIn('source.course_id = %(course_id_0_canonical)s', sql)
        self.assertEqual(params, COURSE_ID_PARAMS)

    @patch('analytics_data_api.insights_snowflake.queries.performance.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.performance.get_qualified_table_name')
    def test_get_problem_answer_distribution_rows_uses_expected_table(self, mock_get_table_name, _mock_fetch_all):
        mock_get_table_name.return_value = 'PROD.INSIGHTS.PROBLEM_ANSWER_DISTRIBUTION'
        problem_id = 'i4x://edX/DemoX/problem/Test'

        get_problem_answer_distribution_rows(problem_id)

        mock_get_table_name.assert_called_once_with(PROBLEM_ANSWER_DISTRIBUTION_TABLE)
        sql, params = _mock_fetch_all.call_args[0]
        self.assertIn('answer_value_text', sql)
        self.assertIn('first_response_count', sql)
        self.assertIn('last_response_count', sql)
        self.assertIn('WHERE module_id = %(problem_id)s', sql)
        self.assertIn('ORDER BY part_id, value_id, variant', sql)
        self.assertEqual(params, {'problem_id': problem_id})


class InsightsSnowflakeActivityMapperTests(SimpleTestCase):
    """Cover Snowflake activity row mapping into the existing API shape."""

    def test_map_course_activity_weekly_rows_pivots_activity_labels(self):
        interval_start = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        interval_end = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)
        created = datetime.datetime(2014, 1, 9, tzinfo=datetime.timezone.utc)
        later_created = datetime.datetime(2014, 1, 10, tzinfo=datetime.timezone.utc)

        rows = [
            {
                'course_id': 'edX/DemoX/Demo_Course',
                'interval_start': interval_start,
                'interval_end': interval_end,
                'activity_label': 'PLAYED_VIDEO',
                'activity_count': 400,
                'created': later_created,
            },
            {
                'course_id': 'edX/DemoX/Demo_Course',
                'interval_start': interval_start,
                'interval_end': interval_end,
                'activity_label': 'ACTIVE',
                'activity_count': 300,
                'created': created,
            },
        ]

        self.assertEqual(map_course_activity_weekly_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'interval_start': interval_start,
            'interval_end': interval_end,
            'created': later_created,
            'played_video': 400,
            'any': 300,
        }])

    def test_map_course_activity_weekly_rows_accepts_uppercase_snowflake_keys(self):
        interval_start = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        interval_end = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)
        created = datetime.datetime(2014, 1, 9, tzinfo=datetime.timezone.utc)

        rows = [{
            'COURSE_ID': 'course-v1:edX+DemoX+Demo_Course',
            'INTERVAL_START': interval_start,
            'INTERVAL_END': interval_end,
            'ACTIVITY_LABEL': 'ACTIVE',
            'ACTIVITY_COUNT': 300,
            'CREATED': created,
        }]

        self.assertEqual(map_course_activity_weekly_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'interval_start': interval_start,
            'interval_end': interval_end,
            'created': created,
            'any': 300,
        }])

    def test_map_course_activity_weekly_rows_preserves_invalid_stored_ids(self):
        interval_start = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        interval_end = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)
        created = datetime.datetime(2014, 1, 9, tzinfo=datetime.timezone.utc)

        rows = [{
            'course_id': None,
            'interval_start': interval_start,
            'interval_end': interval_end,
            'activity_label': 'ACTIVE',
            'activity_count': 1,
            'created': created,
        }]

        self.assertEqual(map_course_activity_weekly_rows(rows)[0]['course_id'], None)


class InsightsSnowflakeEnrollmentMapperTests(SimpleTestCase):
    """Cover Snowflake enrollment row mapping into the existing API shapes."""

    def test_map_course_enrollment_daily_rows_accepts_uppercase_snowflake_keys(self):
        date = datetime.date(2014, 1, 1)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'COURSE_ID': 'edX/DemoX/Demo_Course',
            'DATE': date,
            'COUNT': 203,
            'CREATED': created,
        }]

        self.assertEqual(map_course_enrollment_daily_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'date': date,
            'count': 203,
            'created': created,
        }])

    def test_map_course_enrollment_education_rows(self):
        date = datetime.date(2014, 1, 1)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'date': date,
            'education_level': 'bachelors',
            'count': 25,
            'created': created,
        }]

        self.assertEqual(map_course_enrollment_education_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'date': date,
            'education_level': 'bachelors',
            'count': 25,
            'created': created,
        }])

    def test_map_course_enrollment_daily_rows_preserves_invalid_stored_ids(self):
        rows = [{
            'course_id': 'not-a-course-key',
            'date': datetime.date(2014, 1, 1),
            'count': 1,
            'created': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }]

        self.assertEqual(map_course_enrollment_daily_rows(rows)[0]['course_id'], 'not-a-course-key')

    def test_map_course_enrollment_mode_rows_pivots_modes(self):
        date = datetime.date(2014, 1, 1)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        later_created = datetime.datetime(2014, 1, 3, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'mode': enrollment_modes.PROFESSIONAL_NO_ID,
                'count': 3,
                'cumulative_count': 7,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'mode': enrollment_modes.PROFESSIONAL,
                'count': 4,
                'cumulative_count': 8,
                'created': later_created,
            },
        ]

        self.assertEqual(map_course_enrollment_mode_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'date': date,
            'created': later_created,
            enrollment_modes.PROFESSIONAL: 7,
            'count': 7,
            'cumulative_count': 15,
        }])

    def test_map_course_enrollment_gender_rows_pivots_genders(self):
        date = datetime.date(2014, 1, 1)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'gender': 'f',
                'count': 3,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'gender': None,
                'count': 4,
                'created': created,
            },
        ]

        self.assertEqual(map_course_enrollment_gender_rows(rows), [{
            'course_id': 'course-v1:edX+DemoX+Demo_Course',
            'date': date,
            'created': created,
            genders.MALE: 0,
            genders.FEMALE: 3,
            genders.OTHER: 0,
            genders.UNKNOWN: 4,
        }])

    def test_map_course_enrollment_location_rows_groups_unknown_countries(self):
        date = datetime.date(2014, 1, 1)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'country_code': '',
                'count': 3,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'country_code': None,
                'count': 4,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'country_code': 'US',
                'count': 5,
                'created': created,
            },
        ]

        mapped_rows = map_course_enrollment_location_rows(rows)

        self.assertEqual(len(mapped_rows), 2)
        self.assertEqual(mapped_rows[0].country.name, country.UNKNOWN_COUNTRY_CODE)
        self.assertEqual(mapped_rows[0].count, 7)
        self.assertEqual(mapped_rows[1].country.alpha2, 'US')
        self.assertEqual(mapped_rows[1].count, 5)

    def test_map_course_enrollment_location_rows_groups_unsorted_dates(self):
        date = datetime.date(2014, 1, 1)
        next_date = datetime.date(2014, 1, 2)
        created = datetime.datetime(2014, 1, 3, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'country_code': 'US',
                'count': 3,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': next_date,
                'country_code': 'US',
                'count': 4,
                'created': created,
            },
            {
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'date': date,
                'country_code': 'US',
                'count': 5,
                'created': created,
            },
        ]

        mapped_rows = map_course_enrollment_location_rows(rows)

        self.assertEqual(len(mapped_rows), 2)
        self.assertEqual(mapped_rows[0].date, date)
        self.assertEqual(mapped_rows[0].count, 8)
        self.assertEqual(mapped_rows[1].date, next_date)
        self.assertEqual(mapped_rows[1].count, 4)


class InsightsSnowflakeProgramMapperTests(SimpleTestCase):
    """Cover Snowflake program rows mapping into the existing API shape."""

    def test_map_program_metadata_rows_groups_courses_and_accepts_uppercase_keys(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        later_created = datetime.datetime(2014, 1, 3, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'PROGRAM_ID': 'program-1',
                'PROGRAM_TYPE': 'Demo',
                'PROGRAM_TITLE': 'Test',
                'COURSE_ID': 'course-v1:edX+DemoX+Demo_2014',
                'CREATED': created,
            },
            {
                'PROGRAM_ID': 'program-1',
                'PROGRAM_TYPE': 'Demo',
                'PROGRAM_TITLE': 'Test',
                'COURSE_ID': 'course-v1:edX+DemoX+Demo_Course',
                'CREATED': later_created,
            },
        ]

        self.assertEqual(map_program_metadata_rows(rows), [{
            'program_id': 'program-1',
            'program_type': 'Demo',
            'program_title': 'Test',
            'created': later_created,
            'course_ids': [
                'course-v1:edX+DemoX+Demo_2014',
                'course-v1:edX+DemoX+Demo_Course',
            ],
        }])

    def test_map_program_metadata_rows_handles_null_sort_values(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [
            {
                'program_id': 'program-1',
                'program_type': 'Demo',
                'program_title': 'Test',
                'course_id': 'course-v1:edX+DemoX+Demo_Course',
                'created': created,
            },
            {
                'program_id': 'program-1',
                'program_type': 'Demo',
                'program_title': 'Test',
                'course_id': None,
                'created': created,
            },
        ]

        self.assertEqual(map_program_metadata_rows(rows), [{
            'program_id': 'program-1',
            'program_type': 'Demo',
            'program_title': 'Test',
            'created': created,
            'course_ids': [
                None,
                'course-v1:edX+DemoX+Demo_Course',
            ],
        }])


class InsightsSnowflakeCourseSummaryMapperTests(SimpleTestCase):
    """Cover Snowflake course summary rows mapping into the existing API shape."""

    def test_map_course_summary_rows_merges_modes_programs_and_recent_counts(self):
        course_id = 'course-v1:edX+DemoX+Demo_Course'
        start_time = datetime.datetime(2016, 10, 11, tzinfo=datetime.timezone.utc)
        end_time = datetime.datetime(2016, 12, 18, tzinfo=datetime.timezone.utc)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        later_created = datetime.datetime(2014, 1, 3, tzinfo=datetime.timezone.utc)
        summary_rows = [
            {
                'COURSE_ID': course_id,
                'CATALOG_COURSE_TITLE': 'Title',
                'CATALOG_COURSE': 'Catalog',
                'START_TIME': start_time,
                'END_TIME': end_time,
                'PACING_TYPE': 'instructor',
                'AVAILABILITY': 'Starting Soon',
                'ENROLLMENT_MODE': enrollment_modes.PROFESSIONAL_NO_ID,
                'COUNT': 3,
                'CUMULATIVE_COUNT': 7,
                'COUNT_CHANGE_7_DAYS': 1,
                'PASSING_USERS': None,
                'B2B_COUNT': 1,
                'B2C_COUNT': 2,
                'SUBSCRIPTION_COUNT': 0,
                'ALACARTE_COUNT': 1,
                'CREATED': created,
            },
            {
                'COURSE_ID': course_id,
                'CATALOG_COURSE_TITLE': 'Title',
                'CATALOG_COURSE': 'Catalog',
                'START_TIME': start_time,
                'END_TIME': end_time,
                'PACING_TYPE': 'instructor',
                'AVAILABILITY': 'Starting Soon',
                'ENROLLMENT_MODE': enrollment_modes.PROFESSIONAL,
                'COUNT': 4,
                'CUMULATIVE_COUNT': 8,
                'COUNT_CHANGE_7_DAYS': 2,
                'PASSING_USERS': 6,
                'B2B_COUNT': 0,
                'B2C_COUNT': 4,
                'SUBSCRIPTION_COUNT': 2,
                'ALACARTE_COUNT': 1,
                'CREATED': later_created,
            },
        ]
        program_rows = [
            {
                'course_id': LEGACY_COURSE_ID,
                'program_id': 'program-1',
            },
            {
                'course_id': course_id,
                'program_id': 'program-1',
            },
        ]
        recent_rows = [
            {
                'course_id': LEGACY_COURSE_ID,
                'count': 2,
                'date': datetime.date(2014, 1, 1),
            },
            {
                'course_id': course_id,
                'count': 2,
                'date': datetime.date(2014, 1, 1),
            },
        ]

        mapped_rows = map_course_summary_rows(
            summary_rows,
            program_rows=program_rows,
            recent_rows=recent_rows,
            exclude=['passing_users'],
        )

        self.assertEqual(len(mapped_rows), 1)
        summary = mapped_rows[0]
        self.assertEqual(summary['course_id'], course_id)
        self.assertEqual(summary['availability'], 'Upcoming')
        self.assertEqual(summary['created'], later_created)
        self.assertEqual(summary['count'], 7)
        self.assertEqual(summary['cumulative_count'], 15)
        self.assertEqual(summary['count_change_7_days'], 3)
        self.assertEqual(summary['passing_users'], 6)
        self.assertEqual(summary['b2b_count'], 1)
        self.assertEqual(summary['b2c_count'], 6)
        self.assertEqual(summary['sales_model'], 'Mixed')
        self.assertEqual(summary['subscription_count'], 2)
        self.assertEqual(summary['alacarte_count'], 2)
        self.assertEqual(summary['funding_model'], 'Mixed')
        self.assertEqual(summary['recent_count_change'], 5)
        self.assertEqual(summary['programs'], ['program-1'])
        self.assertNotIn(enrollment_modes.PROFESSIONAL_NO_ID, summary['enrollment_modes'])
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.PROFESSIONAL]['count'], 7)
        self.assertNotIn('passing_users', summary['enrollment_modes'][enrollment_modes.PROFESSIONAL])
        self.assertNotIn('b2b_count', summary['enrollment_modes'][enrollment_modes.PROFESSIONAL])
        self.assertNotIn('alacarte_count', summary['enrollment_modes'][enrollment_modes.PROFESSIONAL])

    def test_map_course_summary_rows_deduplicates_unfiltered_mixed_format_rows(self):
        row = {
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Available Now',
            'ENROLLMENT_MODE': 'audit',
            'COUNT': 10,
            'CUMULATIVE_COUNT': 10,
            'COUNT_CHANGE_7_DAYS': 1,
            'PASSING_USERS': 2,
            'B2B_COUNT': 0,
            'B2C_COUNT': 10,
            'SUBSCRIPTION_COUNT': 0,
            'ALACARTE_COUNT': 2,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }
        canonical_row = dict(row, COURSE_ID=COURSE_ID)
        legacy_row = dict(row, COURSE_ID=LEGACY_COURSE_ID)

        mapped_rows = map_course_summary_rows([canonical_row, legacy_row])

        self.assertEqual(len(mapped_rows), 1)
        self.assertEqual(mapped_rows[0]['course_id'], COURSE_ID)
        self.assertEqual(mapped_rows[0]['count'], 10)
        self.assertEqual(mapped_rows[0]['enrollment_modes']['audit']['count'], 10)

    def test_map_course_summary_rows_preserves_invalid_stored_ids(self):
        row = {
            'COURSE_ID': None,
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Available Now',
            'ENROLLMENT_MODE': 'audit',
            'COUNT': 1,
            'CUMULATIVE_COUNT': 1,
            'COUNT_CHANGE_7_DAYS': 0,
            'PASSING_USERS': 0,
            'B2B_COUNT': 0,
            'B2C_COUNT': 1,
            'SUBSCRIPTION_COUNT': 0,
            'ALACARTE_COUNT': 0,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }

        mapped_rows = map_course_summary_rows([row])

        self.assertEqual(mapped_rows[0]['course_id'], None)

    def test_map_course_summary_rows_preserves_ccx_course_ids(self):
        row = {
            'COURSE_ID': CCX_COURSE_ID,
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Available Now',
            'ENROLLMENT_MODE': 'audit',
            'COUNT': 1,
            'CUMULATIVE_COUNT': 1,
            'COUNT_CHANGE_7_DAYS': 0,
            'PASSING_USERS': 0,
            'B2B_COUNT': 0,
            'B2C_COUNT': 1,
            'SUBSCRIPTION_COUNT': 0,
            'ALACARTE_COUNT': 0,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }

        mapped_rows = map_course_summary_rows([row])

        self.assertEqual(mapped_rows[0]['course_id'], CCX_COURSE_ID)

    def test_map_course_summary_rows_handles_null_sort_values(self):
        course_id = 'course-v1:edX+DemoX+Demo_Course'
        start_time = datetime.datetime(2016, 10, 11, tzinfo=datetime.timezone.utc)
        end_time = datetime.datetime(2016, 12, 18, tzinfo=datetime.timezone.utc)
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        summary_rows = [
            {
                'course_id': course_id,
                'catalog_course_title': 'Title',
                'catalog_course': 'Catalog',
                'start_time': start_time,
                'end_time': end_time,
                'pacing_type': 'instructor',
                'availability': 'Current',
                'enrollment_mode': enrollment_modes.PROFESSIONAL,
                'count': 4,
                'cumulative_count': 8,
                'count_change_7_days': 2,
                'passing_users': 6,
                'b2b_count': 4,
                'b2c_count': 0,
                'subscription_count': 4,
                'alacarte_count': 0,
                'created': created,
            },
            {
                'course_id': course_id,
                'catalog_course_title': 'Title',
                'catalog_course': 'Catalog',
                'start_time': start_time,
                'end_time': end_time,
                'pacing_type': 'instructor',
                'availability': 'Current',
                'enrollment_mode': None,
                'count': 3,
                'cumulative_count': 7,
                'count_change_7_days': 1,
                'passing_users': 0,
                'b2b_count': 0,
                'b2c_count': 3,
                'subscription_count': 0,
                'alacarte_count': 0,
                'created': created,
            },
        ]

        mapped_rows = map_course_summary_rows(summary_rows)

        self.assertEqual(len(mapped_rows), 1)
        self.assertEqual(mapped_rows[0]['count'], 7)
        self.assertEqual(mapped_rows[0]['enrollment_modes'][enrollment_modes.PROFESSIONAL]['count'], 4)

    def _engagement_row(self, enrollment_mode, count, total_engagements):
        """Return a course summary row carrying the per course run total_engagements value."""
        return {
            'COURSE_ID': COURSE_ID,
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Current',
            'ENROLLMENT_MODE': enrollment_mode,
            'COUNT': count,
            'CUMULATIVE_COUNT': count,
            'COUNT_CHANGE_7_DAYS': 0,
            'PASSING_USERS': 0,
            'B2B_COUNT': 0,
            'B2C_COUNT': count,
            'SUBSCRIPTION_COUNT': 0,
            'ALACARTE_COUNT': 0,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
            'TOTAL_ENGAGEMENTS': total_engagements,
        }

    def test_map_course_summary_rows_reads_total_engagements_once_per_course_run(self):
        summary_rows = [
            self._engagement_row(enrollment_modes.AUDIT, 300, 43),
            self._engagement_row(enrollment_modes.VERIFIED, 200, 43),
        ]

        summary = map_course_summary_rows(summary_rows)[0]

        self.assertEqual(summary['count'], 500)
        self.assertEqual(summary['total_engagements'], 43)
        self.assertEqual(summary['engagement_rate'], 0.086)
        for mode_counts in summary['enrollment_modes'].values():
            self.assertNotIn('total_engagements', mode_counts)

    def test_map_course_summary_rows_rounds_engagement_rate(self):
        summary = map_course_summary_rows([self._engagement_row(enrollment_modes.AUDIT, 3, 1)])[0]

        self.assertEqual(summary['engagement_rate'], 0.3333)

    def test_map_course_summary_rows_engagement_rate_is_none_without_enrollment(self):
        summary = map_course_summary_rows([self._engagement_row(enrollment_modes.AUDIT, 0, 0)])[0]

        self.assertEqual(summary['total_engagements'], 0)
        self.assertIsNone(summary['engagement_rate'])

    def test_map_course_summary_rows_engagement_rate_can_exceed_one(self):
        # Engaged learners include those who have since unenrolled, so they can outnumber current enrollment.
        summary = map_course_summary_rows([self._engagement_row(enrollment_modes.AUDIT, 20, 30)])[0]

        self.assertEqual(summary['engagement_rate'], 1.5)

    def test_map_course_summary_rows_engagement_is_none_for_pre_2018_runs(self):
        # The warehouse returns null for course runs that started before completion data exists.
        summary_rows = [
            self._engagement_row(enrollment_modes.AUDIT, 300, None),
            self._engagement_row(enrollment_modes.VERIFIED, 200, None),
        ]

        summary = map_course_summary_rows(summary_rows)[0]

        self.assertEqual(summary['count'], 500)
        self.assertIsNone(summary['total_engagements'])
        self.assertIsNone(summary['engagement_rate'])

    def test_map_course_summary_rows_engagement_is_none_when_column_is_missing(self):
        row = self._engagement_row(enrollment_modes.AUDIT, 10, None)
        row.pop('TOTAL_ENGAGEMENTS')

        summary = map_course_summary_rows([row])[0]

        self.assertIsNone(summary['total_engagements'])
        self.assertIsNone(summary['engagement_rate'])

    def test_map_course_summary_rows_engagement_rate_is_zero_without_engaged_learners(self):
        # 0 engaged learners is data (rate 0.0), unlike null for pre-2018 runs.
        summary = map_course_summary_rows([self._engagement_row(enrollment_modes.AUDIT, 10, 0)])[0]

        self.assertEqual(summary['total_engagements'], 0)
        self.assertEqual(summary['engagement_rate'], 0.0)

    def test_map_course_summary_rows_sets_sales_model(self):
        row = {
            'COURSE_ID': COURSE_ID,
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Current',
            'ENROLLMENT_MODE': 'audit',
            'CUMULATIVE_COUNT': 10,
            'COUNT_CHANGE_7_DAYS': 0,
            'PASSING_USERS': 0,
            'SUBSCRIPTION_COUNT': 0,
            'ALACARTE_COUNT': 0,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }
        cases = (
            (5, 0, 'B2B'),
            (0, 3, 'B2C'),
            (2, 1, 'Mixed'),
            (0, 0, None),
        )

        for b2b_count, b2c_count, sales_model in cases:
            with self.subTest(b2b_count=b2b_count, b2c_count=b2c_count):
                mapped_rows = map_course_summary_rows([
                    dict(row, COUNT=b2b_count + b2c_count, B2B_COUNT=b2b_count, B2C_COUNT=b2c_count),
                ])

                self.assertEqual(mapped_rows[0]['b2b_count'], b2b_count)
                self.assertEqual(mapped_rows[0]['b2c_count'], b2c_count)
                self.assertEqual(mapped_rows[0]['sales_model'], sales_model)

    def test_map_course_summary_rows_sets_funding_model(self):
        # Free learners are in neither count, so a course with learners can still have no funding model.
        row = {
            'COURSE_ID': COURSE_ID,
            'CATALOG_COURSE_TITLE': 'Title',
            'CATALOG_COURSE': 'Catalog',
            'START_TIME': None,
            'END_TIME': None,
            'PACING_TYPE': 'instructor',
            'AVAILABILITY': 'Current',
            'ENROLLMENT_MODE': 'verified',
            'COUNT': 10,
            'CUMULATIVE_COUNT': 10,
            'COUNT_CHANGE_7_DAYS': 0,
            'PASSING_USERS': 0,
            'B2B_COUNT': 0,
            'B2C_COUNT': 10,
            'CREATED': datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc),
        }
        cases = (
            (5, 0, 'Subscription'),
            (0, 3, 'À la carte'),
            (2, 1, 'Mixed'),
            (0, 0, None),
        )

        for subscription_count, alacarte_count, funding_model in cases:
            with self.subTest(subscription_count=subscription_count, alacarte_count=alacarte_count):
                mapped_rows = map_course_summary_rows([
                    dict(row, SUBSCRIPTION_COUNT=subscription_count, ALACARTE_COUNT=alacarte_count),
                ])

                self.assertEqual(mapped_rows[0]['subscription_count'], subscription_count)
                self.assertEqual(mapped_rows[0]['alacarte_count'], alacarte_count)
                self.assertEqual(mapped_rows[0]['funding_model'], funding_model)


class InsightsSnowflakeVideoMapperTests(SimpleTestCase):
    """Cover Snowflake video rows mapping into the existing API shapes."""

    def test_map_course_video_rows_accepts_uppercase_snowflake_keys(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'PIPELINE_VIDEO_ID': 'video-1',
            'ENCODED_MODULE_ID': 'i4x-test-video-1',
            'DURATION': 100,
            'SEGMENT_LENGTH': 5,
            'USERS_AT_START': 50,
            'USERS_AT_END': 10,
            'CREATED': created,
        }]

        self.assertEqual(map_course_video_rows(rows), [{
            'pipeline_video_id': 'video-1',
            'encoded_module_id': 'i4x-test-video-1',
            'duration': 100,
            'segment_length': 5,
            'users_at_start': 50,
            'users_at_end': 10,
            'created': created,
        }])

    def test_map_video_timeline_rows(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'segment': 0,
            'num_users': 50,
            'num_views': 100,
            'created': created,
        }]

        self.assertEqual(map_video_timeline_rows(rows), [{
            'segment': 0,
            'num_users': 50,
            'num_views': 100,
            'created': created,
        }])


class InsightsSnowflakePerformanceMapperTests(SimpleTestCase):
    """Cover Snowflake performance row mapping into the existing API shapes."""

    def test_map_course_problem_rows_accepts_uppercase_snowflake_keys(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'MODULE_ID': 'i4x://test/problem/1',
            'TOTAL_SUBMISSIONS': 150,
            'CORRECT_SUBMISSIONS': 50,
            'PART_IDS': 'part-1,part-2',
            'CREATED': created,
        }]

        self.assertEqual(map_course_problem_rows(rows), [{
            'module_id': 'i4x://test/problem/1',
            'total_submissions': 150,
            'correct_submissions': 50,
            'part_ids': ['part-1', 'part-2'],
            'created': created,
        }])

    def test_map_problem_answer_distribution_rows_returns_first_last_model_instances(self):
        created = datetime.datetime(2014, 1, 2, tzinfo=datetime.timezone.utc)
        rows = [{
            'COURSE_ID': 'course-v1:edX+DemoX+Demo_Course',
            'MODULE_ID': 'i4x://test/problem/1',
            'PART_ID': 'part-1',
            'CORRECT': True,
            'VALUE_ID': 'choice-1',
            'ANSWER_VALUE_TEXT': 'Answer 1',
            'VARIANT': 123,
            'PROBLEM_DISPLAY_NAME': 'Test Problem',
            'QUESTION_TEXT': 'Question Text',
            'FIRST_RESPONSE_COUNT': 2,
            'LAST_RESPONSE_COUNT': 3,
            'CREATED': created,
        }]

        mapped_rows = map_problem_answer_distribution_rows(rows)

        self.assertEqual(len(mapped_rows), 1)
        mapped_row = mapped_rows[0]
        self.assertEqual(mapped_row.course_id, 'course-v1:edX+DemoX+Demo_Course')
        self.assertEqual(mapped_row.module_id, 'i4x://test/problem/1')
        self.assertEqual(mapped_row.part_id, 'part-1')
        self.assertTrue(mapped_row.correct)
        self.assertEqual(mapped_row.value_id, 'choice-1')
        self.assertEqual(mapped_row.answer_value, 'Answer 1')
        self.assertEqual(mapped_row.variant, 123)
        self.assertEqual(mapped_row.problem_display_name, 'Test Problem')
        self.assertEqual(mapped_row.question_text, 'Question Text')
        self.assertEqual(mapped_row.first_response_count, 2)
        self.assertEqual(mapped_row.last_response_count, 3)
        self.assertEqual(mapped_row.created, created)


class InsightsSnowflakeServiceTests(SimpleTestCase):
    """Cover service orchestration without real Snowflake calls."""

    def assertServiceCallsQueryAndMapper(self, service_function, query_path, mapper_path):
        raw_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]
        mapped_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course', 'count': 203}]
        start_date = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        end_date = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)

        with patch(query_path) as mock_get_rows, patch(mapper_path) as mock_map_rows:
            mock_get_rows.return_value = raw_rows
            mock_map_rows.return_value = mapped_rows

            self.assertEqual(
                service_function(
                    'course-v1:edX+DemoX+Demo_Course',
                    start_date=start_date,
                    end_date=end_date,
                ),
                mapped_rows,
            )

        mock_get_rows.assert_called_once_with(
            'course-v1:edX+DemoX+Demo_Course',
            start_date=start_date,
            end_date=end_date,
        )
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_course_activity_weekly_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_activity_weekly_rows')
    def test_get_course_activity_weekly_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]
        mapped_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course', 'any': 300}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows
        start_date = datetime.datetime(2014, 1, 1, tzinfo=datetime.timezone.utc)
        end_date = datetime.datetime(2014, 1, 8, tzinfo=datetime.timezone.utc)

        self.assertEqual(
            get_course_activity_weekly(
                'course-v1:edX+DemoX+Demo_Course',
                start_date=start_date,
                end_date=end_date,
            ),
            mapped_rows,
        )

        mock_get_rows.assert_called_once_with(
            'course-v1:edX+DemoX+Demo_Course',
            start_date=start_date,
            end_date=end_date,
        )
        mock_map_rows.assert_called_once_with(raw_rows)

    def test_get_course_enrollment_calls_query_and_mapper(self):
        self.assertServiceCallsQueryAndMapper(
            get_course_enrollment,
            'analytics_data_api.insights_snowflake.service.get_course_enrollment_daily_rows',
            'analytics_data_api.insights_snowflake.service.map_course_enrollment_daily_rows',
        )

    def test_get_course_enrollment_mode_calls_query_and_mapper(self):
        self.assertServiceCallsQueryAndMapper(
            get_course_enrollment_mode,
            'analytics_data_api.insights_snowflake.service.get_course_enrollment_mode_rows',
            'analytics_data_api.insights_snowflake.service.map_course_enrollment_mode_rows',
        )

    def test_get_course_enrollment_education_calls_query_and_mapper(self):
        self.assertServiceCallsQueryAndMapper(
            get_course_enrollment_education,
            'analytics_data_api.insights_snowflake.service.get_course_enrollment_education_rows',
            'analytics_data_api.insights_snowflake.service.map_course_enrollment_education_rows',
        )

    def test_get_course_enrollment_gender_calls_query_and_mapper(self):
        self.assertServiceCallsQueryAndMapper(
            get_course_enrollment_gender,
            'analytics_data_api.insights_snowflake.service.get_course_enrollment_gender_rows',
            'analytics_data_api.insights_snowflake.service.map_course_enrollment_gender_rows',
        )

    def test_get_course_enrollment_location_calls_query_and_mapper(self):
        self.assertServiceCallsQueryAndMapper(
            get_course_enrollment_location,
            'analytics_data_api.insights_snowflake.service.get_course_enrollment_location_rows',
            'analytics_data_api.insights_snowflake.service.map_course_enrollment_location_rows',
        )

    @patch('analytics_data_api.insights_snowflake.service.map_course_video_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_video_rows')
    def test_get_course_videos_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'pipeline_video_id': 'video-1'}]
        mapped_rows = [{'pipeline_video_id': 'video-1', 'duration': 100}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_course_videos('course-v1:edX+DemoX+Demo_Course'), mapped_rows)

        mock_get_rows.assert_called_once_with('course-v1:edX+DemoX+Demo_Course')
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_video_timeline_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_video_timeline_rows')
    def test_get_video_timeline_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'pipeline_video_id': 'video-1'}]
        mapped_rows = [{'segment': 0, 'num_users': 50, 'num_views': 100}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_video_timeline('video-1'), mapped_rows)

        mock_get_rows.assert_called_once_with('video-1')
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_course_problem_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_problem_rows')
    def test_get_course_problems_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'module_id': 'problem-1'}]
        mapped_rows = [{'module_id': 'problem-1', 'total_submissions': 10}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_course_problems('course-v1:edX+DemoX+Demo_Course'), mapped_rows)

        mock_get_rows.assert_called_once_with('course-v1:edX+DemoX+Demo_Course')
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_problem_answer_distribution_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_problem_answer_distribution_rows')
    def test_get_problem_answer_distribution_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'module_id': 'problem-1'}]
        mapped_rows = [{'module_id': 'problem-1', 'last_response_count': 3}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_problem_answer_distribution('problem-1'), mapped_rows)

        mock_get_rows.assert_called_once_with('problem-1')
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_program_metadata_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_program_metadata_rows')
    def test_get_program_metadata_calls_query_and_mapper(self, mock_get_rows, mock_map_rows):
        raw_rows = [{'program_id': 'program-1'}]
        mapped_rows = [{'program_id': 'program-1', 'course_ids': ['course-v1:edX+DemoX+Demo_Course']}]
        mock_get_rows.return_value = raw_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_program_metadata(program_ids=['program-1']), mapped_rows)

        mock_get_rows.assert_called_once_with(program_ids=['program-1'])
        mock_map_rows.assert_called_once_with(raw_rows)

    @patch('analytics_data_api.insights_snowflake.service.map_course_summary_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_recent_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_program_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_rows')
    def test_get_course_summaries_calls_required_queries_and_mapper(
            self,
            mock_get_summary_rows,
            mock_get_program_rows,
            mock_get_recent_rows,
            mock_map_rows,
    ):
        course_ids = ['course-v1:edX+DemoX+Demo_Course']
        recent_date = datetime.date(2014, 1, 1)
        summary_rows = [{'course_id': course_ids[0]}]
        program_rows = [{'course_id': course_ids[0], 'program_id': 'program-1'}]
        recent_rows = [{'course_id': course_ids[0], 'count': 3}]
        mapped_rows = [{'course_id': course_ids[0], 'count': 4}]
        mock_get_summary_rows.return_value = summary_rows
        mock_get_program_rows.return_value = program_rows
        mock_get_recent_rows.return_value = recent_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(
            get_course_summaries(
                course_ids=course_ids,
                include_programs=True,
                recent_date=recent_date,
                exclude=['created'],
            ),
            mapped_rows,
        )

        mock_get_summary_rows.assert_called_once_with(course_ids=course_ids)
        mock_get_program_rows.assert_called_once_with(course_ids=course_ids)
        mock_get_recent_rows.assert_called_once_with(course_ids=course_ids, recent_date=recent_date)
        mock_map_rows.assert_called_once_with(
            summary_rows,
            program_rows=program_rows,
            recent_rows=recent_rows,
            exclude=['created'],
            range_rows=None,
            range_mode_rows=None,
            range_window=None,
            range_engagement_rows=None,
        )

    @patch('analytics_data_api.insights_snowflake.service.map_course_summary_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_recent_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_program_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_rows')
    def test_get_course_summaries_skips_optional_queries(
            self,
            mock_get_summary_rows,
            mock_get_program_rows,
            mock_get_recent_rows,
            mock_map_rows,
    ):
        summary_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course'}]
        mapped_rows = [{'course_id': 'course-v1:edX+DemoX+Demo_Course', 'count': 4}]
        mock_get_summary_rows.return_value = summary_rows
        mock_map_rows.return_value = mapped_rows

        self.assertEqual(get_course_summaries(), mapped_rows)

        mock_get_summary_rows.assert_called_once_with(course_ids=None)
        mock_get_program_rows.assert_not_called()
        mock_get_recent_rows.assert_not_called()
        mock_map_rows.assert_called_once_with(
            summary_rows,
            program_rows=None,
            recent_rows=None,
            exclude=None,
            range_rows=None,
            range_mode_rows=None,
            range_window=None,
            range_engagement_rows=None,
        )


class InsightsSnowflakeCourseSummaryDateRangeTests(SimpleTestCase):  # pylint: disable=too-many-public-methods
    """Cover course summaries for a date range: the window, the queries, and the counts that replace the summary's."""

    LATEST = datetime.date(2026, 10, 24)
    BEFORE_START = datetime.date(2026, 10, 20)

    @staticmethod
    def summary_row(mode, count, cumulative_count, course_id=COURSE_ID):
        return {
            'course_id': course_id,
            'catalog_course_title': 'Title',
            'catalog_course': 'Catalog',
            'start_time': None,
            'end_time': None,
            'pacing_type': 'self_paced',
            'availability': 'Current',
            'enrollment_mode': mode,
            'count': count,
            'cumulative_count': cumulative_count,
            'count_change_7_days': 2,
            'passing_users': 1,
            'b2b_count': 1,
            'b2c_count': count - 1,
            'subscription_count': 1,
            'alacarte_count': 0,
            'total_engagements': 3,
            'created': datetime.datetime(2026, 10, 25, tzinfo=datetime.timezone.utc),
        }

    @staticmethod
    def range_row(date, count, cumulative_count, course_id=COURSE_ID, mode=None, sales=None):
        row = {'course_id': course_id, 'date': date, 'count': count, 'cumulative_count': cumulative_count}
        if mode:
            row['mode'] = mode
        if sales:
            row.update(zip(('b2b_count', 'b2c_count', 'subscription_count', 'alacarte_count'), sales))
        return row

    def test_resolve_date_window_for_last_days_ends_on_the_latest_date(self):
        self.assertEqual(
            resolve_date_window({'last_days': 7}, self.LATEST),
            (datetime.date(2026, 10, 17), self.LATEST),
        )
        self.assertEqual(resolve_date_window({'last_days': 1}, self.LATEST), (datetime.date(2026, 10, 23), self.LATEST))

    def test_resolve_date_window_for_dates_caps_the_end_at_the_latest_date(self):
        self.assertEqual(
            resolve_date_window(
                {'start_date': datetime.date(2026, 10, 21), 'end_date': datetime.date(2026, 10, 22)}, self.LATEST,
            ),
            (self.BEFORE_START, datetime.date(2026, 10, 22)),
        )
        self.assertEqual(
            resolve_date_window(
                {'start_date': datetime.date(2026, 10, 21), 'end_date': datetime.date(2026, 10, 28)}, self.LATEST,
            ),
            (self.BEFORE_START, self.LATEST),
        )

    def test_resolve_date_window_after_the_latest_date_is_empty(self):
        self.assertEqual(
            resolve_date_window(
                {'start_date': datetime.date(2026, 10, 27), 'end_date': datetime.date(2026, 10, 28)}, self.LATEST,
            ),
            (self.LATEST, self.LATEST),
        )

    def test_resolve_date_window_without_data(self):
        self.assertIsNone(resolve_date_window({'last_days': 7}, None))

    def test_resolve_date_window_from_the_first_date(self):
        self.assertEqual(
            resolve_date_window({'start_date': datetime.date.min, 'end_date': self.LATEST}, self.LATEST),
            (datetime.date.min, self.LATEST),
        )

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY')
    )
    def test_get_course_enrollment_latest_date(self, mock_fetch_all):
        mock_fetch_all.return_value = [{'latest_date': datetime.datetime(2026, 10, 24, 5)}]
        self.assertEqual(get_course_enrollment_latest_date(), self.LATEST)
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('MAX("DATE") AS latest_date', sql)
        self.assertIn('FROM PROD.INSIGHTS.COURSE_ENROLLMENT_DAILY', sql)
        self.assertEqual(params, {})

        mock_fetch_all.return_value = [{'latest_date': None}]
        self.assertIsNone(get_course_enrollment_latest_date())

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name')
    def test_range_queries_read_the_two_dates_of_the_requested_courses(self, mock_get_table_name, mock_fetch_all):
        mock_get_table_name.side_effect = 'PROD.INSIGHTS.{}'.format
        dates = [self.BEFORE_START, self.LATEST]

        for query_function, table, scope in [
            (get_course_range_enrollment_rows, COURSE_ENROLLMENT_DAILY_TABLE, 'EQUAL_NULL(canonical_0."DATE"'),
            (get_course_range_mode_enrollment_rows, COURSE_ENROLLMENT_MODE_DAILY_TABLE, 'canonical_0.mode'),
        ]:
            query_function(course_ids=[COURSE_ID], dates=dates)

            mock_get_table_name.assert_called_with(table)
            sql, params = mock_fetch_all.call_args[0]
            self.assertIn('FROM PROD.INSIGHTS.{} AS source'.format(table), sql)
            self.assertIn('WHERE "DATE" IN (%(date_0)s, %(date_1)s)', sql)
            self.assertIn('cumulative_count', sql)
            self.assertIn(scope, sql)
            if table == COURSE_ENROLLMENT_DAILY_TABLE:
                for column in ('b2b_count', 'b2c_count', 'subscription_count', 'alacarte_count'):
                    self.assertIn(column, sql)
            self.assertEqual(params, {'date_0': self.BEFORE_START, 'date_1': self.LATEST, **COURSE_ID_PARAMS})

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENROLLMENT_MODE_DAILY')
    )
    def test_range_queries_without_course_ids_read_every_course(self, mock_fetch_all):
        get_course_range_mode_enrollment_rows(dates=[self.LATEST])

        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('WHERE "DATE" IN (%(date_0)s)', sql)
        self.assertIn("POSITION('/' IN source.course_id)", sql)
        self.assertIn('mode', sql)
        self.assertEqual(params, {'date_0': self.LATEST})

    def test_map_course_summary_rows_uses_the_counts_of_the_range(self):
        summary_rows = [
            self.summary_row(enrollment_modes.AUDIT, 100, 150),
            self.summary_row(enrollment_modes.PROFESSIONAL, 10, 12),
            self.summary_row(enrollment_modes.PROFESSIONAL_NO_ID, 5, 6),
        ]
        range_rows = [
            self.range_row(self.BEFORE_START, 90, 120),
            self.range_row(self.LATEST, 95, 130),
        ]
        range_mode_rows = [
            self.range_row(self.BEFORE_START, 80, 105, mode=enrollment_modes.AUDIT),
            self.range_row(self.LATEST, 84, 113, mode=enrollment_modes.AUDIT),
            self.range_row(self.LATEST, 7, 9, mode=enrollment_modes.PROFESSIONAL),
            self.range_row(self.LATEST, 4, 8, mode=enrollment_modes.PROFESSIONAL_NO_ID),
            self.range_row(self.BEFORE_START, 3, 6, mode=enrollment_modes.PROFESSIONAL_NO_ID),
        ]

        summary = map_course_summary_rows(
            summary_rows,
            range_rows=range_rows,
            range_mode_rows=range_mode_rows,
            range_window=(self.BEFORE_START, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 95)
        self.assertEqual(summary['cumulative_count'], 10)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.AUDIT]['count'], 84)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.AUDIT]['cumulative_count'], 8)
        # Professional without ID is merged into professional, as without a range.
        self.assertNotIn(enrollment_modes.PROFESSIONAL_NO_ID, summary['enrollment_modes'])
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.PROFESSIONAL]['count'], 11)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.PROFESSIONAL]['cumulative_count'], 11)
        # A mode without rows has nothing in the range.
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.VERIFIED]['count'], 0)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.VERIFIED]['cumulative_count'], 0)
        # The other counts don't follow the range.
        self.assertEqual(summary['count_change_7_days'], 6)
        self.assertEqual(summary['passing_users'], 3)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.AUDIT]['count_change_7_days'], 2)

    def test_map_course_summary_rows_counts_zero_for_a_course_without_range_rows(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 5, 5, course_id=SECOND_COURSE_ID)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 0)
        self.assertEqual(summary['cumulative_count'], 0)
        self.assertEqual(summary['enrollment_modes'][enrollment_modes.AUDIT]['count'], 0)

    def test_map_course_summary_rows_counts_a_course_that_started_in_the_range(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 40, 42)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 40)
        self.assertEqual(summary['cumulative_count'], 42)

    def test_map_course_summary_rows_uses_one_row_for_an_empty_range(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 40, 42)],
            range_mode_rows=[],
            range_window=(self.LATEST, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 40)
        self.assertEqual(summary['cumulative_count'], 0)

    def test_map_course_summary_rows_prefers_canonical_range_rows(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[
                self.range_row(self.LATEST, 999, 999, course_id=LEGACY_COURSE_ID),
                self.range_row(self.LATEST, 40, 42),
            ],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 40)

    def test_map_course_summary_rows_without_data_counts_zero(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[],
            range_mode_rows=[],
            range_window=None,
        )[0]

        self.assertEqual(summary['count'], 0)
        self.assertEqual(summary['cumulative_count'], 0)
        self.assertEqual(summary['count_change_7_days'], 2)

    def test_map_course_summary_rows_reads_range_dates_given_as_timestamps(self):
        # Snowflake can return the DATE column as a timestamp; it must still match the dates of the range window.
        def at_midnight(date):
            return datetime.datetime.combine(date, datetime.time(), tzinfo=datetime.timezone.utc)

        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[
                self.range_row(at_midnight(self.BEFORE_START), 90, 140),
                self.range_row(at_midnight(self.LATEST), 100, 150),
            ],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
        )[0]

        self.assertEqual(summary['count'], 100)
        self.assertEqual(summary['cumulative_count'], 10)

    def test_map_course_summary_rows_without_a_range_is_unchanged(self):
        summary = map_course_summary_rows([self.summary_row(enrollment_modes.AUDIT, 100, 150)])[0]

        self.assertEqual(summary['count'], 100)
        self.assertEqual(summary['cumulative_count'], 150)
        self.assertEqual(summary['b2b_count'], 1)
        self.assertEqual(summary['b2c_count'], 99)
        self.assertEqual(summary['sales_model'], 'Mixed')

    def test_map_course_summary_rows_uses_the_sales_counts_on_the_range_end_date(self):
        # The B2B/B2C and subscription/à la carte counts are those on the range's last day, like count.
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[
                self.range_row(self.BEFORE_START, 90, 140, sales=(9, 81, 5, 6)),
                self.range_row(self.LATEST, 100, 150, sales=(0, 100, 0, 7)),
            ],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[],
        )[0]

        self.assertEqual(
            {field: summary[field] for field in ('b2b_count', 'b2c_count', 'subscription_count', 'alacarte_count')},
            {'b2b_count': 0, 'b2c_count': 100, 'subscription_count': 0, 'alacarte_count': 7},
        )
        # The models follow the range: all-time is Mixed B2B/B2C and Subscription, the range only B2C and À la carte.
        self.assertEqual(summary['sales_model'], 'B2C')
        self.assertEqual(summary['funding_model'], 'À la carte')

    def test_map_course_summary_rows_counts_zero_sales_for_a_course_without_range_rows(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[],
        )[0]

        self.assertEqual((summary['b2b_count'], summary['b2c_count']), (0, 0))
        self.assertEqual((summary['subscription_count'], summary['alacarte_count']), (0, 0))
        self.assertIsNone(summary['sales_model'])
        self.assertIsNone(summary['funding_model'])

    def test_map_course_summary_rows_counts_the_learners_engaged_in_the_range(self):
        # engagement_rate is total_engagements of the range over the count on its end date.
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 80, 150)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[{'course_id': COURSE_ID, 'total_engagements': 20}],
        )[0]

        self.assertEqual(summary['total_engagements'], 20)
        self.assertEqual(summary['engagement_rate'], 0.25)

    def test_map_course_summary_rows_counts_zero_engagements_without_learners_in_the_range(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 80, 150)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[{'course_id': SECOND_COURSE_ID, 'total_engagements': 20}],
        )[0]

        self.assertEqual(summary['total_engagements'], 0)
        self.assertEqual(summary['engagement_rate'], 0.0)

    def test_map_course_summary_rows_keeps_engagement_none_without_engagement_data(self):
        # A course run that started before completion data begins has no engagement data, for any range too.
        row = self.summary_row(enrollment_modes.AUDIT, 100, 150)
        row['total_engagements'] = None
        summary = map_course_summary_rows(
            [row],
            range_rows=[self.range_row(self.LATEST, 80, 150)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[{'course_id': COURSE_ID, 'total_engagements': 20}],
        )[0]

        self.assertIsNone(summary['total_engagements'])
        self.assertIsNone(summary['engagement_rate'])

    def test_map_course_summary_rows_prefers_canonical_engagement_rows(self):
        summary = map_course_summary_rows(
            [self.summary_row(enrollment_modes.AUDIT, 100, 150)],
            range_rows=[self.range_row(self.LATEST, 80, 150)],
            range_mode_rows=[],
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=[
                {'course_id': LEGACY_COURSE_ID, 'total_engagements': 999},
                {'course_id': COURSE_ID, 'total_engagements': 20},
            ],
        )[0]

        self.assertEqual(summary['total_engagements'], 20)

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name')
    def test_range_engagement_query_counts_distinct_learners_of_the_requested_courses(
            self, mock_get_table_name, mock_fetch_all,
    ):
        mock_get_table_name.side_effect = 'PROD.INSIGHTS.{}'.format
        canonical_course_id, legacy_course_id = get_course_id_variants(COURSE_ID)

        get_course_range_engagement_rows(
            course_ids=[COURSE_ID, COURSE_ID], after_date=self.BEFORE_START, end_date=self.LATEST,
        )

        mock_get_table_name.assert_called_with(COURSE_ENGAGED_LEARNERS_DAILY_TABLE)
        sql, params = mock_fetch_all.call_args[0]
        self.assertIn('COUNT(DISTINCT user_id) AS total_engagements', sql)
        self.assertIn('FROM PROD.INSIGHTS.COURSE_ENGAGED_LEARNERS_DAILY', sql)
        self.assertIn('engaged_date > %(after_date)s', sql)
        self.assertIn('engaged_date <= %(end_date)s', sql)
        self.assertIn('AND course_id IN (%(course_id_0)s, %(course_id_1)s)', sql)
        self.assertIn('GROUP BY course_id', sql)
        self.assertNotIn('EXISTS', sql)
        self.assertEqual(params, {
            'after_date': self.BEFORE_START,
            'end_date': self.LATEST,
            'course_id_0': canonical_course_id,
            'course_id_1': legacy_course_id,
        })

    @patch('analytics_data_api.insights_snowflake.queries.course_summaries.fetch_all')
    @patch(
        'analytics_data_api.insights_snowflake.queries.course_summaries.get_qualified_table_name',
        Mock(return_value='PROD.INSIGHTS.COURSE_ENGAGED_LEARNERS_DAILY')
    )
    def test_range_engagement_query_without_course_ids_reads_every_course(self, mock_fetch_all):
        get_course_range_engagement_rows(
            after_date=datetime.datetime(2026, 10, 20, 5), end_date=self.LATEST,
        )

        sql, params = mock_fetch_all.call_args[0]
        self.assertNotIn('course_id IN', sql)
        self.assertEqual(params, {'after_date': self.BEFORE_START, 'end_date': self.LATEST})

    @patch('analytics_data_api.insights_snowflake.service.map_course_summary_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_engagement_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_mode_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_enrollment_latest_date')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_rows')
    def test_get_course_summaries_with_a_date_range(
            self,
            mock_get_summary_rows,
            mock_get_latest_date,
            mock_get_range_rows,
            mock_get_range_mode_rows,
            mock_get_engagement_rows,
            mock_map_rows,
    ):
        mock_get_summary_rows.return_value = summary_rows = [{'course_id': COURSE_ID}]
        mock_get_latest_date.return_value = self.LATEST
        mock_get_range_rows.return_value = range_rows = [{'course_id': COURSE_ID}]
        mock_get_range_mode_rows.return_value = range_mode_rows = [{'course_id': COURSE_ID, 'mode': 'audit'}]
        mock_get_engagement_rows.return_value = engagement_rows = [{'course_id': COURSE_ID, 'total_engagements': 2}]

        get_course_summaries(course_ids=[COURSE_ID], date_range={'last_days': 4})

        dates = [self.BEFORE_START, self.LATEST]
        mock_get_range_rows.assert_called_once_with(course_ids=[COURSE_ID], dates=dates)
        mock_get_range_mode_rows.assert_called_once_with(course_ids=[COURSE_ID], dates=dates)
        mock_get_engagement_rows.assert_called_once_with(
            course_ids=[COURSE_ID], after_date=self.BEFORE_START, end_date=self.LATEST,
        )
        mock_map_rows.assert_called_once_with(
            summary_rows,
            program_rows=None,
            recent_rows=None,
            exclude=None,
            range_rows=range_rows,
            range_mode_rows=range_mode_rows,
            range_window=(self.BEFORE_START, self.LATEST),
            range_engagement_rows=engagement_rows,
        )

    @patch('analytics_data_api.insights_snowflake.service.map_course_summary_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_engagement_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_mode_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_enrollment_latest_date')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_rows')
    def test_get_course_summaries_with_a_date_range_reads_one_date_once(
            self,
            mock_get_summary_rows,
            mock_get_latest_date,
            mock_get_range_rows,
            mock_get_range_mode_rows,
            mock_get_engagement_rows,
            _mock_map_rows,
    ):
        mock_get_summary_rows.return_value = []
        mock_get_latest_date.return_value = self.LATEST

        get_course_summaries(date_range={
            'start_date': datetime.date(2026, 11, 1),
            'end_date': datetime.date(2026, 11, 2),
        })

        mock_get_range_rows.assert_called_once_with(course_ids=None, dates=[self.LATEST])
        mock_get_range_mode_rows.assert_called_once_with(course_ids=None, dates=[self.LATEST])
        # A range after the latest date is empty: no learner engaged after the latest date, up to it.
        mock_get_engagement_rows.assert_called_once_with(course_ids=None, after_date=self.LATEST, end_date=self.LATEST)

    @patch('analytics_data_api.insights_snowflake.service.map_course_summary_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_engagement_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_mode_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_range_enrollment_rows')
    @patch('analytics_data_api.insights_snowflake.service.get_course_enrollment_latest_date')
    @patch('analytics_data_api.insights_snowflake.service.get_course_summary_rows')
    def test_get_course_summaries_with_a_date_range_and_no_data(
            self,
            mock_get_summary_rows,
            mock_get_latest_date,
            mock_get_range_rows,
            mock_get_range_mode_rows,
            mock_get_engagement_rows,
            mock_map_rows,
    ):
        mock_get_summary_rows.return_value = summary_rows = []
        mock_get_latest_date.return_value = None

        get_course_summaries(date_range={'last_days': 7})

        mock_get_range_rows.assert_not_called()
        mock_get_range_mode_rows.assert_not_called()
        mock_get_engagement_rows.assert_not_called()
        mock_map_rows.assert_called_once_with(
            summary_rows,
            program_rows=None,
            recent_rows=None,
            exclude=None,
            range_rows=[],
            range_mode_rows=[],
            range_window=None,
            range_engagement_rows=[],
        )


class BaseTestView:
    """Small base class for testing response mixin behavior."""

    def finalize_response(self, _request, response, *_args, **_kwargs):
        return response


class InsightsDataSourceTestView(InsightsDataSourceResponseMixin, BaseTestView):
    """Test view using the Snowflake data source response mixin."""


class InsightsSnowflakeResponseHeaderTests(SimpleTestCase):
    """Cover shared response header helpers."""

    def test_finalize_response_adds_data_source_header(self):
        view = InsightsDataSourceTestView()
        view.set_insights_data_source_snowflake()

        response = view.finalize_response(Mock(), Response({}))

        self.assertEqual(response[DATA_SOURCE_HEADER], DATA_SOURCE_SNOWFLAKE)

    def test_finalize_response_skips_header_when_source_is_not_set(self):
        view = InsightsDataSourceTestView()

        response = view.finalize_response(Mock(), Response({}))

        self.assertNotIn(DATA_SOURCE_HEADER, response)


class InsightsSnowflakeToggleTests(SimpleTestCase):
    """Cover endpoint Waffle flag wrapper."""

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_is_insights_snowflake_enabled_uses_global_flag(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.return_value = True

        self.assertTrue(is_insights_snowflake_enabled(request))

        mock_flag_is_active.assert_called_once_with(request, INSIGHTS_SNOWFLAKE_FLAG)

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_group_flag_requires_global_flag(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.return_value = False

        self.assertFalse(is_insights_snowflake_group_enabled(request, ENGAGEMENT_SNOWFLAKE_FLAG))

        mock_flag_is_active.assert_called_once_with(request, INSIGHTS_SNOWFLAKE_FLAG)

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_group_flag_requires_group_flag(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.side_effect = [True, False]

        self.assertFalse(is_insights_snowflake_group_enabled(request, ENGAGEMENT_SNOWFLAKE_FLAG))

        self.assertEqual(mock_flag_is_active.call_args_list[0].args, (request, INSIGHTS_SNOWFLAKE_FLAG))
        self.assertEqual(mock_flag_is_active.call_args_list[1].args, (request, ENGAGEMENT_SNOWFLAKE_FLAG))

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_engagement_group_flag_uses_global_and_group_flags(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.side_effect = [True, True]

        self.assertTrue(is_engagement_snowflake_enabled(request))

        self.assertEqual(mock_flag_is_active.call_args_list[0].args, (request, INSIGHTS_SNOWFLAKE_FLAG))
        self.assertEqual(mock_flag_is_active.call_args_list[1].args, (request, ENGAGEMENT_SNOWFLAKE_FLAG))

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_is_course_activity_snowflake_enabled_uses_global_flag(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.side_effect = [True, True]

        self.assertTrue(is_course_activity_snowflake_enabled(request))

        self.assertEqual(mock_flag_is_active.call_args_list[0].args, (request, INSIGHTS_SNOWFLAKE_FLAG))
        self.assertEqual(mock_flag_is_active.call_args_list[1].args, (request, COURSE_ACTIVITY_SNOWFLAKE_FLAG))

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_is_course_activity_snowflake_enabled_uses_endpoint_flag(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.side_effect = [True, False, True]

        self.assertTrue(is_course_activity_snowflake_enabled(request))

        self.assertEqual(mock_flag_is_active.call_count, 3)
        self.assertEqual(mock_flag_is_active.call_args_list[0].args, (request, INSIGHTS_SNOWFLAKE_FLAG))
        self.assertEqual(mock_flag_is_active.call_args_list[1].args, (request, COURSE_ACTIVITY_SNOWFLAKE_FLAG))
        self.assertEqual(mock_flag_is_active.call_args_list[2].args, (request, ENGAGEMENT_SNOWFLAKE_FLAG))

    @patch('analytics_data_api.insights_snowflake.toggles.flag_is_active')
    def test_is_course_activity_snowflake_enabled_returns_false_when_flags_disabled(self, mock_flag_is_active):
        request = Mock()
        mock_flag_is_active.return_value = False

        self.assertFalse(is_course_activity_snowflake_enabled(request))

        mock_flag_is_active.assert_called_once_with(request, INSIGHTS_SNOWFLAKE_FLAG)
