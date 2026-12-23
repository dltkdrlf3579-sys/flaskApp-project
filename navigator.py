"""Navigator: scoped live dashboard and daily PostgreSQL trends."""
from collections import Counter
import configparser
from datetime import date, datetime, time, timezone, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
import json
import logging
from numbers import Number
from pathlib import Path
import re
import threading
from time import monotonic

from flask import Blueprint, current_app, jsonify, render_template, request, send_file, session
from navigator_history import load_trends, save_daily
from werkzeug.serving import is_running_from_reloader
from permission_helpers import enforce_permission, get_user_permission_level
from utils.lookup_cache import LookupCache

navigator_bp = Blueprint('navigator', __name__)
MENU_CODE = 'AX_EHS_NAVIGATOR'
CONFIG_PATH = Path(__file__).with_name('navigator_config.ini')
logger = logging.getLogger(__name__)
EXCEPTION_FIELDS = ('exception_id', 'partner_id', 'partner_name', 'work_name',
                    'issue', 'status', 'category', 'owner_name', 'owner_login_id', 'owner_dept_id')
EXCEPTION_PRIVATE_COLUMNS = {'owner_login_id', 'owner_dept_id'}
LOCAL_TIMEZONE = timezone(timedelta(hours=9))
SITE_ORDER = ('기흥', '화성', '평택', '천안', '온양', '수원', '미확정')


def dashboard_site_name(name):
    if re.fullmatch(r'SAIT|수원\s*\(\s*SAIT\s*\)', name, re.IGNORECASE):
        return '수원'
    return name


def dashboard_site_order(entry):
    name = entry['name']
    if name in SITE_ORDER:
        return SITE_ORDER.index(name)
    return len(SITE_ORDER)


def partner_number(value):
    value = value.strip()
    return re.sub(r'[-\s]', '', value) if re.fullmatch(r'[0-9\s-]+', value) else value


def load_settings(path=None):
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    with open(path or CONFIG_PATH, encoding='utf-8-sig') as stream:
        config.read_file(stream)
    source = config.get('NAVIGATOR', 'source')
    if source not in {'qadb', 'sample_postgres'}:
        raise ValueError('Unsupported Navigator source')
    statuses = []
    completed = {s.strip().casefold() for s in config.get('NAVIGATOR', 'completed_columns').split(',')}
    for name, color in config.items('STATUS_COLUMNS'):
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', color.strip()):
            raise ValueError('Invalid status color')
        statuses.append({'key': name.casefold(), 'label': name, 'color': color.strip(),
                         'completed': name.casefold() in completed})
    keys = [s['key'] for s in statuses]
    reserved = {'partner_id', 'partner_name', 'site', 'tier', 'work_name', 'work_id', 'scope',
                'owner_login_id', 'owner_dept_id', 'gate_completed', 'gate_incomplete'}
    if (not statuses or len(keys) != len(set(keys)) or reserved.intersection(keys)
            or not completed or not completed.issubset(keys)):
        raise ValueError('Invalid status columns')
    queries = {name: config.get('QUERIES', name, fallback='').strip()
               for name in ('workload', 'exceptions')}
    works = []
    work_ids = set()
    for section in config.sections():
        if not section.startswith('WORK:'):
            continue
        work_id = section[len('WORK:'):].strip()
        name = config.get(section, 'name', fallback=work_id).strip()
        scope = config.get(section, 'scope').strip().casefold()
        enabled = config.getboolean(section, 'enabled', fallback=True)
        query = config.get(section, 'query', fallback='').strip()
        if not work_id or work_id.casefold() in work_ids or not name:
            raise ValueError('Missing or duplicate work ID/name')
        if scope not in {'company', 'site'}:
            raise ValueError('Work scope must be company or site')
        if enabled and not query:
            raise ValueError('Missing enabled work query')
        work_ids.add(work_id.casefold())
        works.append({'id': work_id, 'name': name, 'scope': scope,
                      'category': config.get(section, 'category', fallback='').strip(),
                      'dashboard_url': config.get(section, 'dashboard_url', fallback='').strip(),
                      'split_sites': config.getboolean(section, 'split_sites', fallback=False),
                      'enabled': enabled, 'query': query})
    if works and queries['workload']:
        raise ValueError('Use WORK queries or legacy workload, not both')
    if not works and not queries['workload']:
        raise ValueError('Missing work queries')
    return {'source': source, 'statuses': statuses, 'queries': queries, 'works': works}


