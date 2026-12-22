"""Navigator data contract and access tests; never import the production app."""
import unittest
import ast
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import tempfile
from threading import Event
from unittest.mock import patch, MagicMock

from flask import Flask
import navigator
from navigator_history import period_dates, summarize


def fixture():
    return {'partner_id': 'P1', 'partner_name': 'Partner One', 'site': 'Site A',
            'tier': '1', 'work_name': 'Contract', 'owner_login_id': 'alice',
            'owner_dept_id': 'D1', '완료': 7, '미완료': 2, '기한초과': 0, '진행중': 1,
            'gate_completed': 2, 'gate_incomplete': 1}


class NavigatorTests(unittest.TestCase):
    def setUp(self):
        self.settings = navigator.load_settings()
        # Preserve regression coverage for the existing deployed workload format.
        self.settings['works'] = []
        self.settings['queries']['workload'] = 'WORKLOAD'
        self.settings['queries']['exceptions'] = ''

    def build(self, rows, level=3, user='alice', dept='D1'):
        return navigator.build_dashboard(self.settings, level, user, dept,
                                        lambda sql, source: (rows, list(fixture())))

    def test_scopes_apply_before_all_aggregates(self):
        a = fixture()
        b = dict(a, partner_id='P2', owner_login_id='bob')
        c = dict(a, partner_id='P3', owner_login_id='eve', owner_dept_id='D2')
        for level, expected in [(0, 0), (1, 10), (2, 20), (3, 30)]:
            result = self.build([a, b, c], level)
            self.assertEqual(result['summary']['total'], expected)
            self.assertEqual(sum(s['total'] for s in result['sites']), expected)
            self.assertEqual(sum(p['total'] for p in result['partners']), expected)
        self.assertEqual(self.build([a], 1, '', '')['summary']['total'], 0)
        self.assertEqual(self.build([a], 2, 'alice', 'D2')['summary']['total'], 10)

    def test_status_extension_and_completion_mapping(self):
        self.settings['statuses'].append({'key': '검토대기', 'label': '검토대기', 'color': '#aa66cc', 'completed': False})
        row = dict(fixture(), 검토대기=3)
        result = navigator.build_dashboard(self.settings, 3, runner=lambda *a: ([row], list(row)))
        self.assertEqual(result['summary'], {'partners': 1, 'total': 13,
                         'counts': {'완료': 7, '미완료': 2, '기한초과': 0, '진행중': 1, '검토대기': 3}})
        self.assertEqual(result['work'][0]['counts']['검토대기'], 3)
        self.assertEqual(result['summary']['counts'], result['sites'][0]['counts'])
        self.assertEqual(result['summary']['counts'], result['partners'][0]['counts'])
        self.assertEqual(result['summary']['counts']['미완료'], 2)

    def test_partner_count_deduplicates_across_work(self):
        result = self.build([fixture(), dict(fixture(), work_name='Training')])
        self.assertEqual(result['summary']['partners'], 1)
        self.assertEqual(result['partners'][0]['total'], 20)

    def test_bad_counts_duplicate_grain_and_gate_fail(self):
        for value in (None, -1, 1.5, float('nan'), float('inf'), 'invalid'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.build([dict(fixture(), 완료=value)])
        with self.assertRaises(ValueError):
            self.build([fixture(), fixture()])
        with self.assertRaises(ValueError):
            self.build([dict(fixture(), gate_incomplete=10)])

    def test_missing_columns_even_with_zero_rows(self):
        with self.assertRaises(ValueError):
            navigator.build_dashboard(self.settings, 3, runner=lambda *a: ([], ['partner_id']))
        self.assertEqual(self.build([])['summary']['total'], 0)
        self.assertFalse(self.build([])['exceptions_linked'])

    def test_uppercase_external_columns(self):
        row = {k.upper(): v for k, v in fixture().items()}
        result = navigator.build_dashboard(self.settings, 3, runner=lambda *a: ([row], list(row)))
        self.assertEqual(result['summary']['total'], 10)

    def test_exception_scope_and_private_fields(self):
        self.settings['queries']['exceptions'] = 'EXCEPTIONS'
        row = dict(exception_id='E1', partner_id='P1', partner_name='One', site='A', work_name='Contract',
                   issue='Review', status='미완료', category='Review', owner_name='Alice',
                   owner_login_id='alice', owner_dept_id='D1')
        other = dict(row, exception_id='E2', owner_login_id='bob', owner_dept_id='D2')
        def runner(sql, source):
            return ([row, other], list(row)) if sql == 'EXCEPTIONS' else ([fixture()], list(fixture()))
        result = navigator.build_dashboard(self.settings, 1, 'alice', 'D1', runner)
        self.assertEqual(len(result['exceptions']), 1)
        self.assertNotIn('owner_login_id', result['exceptions'][0])

    def test_permission_blocks_page_and_api_before_queries(self):
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(navigator.navigator_bp)
        with patch.object(navigator, 'enforce_permission', return_value=('Forbidden', 403)), patch.object(navigator, 'query_rows') as query:
            client = app.test_client()
            self.assertEqual(client.get('/ax-ehs-navigator').status_code, 403)
            self.assertEqual(client.get('/api/ax-ehs-navigator/dashboard').status_code, 403)
            self.assertEqual(client.get('/api/ax-ehs-navigator/exceptions/export').status_code, 403)
            query.assert_not_called()

    def test_source_failure_is_not_zero_or_sample_fallback(self):
        app = Flask(__name__)
        app.testing = True
        app.secret_key = 'test-only'
        app.register_blueprint(navigator.navigator_bp)
        app.extensions['navigator_snapshots'].failed = True
        with patch.object(navigator, 'enforce_permission', return_value=None):
            response = app.test_client().get('/api/ax-ehs-navigator/dashboard')
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('query details', response.get_data(as_text=True))
            self.assertNotIn('summary', response.json)

    def test_cold_then_cached_reads_reapply_current_permissions_without_sql(self):
        app = Flask(__name__)
        app.testing = True
        app.secret_key = 'test-only'
        app.register_blueprint(navigator.navigator_bp)
        client = app.test_client()
        cache = app.extensions['navigator_snapshots']
        url = '/api/ax-ehs-navigator/dashboard'
        rows = [fixture(), dict(fixture(), partner_id='P2', owner_login_id='bob', owner_dept_id='D2')]
        with patch.object(navigator, 'enforce_permission', return_value=None), \
             patch.object(navigator, 'get_user_permission_level') as permission, \
             patch.object(navigator, 'load_settings', return_value=self.settings), \
             patch.object(navigator, 'query_rows', return_value=(rows, list(rows[0]))) as query:
            self.assertEqual(client.get(url).status_code, 202)
            query.assert_not_called()
            with patch.object(navigator, 'save_daily') as save, patch.object(navigator, 'load_trends'):
                cache.snapshot = navigator.load_dashboard_snapshot()
                save.assert_called_once()
            cache.snapshot[2]['queried_at'] = 'snapshot time'
            for level, user, dept, expected in [(3, 'alice', 'D1', 20), (1, 'alice', 'D1', 10),
                                                (2, 'unknown', 'D2', 10), (1, 'unknown', 'D2', 0)]:
                with client.session_transaction() as sess:
                    sess.update(user_id=user, deptid=dept)
                permission.return_value = level
                response = client.get(url)
                self.assertEqual(response.json['summary']['total'], expected)
                self.assertEqual(response.json['queried_at'], 'snapshot time')
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            query.assert_called_once()

    def test_trend_cache_shares_dates_but_isolates_permissions_work_and_refresh(self):
        today = date(2026, 12, 18)
        rows = [{'work': work, 'owner_login_id': user, 'owner_dept_id': dept,
                 'numbers': [user], 'counts': {'done': count}}
                for work, user, dept, count in [('alpha', 'alice', 'A', 2), ('beta', 'bob', 'B', 5)]]
        with patch('navigator_history.get_db_connection') as connect, \
             patch('navigator_history.summarize', wraps=summarize) as aggregate:
            execute = connect.return_value.__enter__.return_value.execute
            execute.return_value.fetchall.return_value = [{'snapshot_day': today, 'metrics': rows}]
            read = navigator.load_trends(self.settings, today, navigator.scope_rows)
            self.assertEqual(aggregate.call_count, 1)
            for unit in ('day', 'week', 'month', 'quarter', 'year'):
                self.assertEqual(read(unit, None, 3, 'alice', 'A')[0]['counts'], {'done': 7})
            self.assertEqual(aggregate.call_count, 1)
            self.assertEqual(read('day', None, 1, 'alice', 'A')[0]['counts'], {'done': 2})
            self.assertEqual(read('day', None, 1, 'bob', 'B')[0]['counts'], {'done': 5})
            self.assertEqual(read('day', None, 2, 'other', 'A')[0]['counts'], {'done': 2})
            self.assertEqual(read('day', None, 2, 'other', 'B')[0]['counts'], {'done': 5})
            self.assertEqual(read('day', 'alpha', 3, None, None)[0]['counts'], {'done': 2})
            self.assertEqual(execute.call_count, 2)
            execute.return_value.fetchall.return_value = []
            refreshed = navigator.load_trends(self.settings, today, navigator.scope_rows)
            self.assertEqual(refreshed('day', None, 3, None, None), [])

    def test_registration_starts_single_worker_without_a_request(self):
        app = Flask(__name__)
        app.debug = False
        loaded = Event()
        with patch.object(navigator, 'load_dashboard_snapshot', side_effect=loaded.set) as load:
            app.register_blueprint(navigator.navigator_bp)
            cache = app.extensions['navigator_snapshots']
            cache.start()
            self.assertTrue(loaded.wait(3))
            cache.stopped.set()
            cache.worker.join(3)
            self.assertFalse(cache.worker.is_alive())
            load.assert_called_once()

    def test_refresh_keeps_good_snapshot_and_recovers_after_failed_batch(self):
        cache = navigator.NavigatorSnapshots()
        records = []
        def wait(delay):
            records.append((*cache.read(), delay))
            if len(records) == 3:
                cache.stopped.set()
        with patch.object(cache.stopped, 'wait', side_effect=wait), \
             patch.object(navigator, 'monotonic', return_value=10), \
             patch.object(navigator, 'load_dashboard_snapshot', side_effect=['first', ValueError(), 'second']), \
             self.assertLogs('navigator', level='ERROR'):
            cache.run()
        self.assertEqual(records, [('first', False, 600), ('first', True, 60), ('second', False, 600)])

    def test_menu_admin_and_request_discovery(self):
        from permission_helpers import resolve_menu_code
        from permission_api import _flatten_menu_codes, _build_menu_title_map, _default_levels_for_request
        self.assertEqual(resolve_menu_code('ax-ehs-navigator'), navigator.MENU_CODE)
        self.assertIn(navigator.MENU_CODE, _flatten_menu_codes())
        self.assertIn(navigator.MENU_CODE, _build_menu_title_map())
        self.assertEqual(_build_menu_title_map()[navigator.MENU_CODE], 'AX EHS Navigator')
        for company_id in ('C100', 'C10', None):
            self.assertEqual(_default_levels_for_request(navigator.MENU_CODE, 'read', company_id, {}, {}), (1, 0))
            self.assertEqual(_default_levels_for_request(navigator.MENU_CODE, 'read_write', company_id, {}, {}), (1, 1))

    def test_actual_admin_menu_api_exposes_navigator_name(self):
        # Run the actual route body without importing app.py's startup hooks.
        from flask import jsonify
        from config.menu import MENU_CONFIG
        from permission_helpers import resolve_menu_code
        tree = ast.parse(Path('app.py').read_text(encoding='utf-8'))
        route = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'api_menus')
        route.decorator_list = []
        namespace = {'MENU_CONFIG': MENU_CONFIG, 'resolve_menu_code': resolve_menu_code, 'jsonify': jsonify}
        exec(compile(ast.Module(body=[route], type_ignores=[]), 'app.py', 'exec'), namespace)
        app = Flask(__name__)
        with app.app_context():
            menus = namespace['api_menus']().get_json()
        self.assertEqual([m['name'] for m in menus if m['code'] == navigator.MENU_CODE], ['AX EHS Navigator'])

    def test_hidden_menus_removed_for_every_topbar_path(self):
        import permission_helpers as helpers
        from config.menu import MENU_CONFIG
        all_codes = [{'code': helpers.resolve_menu_code(s['url'])} for m in MENU_CONFIG for s in m['submenu']]
        app = Flask(__name__)
        with app.test_request_context('/'):
            for enabled, admin, fail in [(True, False, False), (True, True, False),
                                          (False, False, False), (True, False, True)]:
                with self.subTest(enabled=enabled, admin=admin, fail=fail), \
                     patch.object(helpers, 'PERMISSION_ENABLED', enabled), \
                     patch.object(helpers, 'is_super_admin', return_value=admin), \
                     patch.object(helpers, 'get_user_accessible_menus', return_value=all_codes,
                                  side_effect=RuntimeError('test') if fail else None):
                    menus = helpers.build_user_menu_config()
                    slugs = {s['url'] for m in menus for s in m['submenu']}
                    self.assertTrue({'ai-assistant', 'subcontract-approval', 'subcontract-report'}.isdisjoint(slugs))
                    self.assertIn('ax-ehs-navigator', slugs)
        # Hiding navigation must not remove grantable permission definitions.
        from permission_api import _flatten_menu_codes
        self.assertTrue({'AI_ASSISTANT', 'SUBCONTRACT_APPROVAL', 'SUBCONTRACT_REPORT'}.issubset(_flatten_menu_codes()))

    def test_admin_can_save_navigator_for_user_and_department(self):
        import permission_api
        app = Flask(__name__)
        app.secret_key = 'test-only'
        permission_api.register_permission_routes(app)
        client = app.test_client()
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = {'dept_code': 'D1', 'dept_full_path': 'Demo'}
        with patch.object(permission_api, 'get_db_connection', return_value=conn), patch.object(permission_api, 'is_super_admin', return_value=False):
            denied = client.post('/api/menu-roles/batch-update', json={'changes': []})
            self.assertEqual(denied.status_code, 403)
            conn.cursor.assert_not_called()
            with client.session_transaction() as sess:
                sess['admin_authenticated'] = True
                sess['user_id'] = 'demo_admin'
            for endpoint, identity in [('/api/menu-roles/batch-update', {'login_id': 'demo_user'}),
                                       ('/api/dept-roles/batch-update', {'dept_id': 'D1'})]:
                response = client.post(endpoint, json={'changes': [{**identity, 'menu_code': navigator.MENU_CODE,
                                                                    'read_level': 3, 'write_level': 0}]})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['count'], 1)
            inserts = [call for call in conn.cursor.return_value.execute.call_args_list if 'INSERT INTO' in call.args[0]]
            self.assertEqual(len(inserts), 2)
            self.assertTrue(all(navigator.MENU_CODE in call.args[1] for call in inserts))