def query_rows(sql, source):
    # SQL is trusted deployment configuration, never supplied by HTTP parameters.
    if source == 'qadb':
        from database_config import execute_SQL
        frame = execute_SQL(sql)
        return frame.to_dict(orient='records'), list(frame.columns)
    from db_connection import get_db_connection
    conn = get_db_connection()
    try:
        conn.execute('SET TRANSACTION READ ONLY')
        conn.execute('SET LOCAL statement_timeout = 15000')
        with conn.cursor() as cursor:
            cursor.execute(sql)
            columns = [column[0] for column in cursor.description]
            return [dict(row) for row in cursor.fetchall()], columns
    finally:
        conn.rollback()
        conn.close()


def normalize_rows(rows, columns, required):
    names = [str(name).casefold() for name in columns]
    if len(names) != len(set(names)) or not set(required).issubset(names):
        raise ValueError('Missing or duplicate Navigator query columns')
    return [{str(k).casefold(): v for k, v in row.items()} for row in rows]


def text_value(value):
    if value is None:
        return ''
    # pandas may return NaN/NaT for missing IDs. They must never match a scope.
    if str(value).strip().lower() in {'nan', 'nat', '<na>'}:
        return ''
    return str(value).strip()


def scope_rows(rows, level, user_id, dept_id):
    if level >= 3:
        return rows
    if level <= 0:
        return []
    user_id, dept_id = text_value(user_id), text_value(dept_id)
    return [row for row in rows
            if (user_id and text_value(row.get('owner_login_id')) == user_id)
            or (level == 2 and dept_id and text_value(row.get('owner_dept_id')) == dept_id)]


def count_value(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number != number.to_integral_value():
            raise ValueError('Invalid count')
        if number > 9007199254740991:
            raise ValueError('Count exceeds browser integer precision')
        return int(number)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError('Invalid count') from exc


def read_exceptions(settings, level, user_id='', dept_id='', runner=None):
    """Shared raw query and row scope for the dashboard and Excel download."""
    sql = settings['queries']['exceptions']
    if not sql:
        return [], [], False
    rows, columns = (runner or query_rows)(sql, settings['source'])
    rows = scope_rows(normalize_rows(rows, columns, EXCEPTION_FIELDS), level, user_id, dept_id)
    rows = [row for row in rows if text_value(row['status']) in ('미완료', '기한초과')]
    seen = set()
    for row in rows:
        identity = text_value(row['exception_id'])
        if not identity or identity in seen:
            raise ValueError('Missing or duplicate exception ID')
        seen.add(identity)
    return rows, columns, True


def exception_workbook(rows, columns):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    public_columns = [(str(column).casefold(), str(column)) for column in columns
                      if str(column).casefold() not in EXCEPTION_PRIVATE_COLUMNS]
    if len(rows) > 1048575 or len(public_columns) > 16384:
        raise ValueError('Exception data exceeds Excel worksheet limits')
    book = Workbook(write_only=True)
    sheet = book.create_sheet('RawData')
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(public_columns))}{len(rows) + 1}'
    header_fill = PatternFill('solid', fgColor='244675')
    header_font = Font(name='맑은 고딕', color='FFFFFF', bold=True)
    body_font = Font(name='맑은 고딕', size=11)
    alignment = Alignment(vertical='top', wrap_text=True)

    def cell_value(value, key):
        if value is None or str(value).strip().lower() in {'nan', 'nat', '<na>'}:
            return None
        if key in {'exception_id', 'partner_id'}:
            return text_value(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(LOCAL_TIMEZONE).replace(tzinfo=None)
        if isinstance(value, time) and value.utcoffset() is not None:
            return value.isoformat()
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False, default=str)
        if isinstance(value, (str, Number, Decimal, date, time, timedelta)):
            return value
        return str(value)

    def excel_cell(value, header=False):
        if isinstance(value, str) and len(value) > 32767:
            raise ValueError('Exception text exceeds Excel cell limits')
        cell = WriteOnlyCell(sheet, value=value)
        # Raw strings must stay text, including values beginning with '='.
        if isinstance(value, str):
            cell.data_type = 's'
        cell.font = header_font if header else body_font
        cell.alignment = alignment
        if header:
            cell.fill = header_fill
        elif isinstance(value, datetime):
            cell.number_format = 'yyyy-mm-dd hh:mm:ss'
        elif isinstance(value, date):
            cell.number_format = 'yyyy-mm-dd'
        return cell

    for index, (key, label) in enumerate(public_columns, start=1):
        lengths = [len(label)] + [len(str(cell_value(row.get(key), key) or '')) for row in rows[:100]]
        width = max(15, min(60, max(lengths) * 1.5 + 2))
        if key == 'issue':
            width = max(width, 36)
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.append([excel_cell(label, header=True) for _, label in public_columns])
    for row in rows:
        sheet.append([excel_cell(cell_value(row.get(key), key)) for key, _ in public_columns])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return output


def workload_rows(settings, level, user_id, dept_id, runner):
    """Read each enabled work independently; scope is configuration, never inferred."""
    keys = [s['key'] for s in settings['statuses']]
    required = ['partner_id', 'partner_name', 'tier', 'owner_login_id', 'owner_dept_id', *keys]
    works = settings.get('works', [])
    if works:
        for work in works:
            if not work['enabled']:
                continue
            rows, columns = runner(work['query'], settings['source'])
            split_sites = work.get('split_sites', False)
            needed = required + (['site'] if work['scope'] == 'site' or split_sites else [])
            rows = normalize_rows(rows, columns, needed)
            names = {str(name).casefold() for name in columns}
            if ('gate_completed' in names) != ('gate_incomplete' in names):
                raise ValueError('Gate columns must be supplied together')
            for row in scope_rows(rows, level, user_id, dept_id):
                site = text_value(row.get('site'))
                sites = tuple(dict.fromkeys(part.strip() for part in site.split(',') if part.strip())) if split_sites else ()
                if split_sites and work['scope'] == 'site' and not sites:
                    raise ValueError('Missing workload site')
                contract = text_value(row.get('contract_id')) if split_sites and 'contract_id' in names else None
                if contract == '':
                    raise ValueError('Missing workload contract_id')
                yield {**row, 'work_id': work['id'], 'work_name': work['name'],
                       'scope': work['scope'],
                       'site': site if work['scope'] == 'site' else '',
                       '_site_breakdown': sites if split_sites else None, '_contract': contract,
                       'gate_completed': row.get('gate_completed', 0),
                       'gate_incomplete': row.get('gate_incomplete', 0)}
    else:
        # Existing deployed INIs keep their original site-based data contract.
        rows, columns = runner(settings['queries']['workload'], settings['source'])
        rows = normalize_rows(rows, columns, required + ['site', 'work_name', 'gate_completed', 'gate_incomplete'])
        for row in scope_rows(rows, level, user_id, dept_id):
            yield {**row, 'work_id': text_value(row['work_name']), 'scope': 'site',
                   '_site_breakdown': None, '_contract': None}


def matches_work(row, work):
    if not work:
        return True
    code = text_value(row.get('work_id'))
    return code == work['id'] if code else text_value(row['work_name']) == work['name']