class NavigatorWorkScopeTests(unittest.TestCase):
    def setUp(self):
        self.settings = navigator.load_settings()
        self.settings['queries']['exceptions'] = ''
        self.settings['works'] = [
            {'id': 'contract', 'name': 'Contract', 'scope': 'company', 'enabled': True, 'query': 'COMPANY'},
            {'id': 'report', 'name': 'Report', 'scope': 'site', 'enabled': False, 'query': 'SITE'},
        ]
        self.calls = []

    def company(self, **changes):
        row = fixture()
        for key in ('site', 'work_name', 'gate_completed', 'gate_incomplete'):
            row.pop(key)
        return {**row, **changes}

    def build(self, company_rows, site_rows=None, level=3, user='alice', dept='D1'):
        self.settings['works'][1]['enabled'] = site_rows is not None
        def runner(sql, source):
            self.calls.append((sql, source))
            if sql == 'COMPANY':
                return company_rows, list(self.company())
            if sql == 'SITE' and site_rows is not None:
                return site_rows, list(fixture())
            raise AssertionError('Unexpected query')
        return navigator.build_dashboard(self.settings, level, user, dept, runner)

    def test_company_work_without_site_and_optional_gate(self):
        result = self.build([self.company()])
        self.assertEqual(result['summary']['total'], 10)
        self.assertEqual(result['sites'], [])
        self.assertFalse(result['site_work_linked'])
        self.assertEqual(result['gate'], {'completed': 0, 'incomplete': 0})
        self.assertEqual(result['work'][0]['scope'], 'company')
        partner = result['partners'][0]
        self.assertEqual(partner['sites'], [])
        self.assertEqual(partner['company_work'][0]['total'], 10)
        self.assertEqual(partner['site_work'], [])
        self.assertEqual(self.calls, [('COMPANY', 'sample_postgres')])

    def test_company_plus_two_sites_preserves_grain_in_details(self):
        result = self.build([self.company()], [fixture(), dict(fixture(), site='Site B')])
        self.assertEqual(result['summary']['partners'], 1)
        self.assertEqual(result['summary']['total'], 30)
        self.assertEqual(sum(w['total'] for w in result['work']), 30)
        self.assertEqual(sum(s['total'] for s in result['sites']), 20)
        partner = result['partners'][0]
        self.assertEqual(partner['total'], 30)
        self.assertEqual(sum(w['total'] for w in partner['company_work']), 10)
        self.assertEqual([(w['name'], w['site'], w['total']) for w in partner['site_work']],
                         [('Report', 'Site A', 10), ('Report', 'Site B', 10)])
        self.assertEqual(partner['sites'], ['Site A', 'Site B'])
        self.assertEqual(result['gate'], {'completed': 4, 'incomplete': 2})
        self.assertEqual(len(self.calls), 2)

    def test_company_data_cannot_be_replicated_per_site(self):
        with self.assertRaises(ValueError):
            self.build([self.company(site='A'), self.company(site='B')])

    def test_contract_roster_allocates_joint_work_only_to_known_numbers(self):
        self.settings['works'][0]['id'] = 'contract_evaluation'
        self.settings['works'][1]['split_sites'] = True
        companies = [self.company(partner_name='한양이엔지(주)', partner_id='012-34-56789'),
                     self.company(partner_name='한양이엔지(주)', partner_id='5555555555'),
                     self.company(partner_name='Hidden', partner_id='8888888888', owner_login_id='bob')]
        sites = [dict(fixture(), partner_name='한양,백산,기타', site='기흥,화성',
                      partner_id='0123456789, 5555555555,012-34-56789,9999999999,8888888888,'),
                 dict(fixture(), partner_name='한양이엔지(주)', partner_id='9999999999', site='기흥'),
                 dict(fixture(), partner_id='0123456789', owner_login_id='bob')]
        self.settings['works'][1]['enabled'] = True
        self.settings['works'].reverse()
        def runner(sql, source):
            rows = companies if sql == 'COMPANY' else sites
            return rows, list(rows[0])
        result = navigator.build_dashboard(self.settings, 1, 'alice', 'D1', runner)
        self.assertEqual(result['summary']['partners'], 2)
        self.assertEqual({entry['id'] for entry in result['partners']}, {'0123456789', '5555555555'})
        for partner in result['partners']:
            self.assertEqual(partner['name'], '한양이엔지(주)')
            self.assertEqual(partner['total'], 20)
            self.assertEqual([entry['total'] for entry in partner['site_work']], [10])
        self.assertEqual(result['summary']['total'], 40)
        self.assertEqual({entry['name']: entry['total'] for entry in result['sites']}, {'기흥': 20, '화성': 10})
        self.assertEqual(result['gate'], {'completed': 4, 'incomplete': 2})

    def test_no_visible_contracts_means_no_managed_partners(self):
        self.settings['works'][0]['id'] = 'contract_evaluation'
        result = self.build([], [fixture()])
        self.assertEqual(result['partners'], [])
        self.assertEqual(result['summary']['partners'], 0)
        self.assertEqual(result['summary']['total'], 10)

    def test_split_contract_sites_only_changes_site_totals(self):
        self.settings['works'][0]['split_sites'] = True
        rows = [self.company(site=site, contract_id=str(index), gate_completed=1, gate_incomplete=0)
                for index, site in enumerate(('기흥', '기흥, 화성,기흥,', '기흥', None))]
        rows.append(dict(rows[0], contract_id='other', site='평택', owner_login_id='other'))
        def build():
            return navigator.build_dashboard(self.settings, 1, 'alice', 'D1',
                                             runner=lambda *_: (rows, list(rows[0])))
        result = build()
        self.assertTrue(result['site_work_linked'])
        self.assertEqual({row['name']: row['total'] for row in result['sites']}, {'기흥': 30, '화성': 10})
        self.assertEqual(result['summary']['total'], 40)
        self.assertEqual(result['gate']['completed'], 4)
        self.assertEqual(result['work'][0]['total'], 40)
        self.assertEqual(result['partners'][0]['company_work'][0]['total'], 40)
        rows.append(dict(rows[0], site='화성'))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            build()

    def test_site_breakdown_opt_in_for_site_scoped_work(self):
        result = self.build([], [dict(fixture(), site='기흥,화성')])
        self.assertEqual([row['name'] for row in result['sites']], ['기흥,화성'])
        self.settings['works'][1]['split_sites'] = True
        result = self.build([], [dict(fixture(), site='기흥,화성')])
        self.assertEqual([row['name'] for row in result['sites']], ['기흥', '화성'])
        self.assertEqual(len(result['partners'][0]['site_work']), 1)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.build([], [dict(fixture(), site='기흥,화성'), dict(fixture(), site='화성, 기흥')])

    def test_dashboard_site_order_and_suwon_aliases(self):
        self.settings['works'][1]['split_sites'] = True
        names = ['미확정', 'SAIT', '수원 (sait), 온양, 수원, SAIT', '수원(SAIT)', '수원',
                 '천안', '평택', '화성', '기흥', '기흥(SAIT)']
        result = self.build([], [dict(fixture(), site=name) for name in names])
        self.assertEqual([(row['name'], row['total']) for row in result['sites']],
                         [('기흥', 10), ('화성', 10), ('평택', 10), ('천안', 10), ('온양', 10),
                          ('수원', 40), ('미확정', 10), ('기흥(SAIT)', 10)])
        self.assertEqual(result['summary']['total'], 100)
        self.assertEqual(result['work'][0]['total'], 100)

    def test_site_work_requires_site_even_for_empty_result_schema(self):
        with self.assertRaises(ValueError):
            self.build([self.company()], [dict(fixture(), site='')])
        self.settings['works'][1]['enabled'] = True
        with self.assertRaises(ValueError):
            navigator.build_dashboard(self.settings, 3,
                runner=lambda *args: ([], list(self.company())))

    def test_permissions_filter_each_work_before_aggregation(self):
        companies = [self.company(), self.company(partner_id='P2', owner_login_id='bob'),
                     self.company(partner_id='P3', owner_login_id='eve', owner_dept_id='D2')]
        sites = [fixture(), dict(fixture(), partner_id='P2', owner_login_id='bob'),
                 dict(fixture(), partner_id='P3', owner_login_id='eve', owner_dept_id='D2')]
        for level, expected in [(0, 0), (1, 20), (2, 40), (3, 60)]:
            with self.subTest(level=level):
                result = self.build(companies, sites, level)
                self.assertEqual(result['summary']['total'], expected)
                self.assertEqual(sum(s['total'] for s in result['sites']), expected // 2)
                self.assertEqual(sum(p['total'] for p in result['partners']), expected)
        self.assertEqual(self.build(companies, sites, 2, '', '')['summary']['total'], 0)

    def test_new_status_in_every_work_and_detail(self):
        self.settings['statuses'].append({'key': '검토대기', 'label': '검토대기', 'color': '#aa66cc', 'completed': False})
        self.settings['works'][1]['enabled'] = True
        rows = {'COMPANY': dict(self.company(), 검토대기=3), 'SITE': dict(fixture(), 검토대기=5)}
        result = navigator.build_dashboard(self.settings, 3, runner=lambda sql, source: ([rows[sql]], list(rows[sql])))
        self.assertEqual(result['summary']['total'], 28)
        self.assertEqual(result['summary']['counts']['검토대기'], 8)
        self.assertEqual(result['sites'][0]['counts']['검토대기'], 5)
        partner = result['partners'][0]
        self.assertEqual(partner['counts']['검토대기'], 8)
        self.assertEqual(partner['company_work'][0]['counts']['검토대기'], 3)
        self.assertEqual(partner['site_work'][0]['counts']['검토대기'], 5)
        with self.assertRaises(ValueError):
            self.build([self.company()], [fixture()])

    def test_gate_columns_supplied_together_and_values_validated(self):
        for row in (self.company(gate_completed=1),
                    self.company(gate_completed=1, gate_incomplete=9)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                navigator.build_dashboard(self.settings, 3, runner=lambda *args: ([row], list(row)))

    def test_company_exception_can_omit_site_and_remains_scoped(self):
        self.settings['queries']['exceptions'] = 'EXCEPTIONS'
        exception = dict(exception_id='E1', partner_id='P1', partner_name='One', work_name='Contract',
                         issue='Review', status='미완료', category='Review', owner_name='Alice',
                         owner_login_id='alice', owner_dept_id='D1')
        def runner(sql, source):
            return ([exception], list(exception)) if sql == 'EXCEPTIONS' else ([self.company()], list(self.company()))
        result = navigator.build_dashboard(self.settings, 1, 'alice', 'D1', runner)
        self.assertEqual(result['exceptions'][0]['site'], '')
        self.assertNotIn('owner_login_id', result['exceptions'][0])
        self.assertEqual(navigator.build_dashboard(self.settings, 1, 'bob', 'D2', runner)['exceptions'], [])

    def test_empty_site_query_is_linked_and_failed_query_is_not_ignored(self):
        result = self.build([self.company()], [])
        self.assertTrue(result['site_work_linked'])
        self.assertEqual(result['sites'], [])
        def runner(sql, source):
            if sql == 'SITE':
                raise RuntimeError('Unavailable site query')
            return [self.company()], list(self.company())
        with self.assertRaises(RuntimeError):
            navigator.build_dashboard(self.settings, 3, runner=runner)

    def test_all_works_disabled_are_not_queried(self):
        for work in self.settings['works']:
            work['enabled'] = False
        def runner(*args):
            raise AssertionError('Disabled query ran')
        result = navigator.build_dashboard(self.settings, 3, runner=runner)
        self.assertEqual(result['summary']['total'], 0)
        self.assertFalse(result['site_work_linked'])

    def test_qadb_source_shared_by_all_enabled_work_queries(self):
        self.settings['source'] = 'qadb'
        result = self.build([self.company()], [fixture()])
        self.assertFalse(result['sample'])
        self.assertEqual(self.calls, [('COMPANY', 'qadb'), ('SITE', 'qadb')])

    def test_work_ids_keep_identical_display_names_separate(self):
        self.settings['works'][1]['name'] = 'Contract'
        result = self.build([self.company()], [fixture()])
        self.assertEqual([(w['id'], w['scope'], w['total']) for w in result['work']],
                         [('contract', 'company', 10), ('report', 'site', 10)])
        self.assertEqual(len(result['partners'][0]['company_work']), 1)
        self.assertEqual(len(result['partners'][0]['site_work']), 1)

    def test_config_loads_legacy_and_korean_ids_without_sql_interpolation(self):
        prefix = navigator.CONFIG_PATH.read_text(encoding='utf-8-sig').split('[WORK:', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'navigator.ini'
            path.write_text(prefix + '[QUERIES]\nworkload = SELECT legacy\n', encoding='utf-8')
            legacy = navigator.load_settings(path)
            self.assertEqual(legacy['works'], [])
            self.assertEqual(legacy['queries']['workload'], 'SELECT legacy')
            sql = "SELECT value FROM example WHERE value LIKE '10%'"
            path.write_text(prefix + '[WORK:계약평가]\nscope = company\nquery = ' + sql, encoding='utf-8')
            work = navigator.load_settings(path)['works'][0]
            self.assertEqual((work['id'], work['name'], work['query']), ('계약평가', '계약평가', sql))
            path.write_text(prefix + '[WORK:future]\nscope = site\nenabled = false\n', encoding='utf-8')
            self.assertFalse(navigator.load_settings(path)['works'][0]['enabled'])
            path.write_text(prefix + '[WORK:future]\nscope = site\nenabled = true\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                navigator.load_settings(path)

    def test_default_config_and_invalid_scope_duplicate_id_or_mixed_format(self):
        text = navigator.CONFIG_PATH.read_text(encoding='utf-8-sig')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'navigator.ini'
            for content in (text.replace('scope = company', 'scope = unknown'),
                            text.replace('[WORK:subcontract_report]', '[WORK:CONTRACT_EVALUATION]'),
                            text.replace('[QUERIES]', '[QUERIES]\nworkload = SELECT 1')):
                path.write_text(content, encoding='utf-8')
                with self.subTest(content=content[:80]), self.assertRaises(ValueError):
                    navigator.load_settings(path)
        works = navigator.load_settings()['works']
        self.assertEqual([w['scope'] for w in works], ['company', 'site', 'site'])
        self.assertEqual([w['enabled'] for w in works], [True, False, False])


class NavigatorHistoryTests(unittest.TestCase):
    def test_week_cutoff_fallback_current_and_future(self):
        days = [date(2026, 12, number) for number in (3, 5, 7, 11, 12, 13, 14, 15)]
        self.assertEqual(period_dates(days, 'week', days[6]), [days[0], days[3], days[6]])

    def test_calendar_period_end_and_missing_days(self):
        days = [date.fromisoformat(day) for day in
                ('2025-12-30', '2026-01-30', '2026-01-31', '2026-03-30', '2026-04-02')]
        self.assertEqual(period_dates(days, 'month', days[-1]), [days[0], *days[2:]])
        self.assertEqual(period_dates(days, 'quarter', days[-1]), [days[0], *days[3:]])
        self.assertEqual(period_dates(days, 'year', days[-1]), [days[0], days[-1]])

    def test_selected_work_history_and_current_totals_match_for_scoped_users(self):
        settings = navigator.load_settings()
        contract, _, risk = settings['works']
        risk.update(enabled=True, split_sites=True)
        settings['queries']['exceptions'] = 'exceptions'
        items = {contract['query']: [fixture(), dict(fixture(), partner_id='P2', owner_login_id='bob')],
                 risk['query']: [dict(fixture(), partner_id='P1,P2,P1', site='기흥,화성')],
                 'exceptions': [dict.fromkeys(navigator.EXCEPTION_FIELDS, 'a'),
                                dict.fromkeys(navigator.EXCEPTION_FIELDS, 'b')]}
        items['exceptions'][0].update(work_name=risk['name'], owner_login_id='alice', status='미완료')
        items['exceptions'][1].update(work_name=contract['name'], owner_login_id='alice', status='기한초과')
        items['exceptions'].append(dict(items['exceptions'][0], exception_id='c', status='진행중'))
        def runner(sql, source):
            return items[sql], list(items[sql][0])
        metrics = {}
        navigator.build_dashboard(settings, 3, runner=runner, metrics=metrics)
        for level, expected in ((3, 2), (1, 1)):
            visible = navigator.scope_rows(list(metrics.values()), level, 'alice', '')
            point = summarize(visible, risk['id'], True)
            dashboard = navigator.build_dashboard(settings, level, 'alice', '', runner, selected=risk)
            self.assertEqual([work['id'] for work in dashboard['work']], [risk['id']])
            self.assertEqual([(work['id'], work['total']) for work in dashboard['work_bars']],
                             [(contract['id'], expected * 10), (risk['id'], 10)])
            self.assertEqual(point['partners'], expected)
            self.assertEqual(point['counts'], dashboard['summary']['counts'])
            self.assertEqual(dashboard['summary']['partners'], expected)
            self.assertEqual(dashboard['summary']['total'], 10)
            self.assertEqual(len(dashboard['sites']), 2)
            self.assertEqual([row['work_name'] for row in dashboard['exceptions']], [risk['name']])
        marked = navigator.build_dashboard(settings, 3, runner=runner, selected=contract)
        self.assertFalse(marked['site_work_linked'])


class NavigatorExceptionExportTests(unittest.TestCase):
    def setUp(self):
        self.settings = navigator.load_settings()
        self.settings['source'] = 'qadb'
        self.settings['queries']['exceptions'] = 'EXCEPTIONS'
        self.app = Flask(__name__)
        self.app.secret_key = 'export-test-only'
        self.app.testing = True
        self.app.register_blueprint(navigator.navigator_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess['user_id'] = 'alice'
            sess['deptid'] = 'D1'

    def row(self, **changes):
        row = dict(exception_id='E1', partner_id='0017', partner_name='가온산업',
                    work_name='계약평가', issue='요청 납기 초과', status='기한초과',
                    category='납기 초과', owner_name='담당 A', owner_login_id='alice',
                    owner_dept_id='D1')
        return {**row, **changes}

    def download(self, rows, level=3, columns=None, query_error=None, suffix=''):
        with patch.object(navigator, 'enforce_permission', return_value=None) as permission, \
             patch.object(navigator, 'get_user_permission_level', return_value=level), \
             patch.object(navigator, 'load_settings', return_value=self.settings), \
             patch.object(navigator, 'query_rows', return_value=(rows, columns or list(self.row())),
                          side_effect=query_error) as query:
            response = self.client.get('/api/ax-ehs-navigator/exceptions/export' + suffix)
            permission.assert_called_once_with(navigator.MENU_CODE, 'view', response_type='json')
            if self.settings['queries']['exceptions']:
                query.assert_called_once_with('EXCEPTIONS', 'qadb')
            else:
                query.assert_not_called()
            return response

    def workbook(self, response):
        from openpyxl import load_workbook
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertIn('attachment; filename=navigator_exceptions_', response.headers['Content-Disposition'])
        self.assertIn('no-store', response.headers['Cache-Control'])
        return load_workbook(BytesIO(response.data))

    def test_exports_all_rows_and_additional_columns_without_permission_ids(self):
        rows = [{**self.row(), 'exception_id': f'E{i}', 'extra_detail': f'추가 내용 {i}'} for i in range(12)]
        columns = list(rows[0])
        sheet = self.workbook(self.download(rows, columns=columns)).active
        headers = [cell.value for cell in sheet[1]]
        self.assertEqual(headers, [key for key in columns if key not in navigator.EXCEPTION_PRIVATE_COLUMNS])
        self.assertEqual(sheet.max_row, 13)
        self.assertEqual(sheet.cell(13, headers.index('extra_detail') + 1).value, '추가 내용 11')
        self.assertEqual(sheet.cell(2, headers.index('partner_id') + 1).value, '0017')
        self.assertEqual(sheet.freeze_panes, 'A2')
        self.assertEqual(sheet.auto_filter.ref, f'A1:I13')

    def test_download_uses_same_permission_scope_as_dashboard_and_ignores_url_scope(self):
        rows = [self.row(), {**self.row(), 'exception_id': 'E2', 'owner_login_id': 'bob'},
                {**self.row(), 'exception_id': 'E3', 'owner_login_id': 'eve', 'owner_dept_id': 'D2'}]
        for level, expected in [(0, 0), (1, 1), (2, 2), (3, 3)]:
            with self.subTest(level=level):
                sheet = self.workbook(self.download(rows, level=level)).active
                self.assertEqual(sheet.max_row - 1, expected)
                dashboard = navigator.build_dashboard(self.settings, level, 'alice', 'D1',
                    lambda sql, source: (rows, list(rows[0])) if sql == 'EXCEPTIONS' else ([], list(fixture())))
                self.assertEqual(len(dashboard['exceptions']), expected)
        sheet = self.workbook(self.download(rows, level=1, suffix='?user_id=eve&deptid=D2&read_level=3')).active
        self.assertEqual(sheet.max_row, 2)

    def test_raw_types_identifiers_and_formula_like_text_are_preserved(self):
        row = {**self.row(), 'exception_id': 1234567890123456789, 'issue': '=HYPERLINK("test")',
               '납기일': datetime(2026, 9, 29, 0, 0, tzinfo=timezone.utc),
               'days': Decimal('2.5'), 'code': '00042', 'note': '@SUM(1,2)',
               'metadata': {'단계': '확인'}, 'site': None}
        sheet = self.workbook(self.download([row], columns=list(row))).active
        cells = dict(zip([cell.value for cell in sheet[1]], sheet[2]))
        self.assertEqual(cells['exception_id'].value, '1234567890123456789')
        self.assertEqual(cells['issue'].value, row['issue'])
        self.assertEqual(cells['issue'].data_type, 's')
        self.assertEqual(cells['note'].value, row['note'])
        self.assertEqual(cells['code'].value, '00042')
        self.assertEqual(cells['days'].value, 2.5)
        self.assertEqual(cells['days'].data_type, 'n')
        self.assertEqual(cells['납기일'].value, datetime(2026, 9, 29, 9, 0))
        self.assertEqual(cells['site'].value, None)
        self.assertEqual(cells['metadata'].value, '{"단계": "확인"}')

    def test_uppercase_columns_filter_private_ids_and_keep_original_headers(self):
        row = {key.upper(): value for key, value in self.row().items()}
        sheet = self.workbook(self.download([row], columns=list(row))).active
        headers = [cell.value for cell in sheet[1]]
        self.assertIn('PARTNER_NAME', headers)
        self.assertNotIn('OWNER_LOGIN_ID', headers)
        self.assertNotIn('OWNER_DEPT_ID', headers)
        self.assertEqual(sheet['C2'].value, '가온산업')

    def test_empty_query_result_has_headers_and_unlinked_query_does_not_run(self):
        sheet = self.workbook(self.download([])).active
        self.assertEqual(sheet.max_row, 1)
        self.settings['queries']['exceptions'] = ''
        response = self.download([])
        self.assertEqual(response.status_code, 404)
        self.assertIn('error', response.json)

    def test_query_failure_missing_columns_or_duplicate_ids_is_not_empty_excel(self):
        with self.assertLogs(navigator.logger, level='ERROR'):
            failed = self.download([], query_error=RuntimeError('private query details'))
            missing = self.download([], columns=['partner_id'])
            duplicate = self.download([self.row(), self.row()])
        for response in (failed, missing, duplicate):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.mimetype, 'application/json')
            self.assertNotIn('private query details', response.get_data(as_text=True))
            self.assertNotIn('Content-Disposition', response.headers)


if __name__ == '__main__':
    unittest.main()