def build_dashboard(settings, level, user_id='', dept_id='', runner=query_rows, selected=None, metrics=None):
    statuses = settings['statuses']
    keys = [s['key'] for s in statuses]
    groups = {'work': {}, 'sites': {}, 'partners': {}}
    master_work = 'contract_evaluation'
    use_contract_roster = any(work['id'].casefold() == master_work for work in settings.get('works', []))
    roster = {}
    works = {work['id']: work for work in settings.get('works', []) if work['enabled']}
    total = {key: 0 for key in keys}
    gate = {'completed': 0, 'incomplete': 0}
    seen = set()
    def new_entry(identity, name):
        return {'id': identity, 'name': name, 'counts': {key: 0 for key in keys},
                'gate_completed': 0, 'gate_incomplete': 0, 'sites': set(), 'tiers': set()}

    def add_counts(entry, counts, gc, gi):
        for key in keys:
            entry['counts'][key] += counts[key]
        entry['gate_completed'] += gc
        entry['gate_incomplete'] += gi

    for row in workload_rows(settings, level, user_id, dept_id, runner):
        partner_id, site, work_id, work_name = (text_value(row[k]) for k in (
            'partner_id', 'site', 'work_id', 'work_name'))
        sites = row['_site_breakdown']
        partner_name = ' '.join(text_value(row['partner_name']).split())
        partner_ids = [partner_id]
        if use_contract_roster:
            partner_ids = list(dict.fromkeys(filter(None, map(partner_number, partner_id.split(',')))))
            if work_id.casefold() == master_work:
                if ',' in partner_id:
                    raise ValueError('Expected a single contract evaluation partner_id')
                if partner_ids:
                    roster.setdefault(partner_ids[0], partner_name)
        if row['_contract'] is not None:
            identity = (work_id, partner_id, row['_contract'])
        else:
            identity = (work_id, partner_id, site if sites is None else tuple(sorted(sites)),
                        text_value(row['owner_login_id']), text_value(row['owner_dept_id']))
        if (not all(text_value(row[k]) for k in ('partner_id', 'partner_name', 'work_name', 'tier'))
                or (row['scope'] == 'site' and not site)):
            raise ValueError('Missing workload identity')
        if identity in seen:
            raise ValueError('Duplicate workload grain')
        seen.add(identity)
        counts = {key: count_value(row[key]) for key in keys}
        completed = sum(counts[s['key']] for s in statuses if s['completed'])
        gc, gi = count_value(row['gate_completed']), count_value(row['gate_incomplete'])
        if gc > completed or gi > sum(counts.values()) - completed:
            raise ValueError('Gate counts must be a subset of workload counts')
        work = groups['work'].setdefault(work_id, new_entry(work_id, work_name))
        add_counts(work, counts, gc, gi)
        if site:
            work['sites'].add(site)
        work['tiers'].add(text_value(row['tier']))
        work['scope'] = row['scope']
        config = works.get(work_id, {})
        work['category'] = config.get('category') or '미분류'
        work['dashboard_url'] = config.get('dashboard_url', '')
        if selected and work_id != selected['id']:
            continue
        gate['completed'] += gc
        gate['incomplete'] += gi
        for key in keys:
            total[key] += counts[key]
        if metrics is not None:
            owner = text_value(row['owner_login_id'])
            dept = text_value(row['owner_dept_id'])
            bucket = metrics.setdefault((work_id, owner, dept), {
                'work': work_id, 'owner_login_id': owner, 'owner_dept_id': dept,
                'numbers': set(), 'counts': Counter()})
            bucket['numbers'].update(partner_ids)
            bucket['counts'].update(counts)
        group_keys = [('partners', number, partner_name) for number in partner_ids]
        site_names = sites if sites is not None else ((site,) if site else ())
        group_keys.extend(('sites', name, name) for name in dict.fromkeys(map(dashboard_site_name, site_names)))
        for group_name, group_key, group_label in group_keys:
            entry = groups[group_name].setdefault(group_key, new_entry(group_key, group_label))
            add_counts(entry, counts, gc, gi)
            if group_name == 'sites':
                entry['sites'].add(group_key)
            elif site:
                entry['sites'].add(site)
            entry['tiers'].add(text_value(row['tier']))
            if group_name == 'partners':
                # Company tasks appear once; site tasks retain their site in details.
                detail_key = (work_id, site)
                details = entry.setdefault('company_work' if row['scope'] == 'company' else 'site_work', {})
                detail = details.setdefault(detail_key, new_entry(work_id, work_name))
                detail['site'] = site
                add_counts(detail, counts, gc, gi)
    if use_contract_roster:
        groups['partners'] = {number: groups['partners'][number] for number in roster if number in groups['partners']}
        for number, partner in groups['partners'].items():
            partner['name'] = roster[number]
    for mapping in groups.values():
        for entry in mapping.values():
            entry['sites'] = sorted(entry['sites'])
            entry['tiers'] = sorted(entry['tiers'])
            entry['total'] = sum(entry['counts'].values())
            if mapping is groups['partners']:
                for field in ('company_work', 'site_work'):
                    details = []
                    for detail in entry.get(field, {}).values():
                        details.append({key: detail[key] for key in ('id', 'name', 'site', 'counts')}
                                       | {'total': sum(detail['counts'].values())})
                    entry[field] = details
    erows, _, exceptions_linked = read_exceptions(settings, level, user_id, dept_id, runner)
    erows = [row for row in erows if matches_work(row, selected)]
    exceptions = [{**{key: text_value(row[key]) for key in EXCEPTION_FIELDS
                      if key not in EXCEPTION_PRIVATE_COLUMNS},
                   'site': text_value(row.get('site'))} for row in erows]
    return {
        'statuses': statuses, 'sample': settings['source'] == 'sample_postgres',
        'queried_at': datetime.now(LOCAL_TIMEZONE).strftime('%Y.%m.%d %H:%M'),
        'summary': {'partners': len(groups['partners']), 'total': sum(total.values()), 'counts': total},
        'gate': gate, 'work': [work for work in groups['work'].values()
                               if not selected or work['id'] == selected['id']],
        **({'work_bars': list(groups['work'].values())} if selected else {}),
        'sites': sorted(groups['sites'].values(), key=dashboard_site_order),
        'partners': list(groups['partners'].values()), 'exceptions': exceptions,
        'exceptions_linked': exceptions_linked,
        'site_work_linked': (any(w['enabled'] and (not selected or w['id'] == selected['id']) and
                                 (w['scope'] == 'site' or w.get('split_sites')) for w in settings.get('works', []))
                             if settings.get('works') else True),
        'categories': dict(Counter(e['category'] for e in exceptions)),
    }


def load_dashboard_snapshot():
    settings = load_settings()
    results = {}

    def collect(sql, source):
        if (source, sql) not in results:
            results[source, sql] = query_rows(sql, source)
        return results[source, sql]

    metrics = {}
    full = build_dashboard(settings, 3, runner=collect, metrics=metrics)
    try:
        save_daily(settings['source'], datetime.now(LOCAL_TIMEZONE),
                   [{**row, 'numbers': sorted(row['numbers'])} for row in metrics.values()])
    except Exception:
        full['history_failed'] = True
        logger.exception('Navigator daily snapshot write failed')
    try:
        trends = load_trends(settings, datetime.now(LOCAL_TIMEZONE).date(), scope_rows)
    except Exception:
        trends = None
        full['history_failed'] = True
        logger.exception('Navigator trend refresh failed')
    return settings, results, full, trends


class NavigatorSnapshots:
    interval = 600

    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.worker = None
        self.snapshot = None
        self.failed = False
        self.views = LookupCache(64)

    def start(self):
        with self.lock:
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, name='navigator-refresh', daemon=True)
                self.worker.start()

    def run(self):
        while not self.stopped.is_set():
            started = monotonic()
            try:
                snapshot = load_dashboard_snapshot()
            except Exception:
                logger.exception('Navigator background refresh failed')
                with self.lock:
                    self.failed = True
                delay = 60
            else:
                with self.lock:
                    self.snapshot, self.failed = snapshot, False
                    self.views = LookupCache(64)
                logger.info('Navigator refreshed in %.1fs', monotonic() - started)
                delay = max(1, self.interval - (monotonic() - started))
            self.stopped.wait(delay)

    def read(self):
        with self.lock:
            return self.snapshot, self.failed

    def read_with_views(self):
        # A request finishing during refresh can only populate the old cache.
        with self.lock:
            return self.snapshot, self.failed, self.views


@navigator_bp.record_once
def init_navigator_snapshots(state):
    cache = NavigatorSnapshots()
    state.app.extensions['navigator_snapshots'] = cache
    if not state.app.testing and (not state.app.debug or is_running_from_reloader()):
        cache.start()


@navigator_bp.get('/ax-ehs-navigator')
def dashboard():
    denied = enforce_permission(MENU_CODE, 'view')
    if denied is not None:
        return denied
    from audit_logger import record_menu_view
    record_menu_view(MENU_CODE)
    return render_template('navigator.html', site_order=SITE_ORDER)


@navigator_bp.get('/api/ax-ehs-navigator/dashboard')
def dashboard_data():
    denied = enforce_permission(MENU_CODE, 'view', response_type='json')
    if denied is not None:
        return denied
    try:
        cache = current_app.extensions['navigator_snapshots']
        if not current_app.testing:
            cache.start()
        snapshot, failed, views = cache.read_with_views()
        if snapshot is None:
            if failed:
                return jsonify({'error': '현황을 불러오지 못했습니다. 조회 설정과 데이터 연결을 확인해 주세요.'}), 503
            return jsonify({'preparing': True}), 202, {'Cache-Control': 'no-store', 'Retry-After': '2'}
        settings, results, full, _ = snapshot
        level = get_user_permission_level(MENU_CODE, 'read')
        code = request.args.get('work')
        selected = next((work for work in full['work'] if work['id'] == code), None)
        if code and not selected:
            return jsonify({'error': '조회할 업무를 찾을 수 없습니다.'}), 400
        user_id, dept_id = session.get('user_id'), session.get('deptid')
        if level >= 3:
            level, user_id, dept_id = 3, None, None

        def aggregate():
            payload = full if level >= 3 and not selected else build_dashboard(
                settings, level, user_id, dept_id,
                runner=lambda sql, source: results[source, sql], selected=selected,
            )
            return {key: value for key, value in payload.items() if key not in ('partners', 'gate')}

        public = views.get(
            (level, user_id, dept_id, code), aggregate,
            keep=lambda data: len(data['exceptions']) <= 250,
        )
        response = jsonify({**public, 'queried_at': full['queried_at'], 'refresh_failed': failed,
                            'history_failed': full.get('history_failed', False)})
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        logger.exception('Navigator dashboard query failed')
        return jsonify({'error': '현황을 불러오지 못했습니다. 조회 설정과 데이터 연결을 확인해 주세요.'}), 503


@navigator_bp.get('/api/ax-ehs-navigator/trend')
def trend_data():
    denied = enforce_permission(MENU_CODE, 'view', response_type='json')
    if denied is not None:
        return denied
    unit = request.args.get('unit', 'day')
    if unit not in ('day', 'week', 'month', 'quarter', 'year'):
        return jsonify({'error': '잘못된 기간입니다.'}), 400
    snapshot, _ = current_app.extensions['navigator_snapshots'].read()
    if not snapshot:
        return jsonify({'error': '현황을 준비하고 있습니다.'}), 503
    level = get_user_permission_level(MENU_CODE, 'read')
    try:
        trends = snapshot[3]
        if trends is None:
            return jsonify({'error': '추이 자료를 조회할 수 없습니다.'}), 503
        points = trends(unit, request.args.get('work'), level, session.get('user_id'), session.get('deptid'))
        return jsonify(points), 200, {'Cache-Control': 'no-store'}
    except Exception:
        logger.exception('Navigator history query failed')
        return jsonify({'error': '추이 자료를 조회할 수 없습니다.'}), 503


@navigator_bp.get('/api/ax-ehs-navigator/exceptions/export')
def export_exceptions():
    denied = enforce_permission(MENU_CODE, 'view', response_type='json')
    if denied is not None:
        return denied
    try:
        settings = load_settings()
        rows, columns, linked = read_exceptions(
            settings, get_user_permission_level(MENU_CODE, 'read'),
            session.get('user_id'), session.get('deptid'))
        code = request.args.get('work')
        if code:
            work = next((item for item in settings.get('works', []) if item['enabled'] and item['id'] == code), None)
            if not work and not settings.get('works'):
                work = {'id': code, 'name': code}
            if not work:
                return jsonify({'error': '조회할 업무를 찾을 수 없습니다.'}), 400
            rows = [row for row in rows if matches_work(row, work)]
        if not linked:
            return jsonify({'error': '비정상 진행 현황 조회가 아직 연계되지 않았습니다.'}), 404
        response = send_file(
            exception_workbook(rows, columns), as_attachment=True,
            download_name=f'navigator_exceptions_{datetime.now(LOCAL_TIMEZONE):%Y%m%d_%H%M%S}.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            max_age=0, etag=False)
        response.headers['Cache-Control'] = 'no-store, private'
        return response
    except Exception:
        logger.exception('Navigator exception Excel export failed')
        return jsonify({'error': '엑셀을 내려받지 못했습니다. 조회 설정과 데이터 연결을 확인해 주세요.'}), 503
