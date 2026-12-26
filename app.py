from flask import Flask, render_template, request, jsonify, make_response
import os
import time
import requests


def _fetch_url(url, timeout=20, headers=None):
    """Fetch a URL directly."""
    ua = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'
    req_headers = {'User-Agent': ua}
    if headers:
        req_headers.update(headers)
    return requests.get(url, headers=req_headers, timeout=timeout)
from bs4 import BeautifulSoup
import re
import sqlite3
import json
import hmac
from owed_pick_sync import OwedPickSync

from datetime import datetime, timedelta

app = Flask(__name__)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = timedelta(days=7)
OWED_PICKS_AUTO_SYNC = os.environ.get('OWED_PICKS_AUTO_SYNC', '1') != '0'

import csv
import io

_camp_cache      = None
_camp_cache_time = 0
_CAMP_CACHE_TTL  = 3600
_SHEETS_CSV_URL  = ('https://docs.google.com/spreadsheets/d/'
                    '1T3whgGSEBuhyxuWypY9wSQc_wRTQH52jHMjIaS0ubgs'
                    '/export?format=csv&gid=0')

_stat_cache      = None
_stat_cache_time = 0
_STAT_CACHE_TTL  = 300   # 5 minutes — keeps FAQ roster data fresh
_STAT_BOOK_URL   = 'https://slnstatbook.com/'

def _clean_camp_text(s):
    cleaned = re.sub(r'[^\x20-\x7E]', '', s)       # strip non-ASCII
    cleaned = re.sub(r'\(\s*\)', '', cleaned)        # remove empty parens left behind
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return cleaned

def _parse_camp_csv(text):
    players = {}
    reader  = csv.DictReader(io.StringIO(text))
    for row in reader:
        name = (row.get('Name') or '').strip()
        if not name:
            continue
        key    = name.lower()
        rating = _clean_camp_text((row.get('Rating') or '').strip())
        year   = (row.get('Year')   or '').strip()
        total  = (row.get('Total')  or '').strip()
        if key not in players:
            players[key] = {'name': name, 'entries': [], 'total': None}
        if rating and year:
            players[key]['entries'].append({'year': year, 'rating': rating})
        if total and total != 'N/A':
            players[key]['total'] = total.replace('Total:', '').strip()
    return players

DATABASE_URL = os.environ.get('DATABASE_URL', '')
DB_PATH = os.environ.get('DB_PATH', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'depth_charts.db'))
USE_POSTGRES = bool(DATABASE_URL)

# ── Database wrapper ──────────────────────────────────────────────────────────
# Provides a unified interface over SQLite (local) and PostgreSQL (production).
# All query placeholders should be written as ? — they are translated to %s
# automatically when PostgreSQL is in use.

class _DBConn:
    """Thin wrapper that normalises SQLite and psycopg2 connections."""

    def __init__(self, raw, is_pg):
        self._raw = raw
        self._is_pg = is_pg
        self._cur = raw.cursor() if is_pg else None

    def _adapt(self, sql):
        """Replace ? placeholders with %s for PostgreSQL."""
        if self._is_pg:
            return sql.replace('?', '%s')
        return sql

    def execute(self, sql, params=()):
        sql = self._adapt(sql)
        if self._is_pg:
            # Don't pass empty params tuple — psycopg2 would try to format % chars
            # in the SQL (e.g. LIKE 'salary:%') and raise IndexError
            if params:
                self._cur.execute(sql, params)
            else:
                self._cur.execute(sql)
            return self._cur
        else:
            return self._raw.execute(sql, params)

    def commit(self):
        self._raw.commit()

    def close(self):
        if self._is_pg:
            self._cur.close()
        self._raw.close()


def get_db():
    if USE_POSTGRES:
        import psycopg2
        url = DATABASE_URL
        # Railway sometimes uses postgres:// which psycopg2 needs as postgresql://
        if url.startswith('postgres://'):
            url = url.replace('postgres://', 'postgresql://', 1)
        raw = psycopg2.connect(url)
        conn = _DBConn(raw, is_pg=True)
        conn.execute('''CREATE TABLE IF NOT EXISTS team_charts
                        (team_url TEXT PRIMARY KEY, data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS draft_state
                        (id INTEGER PRIMARY KEY,
                         data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS owed_picks
                        (id INTEGER PRIMARY KEY,
                         data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS settings
                        (key TEXT PRIMARY KEY, value TEXT)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS roster_cache
                        (team_url TEXT PRIMARY KEY, data TEXT,
                         fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.commit()
        return conn
    else:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        raw = sqlite3.connect(DB_PATH)
        conn = _DBConn(raw, is_pg=False)
        conn.execute('''CREATE TABLE IF NOT EXISTS team_charts
                        (team_url TEXT PRIMARY KEY, data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS draft_state
                        (id INTEGER PRIMARY KEY CHECK (id = 1),
                         data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS owed_picks
                        (id INTEGER PRIMARY KEY CHECK (id = 1),
                         data TEXT,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS settings
                        (key TEXT PRIMARY KEY, value TEXT)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS roster_cache
                        (team_url TEXT PRIMARY KEY, data TEXT,
                         fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        conn.commit()
        return conn


@app.route('/save_chart', methods=['POST'])
def save_chart():
    body = request.get_json()
    team_url = (body.get('team_url') or '').strip()
    data = body.get('data')
    if not team_url or data is None:
        return jsonify({'error': 'Missing fields'}), 400
    try:
        conn = get_db()
        conn.execute(
            '''INSERT INTO team_charts (team_url, data, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT (team_url) DO UPDATE SET data=EXCLUDED.data, updated_at=EXCLUDED.updated_at''',
            (team_url, json.dumps(data))
        )
        conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/load_chart', methods=['POST'])
def load_chart():
    body = request.get_json()
    team_url = (body.get('team_url') or '').strip()
    if not team_url:
        return jsonify({'error': 'Missing team_url'}), 400
    try:
        conn = get_db()
        row = conn.execute('SELECT data FROM team_charts WHERE team_url = ?', (team_url,)).fetchone()
        conn.close()
        return jsonify({'data': json.loads(row[0]) if row else None})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# Players allowed to start at PG regardless of their listed position
PG_STARTER_EXCEPTIONS = {
    'luka doncic',
    'boogie fland',
    'darius adams',
    'dylan harper',
    'dyland harper',
    'martray bagley',
    'caleb holt',
    'immanuel quickley',
    'cade cunningham',
    'jeremiah fears',
    'dyson daniels',
    'egor demin',
    'isaac bonga',
    'jalen haralson',
    'dooney johnson',
    'aditya holland',
    'brady atkinson',
}

# Grade scale: index 0 = worst, 12 = best
GRADE_ORDER = ['F', 'D-', 'D', 'D+', 'C-', 'C', 'C+', 'B-', 'B', 'B+', 'A-', 'A', 'A+']


def grade_value(grade):
    g = str(grade).strip()
    try:
        return GRADE_ORDER.index(g)
    except ValueError:
        return -1


def grade_gte(grade, threshold):
    """grade is at least as good as threshold (e.g. B >= C)"""
    return grade_value(grade) >= grade_value(threshold)


def grade_lte(grade, threshold):
    """grade is no better than threshold / 'threshold or worse' (e.g. B- <= B-)"""
    return grade_value(grade) <= grade_value(threshold)


def parse_height_inches(height_str):
    match = re.match(r"(\d+)['\-](\d+)", str(height_str))
    if match:
        return int(match.group(1)) * 12 + int(match.group(2))
    return 0


def compute_eligibility(player):
    pos = player['pos']
    name = player['name'].lower().strip()
    reb = player['reb']
    out = player['out']

    starter = {}
    backup = {}

    # --- STARTER RULES ---

    # PG: only PG-position players are eligible, plus specific named exceptions
    starter['PG'] = pos == 'PG' or name in PG_STARTER_EXCEPTIONS

    # SG: PG can play up freely; SG/SF need reb B- or worse; PF/C prohibited
    if pos == 'PG':
        starter['SG'] = True
    elif pos in ('SG', 'SF'):
        starter['SG'] = grade_lte(reb, 'B-')
    else:  # PF, C
        starter['SG'] = False

    # SF: PG/SG/SF freely; PF/C need reb B+ or worse AND out C or better
    if pos in ('PG', 'SG', 'SF'):
        starter['SF'] = True
    else:
        starter['SF'] = grade_lte(reb, 'B+') and grade_gte(out, 'C')

    # PF: anyone can play up to PF (PF/C interchangeable, smaller positions play up)
    starter['PF'] = True

    # C: anyone can play up to C
    starter['C'] = True

    # --- BACKUP RULES: no restrictions, any player can back up any position ---
    backup['PG'] = True
    backup['SG'] = True
    backup['SF'] = True
    backup['PF'] = True
    backup['C'] = True

    return {'starter': starter, 'backup': backup}


def get_violation_reason(player, pos, slot):
    """Return human-readable reason why a player can't fill this slot."""
    p_pos = player['pos']
    reb = player['reb']
    out = player['out']

    if slot == 0:  # starter
        if pos == 'PG':
            return f"{player['name']} must be listed at PG or have the Can Play PG stip to start at PG"
        if pos == 'SG':
            if p_pos in ('PF', 'C'):
                return "PF/C cannot start at SG"
            return f"Reb must be B- or worse (is {reb})"
        if pos == 'SF' and p_pos in ('PF', 'C'):
            reasons = []
            if not grade_lte(reb, 'B+'):
                reasons.append(f"Reb must be B+ or worse (is {reb})")
            if not grade_gte(out, 'C'):
                reasons.append(f"Outside must be C or better (is {out})")
            return "; ".join(reasons)
    else:  # backup
        if pos == 'PG':
            return "PF/C cannot backup PG"

    return "Not eligible for this slot"


def get_version():
    try:
        with open(os.path.join(os.path.dirname(__file__), 'VERSION')) as f:
            return f.read().strip()
    except Exception:
        return '?'

@app.route('/')
def index():
    resp = make_response(render_template('index.html', version=get_version(), league_year=get_league_year(), draft_state_revision=DRAFT_STATE_REVISION, draft_pool_client_version=DRAFT_POOL_CLIENT_VERSION, draft_clock_version=DRAFT_CLOCK_VERSION))
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp

@app.route('/mockups')
def mockups():
    return render_template('mockups.html')

@app.route('/mockup-trade-finder')
def mockup_trade_finder():
    return render_template('mockup_trade_finder.html')

@app.route('/mockup-team-select')
def mockup_team_select():
    return render_template('mockup_team_select.html')




def _parse_roster_from_soup(soup):
    """Parse players and stats from a BeautifulSoup object of a roster page.
    Returns {'players': [...], 'team_name': str} or raises ValueError on failure."""
    team_name = ''
    title_tag = soup.find('title')
    if title_tag:
        team_name = title_tag.get_text(strip=True)
    if not team_name:
        h1 = soup.find('h1')
        if h1:
            team_name = h1.get_text(strip=True)

    players = []
    valid_positions = {'PG', 'SG', 'SF', 'PF', 'C'}

    for table in soup.find_all('table'):
        all_rows = table.find_all('tr')
        if not all_rows:
            continue
        header_row_index = None
        col_names = []
        for i, row in enumerate(all_rows):
            candidate = [c.get_text(strip=True).lower() for c in row.find_all(['th', 'td'])]
            if 'pos' in candidate and 'reb' in candidate and 'hn' in candidate:
                col_names = candidate
                header_row_index = i
                break
        if header_row_index is None:
            continue
        rows = all_rows[header_row_index + 1:]
        for row in rows:
            cells = [td.get_text(strip=True) for td in row.find_all('td')]
            if len(cells) < len(col_names):
                continue
            d = dict(zip(col_names, cells))
            name = d.get('name', '').strip()
            pos = d.get('pos', '').strip().upper()
            if not name or pos not in valid_positions:
                continue
            height_str = d.get('height', '')
            height_inches = parse_height_inches(height_str)
            wt_match = re.search(r'(\d+)', str(d.get('weight', '0')))
            weight = int(wt_match.group(1)) if wt_match else 0
            player = {
                'name': name, 'pos': pos, 'age': d.get('age', ''),
                'height': height_str, 'height_inches': height_inches, 'weight': weight,
                'in_rating': d.get('in', ''), 'out': d.get('out', ''),
                'hn': d.get('hn', ''), 'df': d.get('df', ''),
                'reb': d.get('reb', ''), 'pot': d.get('pot', ''),
            }
            elig = compute_eligibility(player)
            player['eligible_starter'] = elig['starter']
            player['eligible_backup'] = elig['backup']
            players.append(player)
        if players:
            break

    if not players:
        raise ValueError('Could not find a player abilities table on this page.')

    stat_cols = ['ppg', 'rpg', 'apg', 'spg', 'bpg', 'tpg', 'fg%', 'ft%', '3p%']
    stats_map = {}
    for table in soup.find_all('table'):
        all_rows = table.find_all('tr')
        header_row_index = None
        col_names = []
        for i, row in enumerate(all_rows):
            candidate = [c.get_text(strip=True).lower() for c in row.find_all(['th', 'td'])]
            if 'ppg' in candidate and 'rpg' in candidate:
                col_names = candidate
                header_row_index = i
                break
        if header_row_index is None:
            continue
        for row in all_rows[header_row_index + 1:]:
            name_tag = row.find('a')
            cells = [td.get_text(strip=True) for td in row.find_all('td')]
            if not name_tag or len(cells) < len(col_names):
                continue
            pname = name_tag.get_text(strip=True)
            d = dict(zip(col_names, cells))
            stats_map[pname] = {k: d.get(k, '') for k in stat_cols}
        if stats_map:
            break

    for p in players:
        s = stats_map.get(p['name'], {})
        p['ppg'] = s.get('ppg', '')
        p['rpg'] = s.get('rpg', '')
        p['apg'] = s.get('apg', '')
        p['spg'] = s.get('spg', '')
        p['bpg'] = s.get('bpg', '')
        p['tpg'] = s.get('tpg', '')
        p['fg_pct'] = s.get('fg%', '')
        p['ft_pct'] = s.get('ft%', '')
        p['three_pct'] = s.get('3p%', '')

    pos_order = {'PG': 0, 'SG': 1, 'SF': 2, 'PF': 3, 'C': 4}
    players.sort(key=lambda p: (pos_order.get(p['pos'], 5), p['name']))
    return {'players': players, 'team_name': team_name}


@app.route('/parse_roster_html', methods=['POST'])
def parse_roster_html():
    """Parse a roster page from raw HTML pasted by the user's browser."""
    html = (request.json or {}).get('html', '').strip()
    if not html:
        return jsonify({'error': 'No HTML provided'}), 400
    try:
        soup = BeautifulSoup(html, 'html.parser')
        result = _parse_roster_from_soup(soup)
        return jsonify(result)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'Error parsing roster: {str(e)}'}), 500


@app.route('/fetch_roster', methods=['POST'])
def fetch_roster():
    url = (request.get_json() or {}).get('url', '').strip()
    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    try:
        # Check server-side cache (30-minute TTL) to avoid hammering simleaguenirvana.com
        try:
            conn = get_db()
            cache_row = conn.execute(
                "SELECT data, fetched_at FROM roster_cache WHERE team_url = ?", (url,)
            ).fetchone()
            conn.close()
            if cache_row:
                fetched_at = cache_row[1]
                if isinstance(fetched_at, str):
                    fetched_at = datetime.fromisoformat(fetched_at)
                if datetime.utcnow() - fetched_at < timedelta(minutes=30):
                    return jsonify(json.loads(cache_row[0]))
        except Exception as e:
            app.logger.warning("non-critical error suppressed: %s", e)

        # Pass SLN cookie so auth-required roster pages load
        try:
            _rc = get_db()
            _cr = _rc.execute("SELECT value FROM settings WHERE key='sln_cookie'").fetchone()
            _rc.close()
            _ck = ((_cr[0] if _cr else None) or os.environ.get('SLN_COOKIE', '')).strip()
        except Exception:
            _ck = os.environ.get('SLN_COOKIE', '').strip()
        _rh = {'Cookie': _ck} if _ck else None
        resp = _fetch_url(url, timeout=20, headers=_rh)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, 'html.parser')
        result = _parse_roster_from_soup(soup)

        # Save to cache
        try:
            conn = get_db()
            now = datetime.utcnow().isoformat()
            if USE_POSTGRES:
                conn.execute(
                    "INSERT INTO roster_cache (team_url, data, fetched_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (team_url) DO UPDATE SET data = EXCLUDED.data, fetched_at = EXCLUDED.fetched_at",
                    (url, json.dumps(result), now)
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO roster_cache (team_url, data, fetched_at) VALUES (?, ?, ?)",
                    (url, json.dumps(result), now)
                )
            conn.commit()
            conn.close()
        except Exception as e:
            app.logger.warning("non-critical error suppressed: %s", e)

        return jsonify(result)

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out. Please check the URL.'}), 400
    except requests.exceptions.RequestException as e:
        return jsonify({'error': f'Failed to fetch page: {str(e)}'}), 400
    except Exception as e:
        return jsonify({'error': f'Error parsing roster: {str(e)}'}), 500


@app.route('/fetch_free_agents', methods=['POST'])
def fetch_free_agents():
    url = 'https://www.simleaguenirvana.com/fa/fa-pos.htm'
    try:
        # FA page requires authentication — pass the stored SLN cookie
        try:
            _db = get_db()
            _cookie_row = _db.execute("SELECT value FROM settings WHERE key='sln_cookie'").fetchone()
            _db.close()
            _cookie = ((_cookie_row[0] if _cookie_row else None) or os.environ.get('SLN_COOKIE', '')).strip()
        except Exception:
            _cookie = os.environ.get('SLN_COOKIE', '').strip()
        _headers = {'Cookie': _cookie} if _cookie else None
        resp = _fetch_url(url, timeout=20, headers=_headers)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, 'html.parser')

        players = []
        valid_positions = {'PG', 'SG', 'SF', 'PF', 'C'}

        for table in soup.find_all('table'):
            all_rows = table.find_all('tr')
            if not all_rows:
                continue

            header_row_index = None
            col_names = []
            for i, row in enumerate(all_rows):
                candidate = [
                    c.get_text(strip=True).lower()
                    for c in row.find_all(['th', 'td'])
                ]
                if 'pos' in candidate and 'reb' in candidate and 'hn' in candidate:
                    col_names = candidate
                    header_row_index = i
                    break

            if header_row_index is None:
                continue

            rows = all_rows[header_row_index + 1:]
            for row in rows:
                cells = [td.get_text(strip=True) for td in row.find_all('td')]
                if len(cells) < len(col_names):
                    continue

                d = dict(zip(col_names, cells))
                name = d.get('name', '').strip()
                pos = d.get('pos', '').strip().upper()

                if not name or pos not in valid_positions:
                    continue

                height_str = d.get('height', '')
                height_inches = parse_height_inches(height_str)

                wt_match = re.search(r'(\d+)', str(d.get('weight', '0')))
                weight = int(wt_match.group(1)) if wt_match else 0

                player = {
                    'name': name,
                    'pos': pos,
                    'age': d.get('age', ''),
                    'height': height_str,
                    'height_inches': height_inches,
                    'weight': weight,
                    'in_rating': d.get('in', ''),
                    'out': d.get('out', ''),
                    'hn': d.get('hn', ''),
                    'df': d.get('df', ''),
                    'reb': d.get('reb', ''),
                    'pot': d.get('pot', ''),
                    'last_team': d.get('last team', ''),
                    'ppg': '', 'rpg': '', 'apg': '', 'spg': '',
                    'bpg': '', 'tpg': '', 'fg_pct': '', 'ft_pct': '', 'three_pct': '',
                    'is_fa': True,
                }

                elig = compute_eligibility(player)
                player['eligible_starter'] = elig['starter']
                player['eligible_backup'] = elig['backup']

                players.append(player)

            if players:
                break

        if not players:
            return jsonify({'error': 'Could not find free agent data on this page.'}), 400

        pos_order = {'PG': 0, 'SG': 1, 'SF': 2, 'PF': 3, 'C': 4}
        players.sort(key=lambda p: (pos_order.get(p['pos'], 5), p['name']))

        return jsonify({'players': players})

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out.'}), 400
    except requests.exceptions.RequestException as e:
        return jsonify({'error': f'Failed to fetch FA page: {str(e)}'}), 400
    except Exception as e:
        return jsonify({'error': f'Error parsing FA data: {str(e)}'}), 500


def parse_salary(salary_str):
    """Parse salary string like '$2,863,892' to integer."""
    if not salary_str:
        return 0
    clean = re.sub(r'[$,\s]', '', str(salary_str))
    try:
        return int(float(clean))
    except (ValueError, TypeError):
        return 0


DRAFT_PICKS_PARSER_VERSION = 3


def _parse_draft_picks_from_soup(soup):
    return _parse_draft_pick_data(soup)['picks']


def _parse_draft_pick_data(soup):
    """Read each year/Round/Team column group without flattening nested tables."""
    picks = []
    years = set()
    seen = set()
    for table in soup.find_all('table'):
        rows = [row for row in table.find_all('tr') if row.find_parent('table') is table]
        if not any(cell.get_text(' ', strip=True).lower() == 'draft picks'
                   for row in rows for cell in row.find_all(['td', 'th'], recursive=False)):
            continue
        year_columns = {}
        for row in rows:
            columns = {}
            found_years = {}
            column = 0
            for cell in row.find_all(['td', 'th'], recursive=False):
                text = cell.get_text(' ', strip=True)
                columns[column] = text
                if re.fullmatch(r'20\d{2}', text):
                    found_years[column] = int(text)
                column += max(1, int(cell.get('colspan', 1)))
            if found_years:
                year_columns = found_years
                years.update(found_years.values())
                continue
            for column, year in year_columns.items():
                round_text = columns.get(column, '')
                team = columns.get(column + 1, '')
                if round_text not in {'1', '2'} or not team:
                    continue
                identity = (year, int(round_text), team.casefold())
                if identity not in seen:
                    seen.add(identity)
                    picks.append({'year': year, 'round': int(round_text), 'original_team': team})
    return {'picks': sorted(picks, key=lambda pick: (pick['year'], pick['round'], pick['original_team'])),
            'years': sorted(years)}


@app.route('/fetch_salary_roster', methods=['POST'])
def fetch_salary_roster():
    url = (request.get_json() or {}).get('url', '').strip()
    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    cache_key = 'salary:' + url
    try:
        conn = get_db()
        cache_row = conn.execute(
            "SELECT data, fetched_at FROM roster_cache WHERE team_url = ?", (cache_key,)
        ).fetchone()
        conn.close()
        if cache_row:
            fetched_at = cache_row[1]
            if isinstance(fetched_at, str):
                fetched_at = datetime.fromisoformat(fetched_at)
            if datetime.utcnow() - fetched_at < timedelta(hours=4):
                cached_data = json.loads(cache_row[0])
                # Bust old cache entries that don't have rating fields
                players_list = cached_data.get('players', [])
                if (players_list and players_list[0].get('in_rat')
                        and cached_data.get('draft_picks_version') == DRAFT_PICKS_PARSER_VERSION):
                    return jsonify(cached_data)
    except Exception as e:
        app.logger.warning("non-critical error suppressed: %s", e)

    try:
        # Pass SLN cookie for auth-required pages
        try:
            _sc = get_db()
            try:
                _scr = _sc.execute("SELECT value FROM settings WHERE key='sln_cookie'").fetchone()
                _sck = ((_scr[0] if _scr else None) or os.environ.get('SLN_COOKIE', '')).strip()
            finally:
                _sc.close()
        except Exception:
            _sck = os.environ.get('SLN_COOKIE', '').strip()
        _sh = {'Cookie': _sck} if _sck else None
        resp = None
        for _attempt in range(3):
            resp = _fetch_url(url, timeout=20, headers=_sh)
            if resp.status_code != 429:
                break
            time.sleep(2 ** _attempt)  # 1s, 2s, 4s backoff
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, 'html.parser')

        team_name = ''
        title_tag = soup.find('title')
        if title_tag:
            team_name = title_tag.get_text(strip=True)

        players = []

        # SLN pages use nested tables. find_all('tr') on the outer table
        # recurses into all nested tables, producing wrong row counts and
        # shifted indices. Using recursive=False gets only the direct child
        # rows of each table, which correctly isolates the salary table.
        # Note: SLN uses <td> for ALL cells including column headers (no <th>).
        for table in soup.find_all('table'):
            rows = table.find_all('tr', recursive=False)
            if not rows:
                tbody = table.find('tbody', recursive=False)
                if tbody:
                    rows = tbody.find_all('tr', recursive=False)
            if not rows:
                continue

            # Find the header row that has both 'name' and 'year 1' columns
            header_row_index = None
            year1_idx = None
            for i, row in enumerate(rows):
                cols = [c.get_text(strip=True).lower() for c in row.find_all('td')]
                if 'name' in cols and 'year 1' in cols:
                    year1_idx = cols.index('year 1')
                    header_row_index = i
                    break

            if header_row_index is None:
                continue

            for row in rows[header_row_index + 1:]:
                # Player name is always wrapped in an <a> tag on SLN pages
                name_tag = row.find('a')
                if not name_tag:
                    continue
                name = name_tag.get_text(strip=True)
                if not name:
                    continue
                td_cells = [c.get_text(strip=True) for c in row.find_all('td')]
                if len(td_cells) <= year1_idx:
                    continue
                salary = parse_salary(td_cells[year1_idx])
                players.append({'name': name, 'salary': salary})

            if players:
                break

        if not players:
            return jsonify({'error': 'Could not find salary data (Year 1 column) on this page.'}), 400

        # Parse abilities from same page using the working _parse_roster_from_soup function
        # (avoids nested-table issues that break a naive loop approach)
        try:
            abilities_result = _parse_roster_from_soup(soup)
            abilities_map = {p['name'].lower(): {
                'in_rat': p.get('in_rating', ''),
                'out': p.get('out', ''),
                'hn': p.get('hn', ''),
                'df': p.get('df', ''),
                'reb': p.get('reb', ''),
            } for p in abilities_result['players']}
            if not abilities_map:
                app.logger.warning('fetch_salary_roster: abilities_map empty after parse for %s', url)
        except Exception as e:
            app.logger.warning('fetch_salary_roster: abilities parsing failed for %s: %s', url, e)
            abilities_map = {}

        # Log any salary players that didn't match an abilities entry (name mismatch)
        unmatched = [p['name'] for p in players if not abilities_map.get(p['name'].lower())]
        if unmatched and abilities_map:
            app.logger.warning('fetch_salary_roster: %d unmatched names for %s: %s', len(unmatched), url, unmatched[:5])

        # Merge ratings into salary players
        for p in players:
            ab = abilities_map.get(p['name'].lower(), {})
            p['in_rat'] = ab.get('in_rat', '')
            p['out'] = ab.get('out', '')
            p['hn'] = ab.get('hn', '')
            p['df'] = ab.get('df', '')
            p['reb'] = ab.get('reb', '')

        # Add cut players Year 1 salary to total
        cut_salary = 0
        for table in soup.find_all('table'):
            rows = table.find_all('tr', recursive=False)
            if not rows:
                tbody = table.find('tbody', recursive=False)
                if tbody:
                    rows = tbody.find_all('tr', recursive=False)
            for row in rows:
                all_tds = [c.get_text(strip=True) for c in row.find_all('td')]
                lower = [t.lower() for t in all_tds]
                if 'cut players:' not in lower:
                    continue
                total_pos = next((i for i, t in enumerate(lower) if t == 'total'), None)
                if total_pos is not None and total_pos + 1 < len(all_tds):
                    cut_salary = parse_salary(all_tds[total_pos + 1])
                break
            if cut_salary:
                break

        total_salary = sum(p['salary'] for p in players) + cut_salary
        pick_data = _parse_draft_pick_data(soup)
        result = {'players': players, 'team_name': team_name, 'total_salary': total_salary,
                  'draft_picks': pick_data['picks'], 'draft_pick_years': pick_data['years'],
                  'draft_picks_version': DRAFT_PICKS_PARSER_VERSION}

        try:
            conn = get_db()
            now = datetime.utcnow().isoformat()
            if USE_POSTGRES:
                conn.execute(
                    "INSERT INTO roster_cache (team_url, data, fetched_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (team_url) DO UPDATE SET data = EXCLUDED.data, fetched_at = EXCLUDED.fetched_at",
                    (cache_key, json.dumps(result), now)
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO roster_cache (team_url, data, fetched_at) VALUES (?, ?, ?)",
                    (cache_key, json.dumps(result), now)
                )
            conn.commit()
            conn.close()
        except Exception as e:
            app.logger.warning("non-critical error suppressed: %s", e)

        return jsonify(result)

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out.'}), 400
    except requests.exceptions.RequestException as e:
        return jsonify({'error': f'Failed to fetch page: {str(e)}'}), 400
    except Exception as e:
        return jsonify({'error': f'Error parsing salary data: {str(e)}'}), 500


def _parse_salary_roster_from_soup(soup):
    """Parse salary + abilities from a BeautifulSoup roster page. Returns the same
    structure as fetch_salary_roster so client-side fallback works identically."""
    team_name = ''
    title_tag = soup.find('title')
    if title_tag:
        team_name = title_tag.get_text(strip=True)

    players = []
    for table in soup.find_all('table'):
        rows = table.find_all('tr', recursive=False)
        if not rows:
            tbody = table.find('tbody', recursive=False)
            if tbody:
                rows = tbody.find_all('tr', recursive=False)
        if not rows:
            continue
        header_row_index = None
        year1_idx = None
        for i, row in enumerate(rows):
            cols = [c.get_text(strip=True).lower() for c in row.find_all('td')]
            if 'name' in cols and 'year 1' in cols:
                year1_idx = cols.index('year 1')
                header_row_index = i
                break
        if header_row_index is None:
            continue
        for row in rows[header_row_index + 1:]:
            name_tag = row.find('a')
            if not name_tag:
                continue
            name = name_tag.get_text(strip=True)
            if not name:
                continue
            td_cells = [c.get_text(strip=True) for c in row.find_all('td')]
            if len(td_cells) <= year1_idx:
                continue
            salary = parse_salary(td_cells[year1_idx])
            players.append({'name': name, 'salary': salary})
        if players:
            break

    if not players:
        raise ValueError('Could not find salary data (Year 1 column) on this page.')

    try:
        abilities_result = _parse_roster_from_soup(soup)
        abilities_map = {p['name'].lower(): {
            'in_rat': p.get('in_rating', ''), 'out': p.get('out', ''),
            'hn': p.get('hn', ''), 'df': p.get('df', ''), 'reb': p.get('reb', ''),
        } for p in abilities_result['players']}
    except Exception:
        abilities_map = {}

    for p in players:
        ab = abilities_map.get(p['name'].lower(), {})
        p['in_rat'] = ab.get('in_rat', '')
        p['out'] = ab.get('out', '')
        p['hn'] = ab.get('hn', '')
        p['df'] = ab.get('df', '')
        p['reb'] = ab.get('reb', '')

    cut_salary = 0
    for table in soup.find_all('table'):
        rows = table.find_all('tr', recursive=False)
        if not rows:
            tbody = table.find('tbody', recursive=False)
            if tbody:
                rows = tbody.find_all('tr', recursive=False)
        for row in rows:
            all_tds = [c.get_text(strip=True) for c in row.find_all('td')]
            lower = [t.lower() for t in all_tds]
            if 'cut players:' not in lower:
                continue
            total_pos = next((i for i, t in enumerate(lower) if t == 'total'), None)
            if total_pos is not None and total_pos + 1 < len(all_tds):
                cut_salary = parse_salary(all_tds[total_pos + 1])
            break
        if cut_salary:
            break

    total_salary = sum(p['salary'] for p in players) + cut_salary
    pick_data = _parse_draft_pick_data(soup)
    return {'players': players, 'team_name': team_name, 'total_salary': total_salary,
            'draft_picks': pick_data['picks'], 'draft_pick_years': pick_data['years'],
            'draft_picks_version': DRAFT_PICKS_PARSER_VERSION}


@app.route('/parse_salary_roster_html', methods=['POST'])
def parse_salary_roster_html():
    html = (request.json or {}).get('html', '').strip()
    if not html:
        return jsonify({'error': 'No HTML provided'}), 400
    try:
        soup = BeautifulSoup(html, 'html.parser')
        result = _parse_salary_roster_from_soup(soup)
        return jsonify(result)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'Error parsing salary data: {str(e)}'}), 500


# ── Static draft player pool (2044 class) ──────────────────────────────────
# Source: https://www.simleaguenirvana.com/draft/draftplayers-pot.htm
DRAFT_PLAYER_POOL = [
    {'id': '2044-355', 'name': 'Lorenzo Isom', 'pos': 'SF', 'ht': '6\'8"', 'wt': '220', 'age': '20', 'in_rat': 'C+', 'out_rat': 'B+', 'hn': 'C', 'df': 'C', 'reb': 'C+', 'pot': 'A', 'srp': 1, 'sri': 35, 'sro': 3, 'srh': 29, 'srd': 50, 'srr': 9},
    {'id': '2044-139', 'name': 'Bishop Holloway', 'pos': 'C', 'ht': '7\'1"', 'wt': '260', 'age': '20', 'in_rat': 'B', 'out_rat': 'C-', 'hn': 'D+', 'df': 'B+', 'reb': 'B-', 'pot': 'A', 'srp': 2, 'sri': 1, 'sro': 66, 'srh': 65, 'srd': 2, 'srr': 2},
    {'id': '2044-242', 'name': 'Rashawn Dantzler', 'pos': 'PF', 'ht': '6\'11"', 'wt': '240', 'age': '21', 'in_rat': 'B', 'out_rat': 'B-', 'hn': 'C-', 'df': 'C', 'reb': 'C+', 'pot': 'A', 'srp': 3, 'sri': 2, 'sro': 23, 'srh': 45, 'srd': 63, 'srr': 17},
    {'id': '2044-441', 'name': 'Davonte Richardson', 'pos': 'SG', 'ht': '6\'6"', 'wt': '200', 'age': '20', 'in_rat': 'B', 'out_rat': 'C+', 'hn': 'C+', 'df': 'C+', 'reb': 'C', 'pot': 'A', 'srp': 4, 'sri': 6, 'sro': 45, 'srh': 17, 'srd': 33, 'srr': 49},
    {'id': '2044-478', 'name': 'Rayshawn Ruffin', 'pos': 'PG', 'ht': '6\'2"', 'wt': '200', 'age': '20', 'in_rat': 'B-', 'out_rat': 'C', 'hn': 'C+', 'df': 'C', 'reb': 'C', 'pot': 'A', 'srp': 5, 'sri': 8, 'sro': 62, 'srh': 23, 'srd': 54, 'srr': 43},
    {'id': '2044-148', 'name': "Jo'Van Bannister", 'pos': 'C', 'ht': '6\'11"', 'wt': '240', 'age': '21', 'in_rat': 'C+', 'out_rat': 'B-', 'hn': 'C-', 'df': 'B-', 'reb': 'B-', 'pot': 'A', 'srp': 6, 'sri': 17, 'sro': 22, 'srh': 51, 'srd': 13, 'srr': 3},
    {'id': '2044-358', 'name': 'Quentin Maddox', 'pos': 'SF', 'ht': '6\'8"', 'wt': '215', 'age': '21', 'in_rat': 'C+', 'out_rat': 'B', 'hn': 'C', 'df': 'C+', 'reb': 'C', 'pot': 'A', 'srp': 7, 'sri': 25, 'sro': 11, 'srh': 35, 'srd': 43, 'srr': 40},
    {'id': '2044-283', 'name': 'Ulysses Trammell', 'pos': 'PF', 'ht': '6\'9"', 'wt': '235', 'age': '21', 'in_rat': 'C+', 'out_rat': 'C+', 'hn': 'C-', 'df': 'B-', 'reb': 'C', 'pot': 'A', 'srp': 8, 'sri': 23, 'sro': 40, 'srh': 55, 'srd': 14, 'srr': 20},
    {'id': '2044-482', 'name': 'Vernon Jennings', 'pos': 'PG', 'ht': '6\'3"', 'wt': '205', 'age': '21', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C+', 'df': 'C+', 'reb': 'C-', 'pot': 'A', 'srp': 9, 'sri': 51, 'sro': 46, 'srh': 18, 'srd': 40, 'srr': 62},
    {'id': '2044-445', 'name': 'Fabian Montague', 'pos': 'SG', 'ht': '6\'6"', 'wt': '185', 'age': '23', 'in_rat': 'C+', 'out_rat': 'B', 'hn': 'B', 'df': 'C', 'reb': 'C', 'pot': 'A', 'srp': 10, 'sri': 33, 'sro': 9, 'srh': 9, 'srd': 51, 'srr': 35},
    {'id': '2044-360', 'name': 'Marquel Teague', 'pos': 'SF', 'ht': '6\'9"', 'wt': '210', 'age': '21', 'in_rat': 'C', 'out_rat': 'B+', 'hn': 'C', 'df': 'B', 'reb': 'C-', 'pot': 'B', 'srp': 11, 'sri': 47, 'sro': 6, 'srh': 34, 'srd': 9, 'srr': 51},
    {'id': '2044-483', 'name': 'Dexter Gainey', 'pos': 'PG', 'ht': '6\'3"', 'wt': '180', 'age': '20', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'B', 'df': 'C+', 'reb': 'C-', 'pot': 'B', 'srp': 12, 'sri': 63, 'sro': 38, 'srh': 10, 'srd': 41, 'srr': 66},
    {'id': '2044-447', 'name': 'Lavell Hatcher', 'pos': 'SG', 'ht': '6\'3"', 'wt': '195', 'age': '20', 'in_rat': 'B-', 'out_rat': 'B-', 'hn': 'C', 'df': 'C', 'reb': 'C-', 'pot': 'B', 'srp': 13, 'sri': 7, 'sro': 18, 'srh': 25, 'srd': 66, 'srr': 55},
    {'id': '2044-149', 'name': 'Ferris Yates', 'pos': 'C', 'ht': '6\'11"', 'wt': '230', 'age': '20', 'in_rat': 'C+', 'out_rat': 'B', 'hn': 'C', 'df': 'C+', 'reb': 'C+', 'pot': 'B', 'srp': 14, 'sri': 34, 'sro': 7, 'srh': 33, 'srd': 30, 'srr': 10},
    {'id': '2044-150', 'name': 'Darian Peebles', 'pos': 'C', 'ht': '6\'10"', 'wt': '250', 'age': '21', 'in_rat': 'B', 'out_rat': 'C-', 'hn': 'D', 'df': 'C+', 'reb': 'C+', 'pot': 'B', 'srp': 15, 'sri': 3, 'sro': 70, 'srh': 73, 'srd': 44, 'srr': 12},
    {'id': '2044-362', 'name': 'Yusuf Lindqvist', 'pos': 'SF', 'ht': '6\'7"', 'wt': '225', 'age': '21', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'C', 'df': 'C+', 'reb': 'C-', 'pot': 'B', 'srp': 16, 'sri': 67, 'sro': 50, 'srh': 30, 'srd': 46, 'srr': 53},
    {'id': '2044-451', 'name': 'Uriah Aikens', 'pos': 'SG', 'ht': '6\'4"', 'wt': '180', 'age': '20', 'in_rat': 'B-', 'out_rat': 'B', 'hn': 'C+', 'df': 'B-', 'reb': 'C-', 'pot': 'B', 'srp': 17, 'sri': 16, 'sro': 12, 'srh': 24, 'srd': 19, 'srr': 56},
    {'id': '2044-291', 'name': "Da'Marcus Vick", 'pos': 'PF', 'ht': '6\'9"', 'wt': '210', 'age': '21', 'in_rat': 'B-', 'out_rat': 'D-', 'hn': 'D-', 'df': 'B', 'reb': 'C+', 'pot': 'B', 'srp': 18, 'sri': 10, 'sro': 75, 'srh': 75, 'srd': 11, 'srr': 8},
    {'id': '2044-366', 'name': 'Nico Sheffield', 'pos': 'SF', 'ht': '6\'7"', 'wt': '213', 'age': '21', 'in_rat': 'B-', 'out_rat': 'C+', 'hn': 'C-', 'df': 'B+', 'reb': 'C', 'pot': 'B', 'srp': 19, 'sri': 12, 'sro': 43, 'srh': 46, 'srd': 6, 'srr': 44},
    {'id': '2044-292', 'name': 'Dashaun Upshaw', 'pos': 'PF', 'ht': '6\'11"', 'wt': '230', 'age': '21', 'in_rat': 'C+', 'out_rat': 'B+', 'hn': 'D', 'df': 'B-', 'reb': 'C', 'pot': 'B', 'srp': 20, 'sri': 31, 'sro': 4, 'srh': 70, 'srd': 16, 'srr': 30},
    {'id': '2044-293', 'name': 'Orlando Underwood', 'pos': 'PF', 'ht': '6\'9"', 'wt': '225', 'age': '20', 'in_rat': 'C+', 'out_rat': 'B', 'hn': 'C-', 'df': 'C', 'reb': 'C+', 'pot': 'B', 'srp': 21, 'sri': 32, 'sro': 14, 'srh': 59, 'srd': 64, 'srr': 18},
    {'id': '2044-365', 'name': 'Trayvon Pruitt', 'pos': 'SF', 'ht': '6\'9"', 'wt': '210', 'age': '20', 'in_rat': 'B-', 'out_rat': 'C', 'hn': 'C', 'df': 'C+', 'reb': 'C', 'pot': 'B', 'srp': 22, 'sri': 11, 'sro': 51, 'srh': 38, 'srd': 26, 'srr': 41},
    {'id': '2044-484', 'name': 'Deonte Lockett', 'pos': 'PG', 'ht': '6\'2"', 'wt': '180', 'age': '22', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'B', 'df': 'B+', 'reb': 'C', 'pot': 'B', 'srp': 23, 'sri': 59, 'sro': 34, 'srh': 4, 'srd': 3, 'srr': 50},
    {'id': '2044-488', 'name': 'Sullivan Vickers', 'pos': 'PG', 'ht': '6\'3"', 'wt': '185', 'age': '23', 'in_rat': 'C', 'out_rat': 'B', 'hn': 'B-', 'df': 'B-', 'reb': 'C-', 'pot': 'B', 'srp': 24, 'sri': 69, 'sro': 15, 'srh': 12, 'srd': 20, 'srr': 63},
    {'id': '2044-151', 'name': 'Omari Zimmerman', 'pos': 'C', 'ht': '6\'10"', 'wt': '270', 'age': '22', 'in_rat': 'B', 'out_rat': 'D+', 'hn': 'D', 'df': 'C', 'reb': 'B-', 'pot': 'B', 'srp': 25, 'sri': 4, 'sro': 72, 'srh': 74, 'srd': 48, 'srr': 4},
    {'id': '2044-297', 'name': 'Percy Grimsley', 'pos': 'PF', 'ht': '6\'9"', 'wt': '210', 'age': '20', 'in_rat': 'C', 'out_rat': 'B', 'hn': 'C+', 'df': 'C+', 'reb': 'C', 'pot': 'B', 'srp': 26, 'sri': 56, 'sro': 8, 'srh': 14, 'srd': 45, 'srr': 27},
    {'id': '2044-372', 'name': "De'Shawn Tarver", 'pos': 'SF', 'ht': '6\'9"', 'wt': '223', 'age': '20', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'B+', 'df': 'C+', 'reb': 'C', 'pot': 'B', 'srp': 27, 'sri': 21, 'sro': 59, 'srh': 2, 'srd': 27, 'srr': 22},
    {'id': '2044-490', 'name': 'Kyree Kowalski', 'pos': 'PG', 'ht': '6\'6"', 'wt': '206', 'age': '22', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'B-', 'df': 'C', 'reb': 'C-', 'pot': 'B', 'srp': 28, 'sri': 43, 'sro': 28, 'srh': 11, 'srd': 57, 'srr': 69},
    {'id': '2044-152', 'name': 'Paxton Quarry', 'pos': 'C', 'ht': '6\'10"', 'wt': '220', 'age': '21', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C-', 'df': 'C', 'reb': 'C', 'pot': 'B', 'srp': 29, 'sri': 44, 'sro': 16, 'srh': 44, 'srd': 59, 'srr': 26},
    {'id': '2044-296', 'name': 'Foster Rawls', 'pos': 'PF', 'ht': '6\'10"', 'wt': '210', 'age': '20', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'D', 'df': 'C+', 'reb': 'C', 'pot': 'B', 'srp': 30, 'sri': 20, 'sro': 55, 'srh': 71, 'srd': 25, 'srr': 38},
    {'id': '2044-380', 'name': 'Cairo Kilgore', 'pos': 'SF', 'ht': '6\'7"', 'wt': '214', 'age': '21', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C-', 'df': 'C+', 'reb': 'C-', 'pot': 'B', 'srp': 31, 'sri': 54, 'sro': 37, 'srh': 48, 'srd': 32, 'srr': 54},
    {'id': '2044-452', 'name': 'Leland Beaumont', 'pos': 'SG', 'ht': '6\'6"', 'wt': '215', 'age': '21', 'in_rat': 'B-', 'out_rat': 'B-', 'hn': 'B', 'df': 'C+', 'reb': 'C', 'pot': 'B', 'srp': 32, 'sri': 13, 'sro': 19, 'srh': 6, 'srd': 28, 'srr': 42},
    {'id': '2044-486', 'name': 'Idris Fenwick', 'pos': 'PG', 'ht': '6\'3"', 'wt': '195', 'age': '21', 'in_rat': 'C-', 'out_rat': 'B-', 'hn': 'B', 'df': 'B', 'reb': 'C-', 'pot': 'B', 'srp': 33, 'sri': 73, 'sro': 27, 'srh': 5, 'srd': 10, 'srr': 67},
    {'id': '2044-491', 'name': 'Reuben Petrovic', 'pos': 'PG', 'ht': '6\'4"', 'wt': '200', 'age': '21', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'B-', 'df': 'C+', 'reb': 'D+', 'pot': 'B', 'srp': 34, 'sri': 70, 'sro': 54, 'srh': 13, 'srd': 47, 'srr': 71},
    {'id': '2044-455', 'name': 'Nehemiah Rutledge', 'pos': 'SG', 'ht': '6\'5"', 'wt': '175', 'age': '20', 'in_rat': 'B-', 'out_rat': 'C', 'hn': 'C+', 'df': 'C-', 'reb': 'C', 'pot': 'B', 'srp': 35, 'sri': 14, 'sro': 52, 'srh': 22, 'srd': 73, 'srr': 39},
    {'id': '2044-454', 'name': 'Demarcus Ainsley', 'pos': 'SG', 'ht': '6\'7"', 'wt': '210', 'age': '21', 'in_rat': 'C+', 'out_rat': 'B-', 'hn': 'C', 'df': 'C', 'reb': 'C+', 'pot': 'B', 'srp': 36, 'sri': 26, 'sro': 25, 'srh': 40, 'srd': 61, 'srr': 19},
    {'id': '2044-190', 'name': 'Jaquan Upton', 'pos': 'C', 'ht': '6\'10"', 'wt': '220', 'age': '23', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'D+', 'df': 'C', 'reb': 'B', 'pot': 'C', 'srp': 37, 'sri': 39, 'sro': 64, 'srh': 62, 'srd': 49, 'srr': 1},
    {'id': '2044-312', 'name': 'Kendall Oxendine', 'pos': 'PF', 'ht': '6\'9"', 'wt': '210', 'age': '22', 'in_rat': 'C+', 'out_rat': 'C+', 'hn': 'C+', 'df': 'C+', 'reb': 'C+', 'pot': 'C', 'srp': 38, 'sri': 29, 'sro': 36, 'srh': 20, 'srd': 42, 'srr': 14},
    {'id': '2044-322', 'name': 'Octavius Salazar', 'pos': 'PF', 'ht': '6\'9"', 'wt': '215', 'age': '20', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C-', 'df': 'C', 'reb': 'C', 'pot': 'C', 'srp': 39, 'sri': 46, 'sro': 21, 'srh': 60, 'srd': 53, 'srr': 31},
    {'id': '2044-392', 'name': 'Jonathan Okonkwo', 'pos': 'SF', 'ht': '6\'6"', 'wt': '225', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C+', 'hn': 'C', 'df': 'B', 'reb': 'C', 'pot': 'C', 'srp': 40, 'sri': 36, 'sro': 44, 'srh': 32, 'srd': 12, 'srr': 33},
    {'id': '2044-457', 'name': 'Emmanuel Quillen', 'pos': 'SG', 'ht': '6\'5"', 'wt': '190', 'age': '21', 'in_rat': 'C', 'out_rat': 'B', 'hn': 'C+', 'df': 'C', 'reb': 'C-', 'pot': 'C', 'srp': 41, 'sri': 57, 'sro': 10, 'srh': 16, 'srd': 67, 'srr': 60},
    {'id': '2044-182', 'name': 'Beckett Yarbrough', 'pos': 'C', 'ht': '7\'1"', 'wt': '230', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C+', 'hn': 'C-', 'df': 'C+', 'reb': 'C+', 'pot': 'C', 'srp': 42, 'sri': 22, 'sro': 30, 'srh': 57, 'srd': 31, 'srr': 13},
    {'id': '2044-495', 'name': 'Jabari Scruggs', 'pos': 'PG', 'ht': '6\'1"', 'wt': '175', 'age': '22', 'in_rat': 'C', 'out_rat': 'C-', 'hn': 'B', 'df': 'A', 'reb': 'D+', 'pot': 'C', 'srp': 43, 'sri': 60, 'sro': 71, 'srh': 7, 'srd': 1, 'srr': 74},
    {'id': '2044-162', 'name': 'Tariq Kersey', 'pos': 'C', 'ht': '7\'0"', 'wt': '220', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C-', 'hn': 'C-', 'df': 'C', 'reb': 'C+', 'pot': 'C', 'srp': 44, 'sri': 18, 'sro': 67, 'srh': 58, 'srd': 56, 'srr': 7},
    {'id': '2044-208', 'name': 'Jalil Fontenot', 'pos': 'C', 'ht': '7\'0"', 'wt': '240', 'age': '22', 'in_rat': 'C+', 'out_rat': 'C-', 'hn': 'D+', 'df': 'B-', 'reb': 'C', 'pot': 'C', 'srp': 45, 'sri': 19, 'sro': 68, 'srh': 63, 'srd': 21, 'srr': 29},
    {'id': '2044-402', 'name': 'Winston Keene', 'pos': 'SF', 'ht': '6\'7"', 'wt': '230', 'age': '22', 'in_rat': 'B', 'out_rat': 'C-', 'hn': 'C-', 'df': 'B-', 'reb': 'C-', 'pot': 'C', 'srp': 46, 'sri': 5, 'sro': 69, 'srh': 49, 'srd': 22, 'srr': 52},
    {'id': '2044-434', 'name': 'Clayton Ellison', 'pos': 'SF', 'ht': '6\'7"', 'wt': '205', 'age': '21', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C+', 'df': 'B', 'reb': 'C', 'pot': 'C', 'srp': 47, 'sri': 55, 'sro': 24, 'srh': 15, 'srd': 8, 'srr': 36},
    {'id': '2044-456', 'name': 'Maxwell Quintero', 'pos': 'SG', 'ht': '6\'7"', 'wt': '205', 'age': '21', 'in_rat': 'C', 'out_rat': 'A-', 'hn': 'B+', 'df': 'C-', 'reb': 'C', 'pot': 'C', 'srp': 48, 'sri': 68, 'sro': 1, 'srh': 3, 'srd': 75, 'srr': 45},
    {'id': '2044-192', 'name': 'Matteo Maddux', 'pos': 'C', 'ht': '6\'8"', 'wt': '245', 'age': '20', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'D+', 'df': 'B-', 'reb': 'B-', 'pot': 'C', 'srp': 49, 'sri': 50, 'sro': 49, 'srh': 67, 'srd': 18, 'srr': 6},
    {'id': '2044-193', 'name': 'Sheldon Fulton', 'pos': 'C', 'ht': '7\'0"', 'wt': '235', 'age': '22', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'C-', 'df': 'C+', 'reb': 'C', 'pot': 'C', 'srp': 50, 'sri': 28, 'sro': 65, 'srh': 52, 'srd': 34, 'srr': 24},
    {'id': '2044-422', 'name': 'Gideon Crowder', 'pos': 'SF', 'ht': '6\'6"', 'wt': '215', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C+', 'hn': 'C+', 'df': 'B-', 'reb': 'C', 'pot': 'C', 'srp': 51, 'sri': 30, 'sro': 31, 'srh': 21, 'srd': 15, 'srr': 37},
    {'id': '2044-439', 'name': 'Kamari Fontaine', 'pos': 'SF', 'ht': '6\'7"', 'wt': '210', 'age': '22', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C', 'df': 'B-', 'reb': 'C', 'pot': 'C', 'srp': 52, 'sri': 53, 'sro': 32, 'srh': 39, 'srd': 24, 'srr': 47},
    {'id': '2044-320', 'name': 'Kirby Palmore', 'pos': 'PF', 'ht': '6\'11"', 'wt': '250', 'age': '22', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'D+', 'df': 'B+', 'reb': 'C', 'pot': 'C', 'srp': 53, 'sri': 42, 'sro': 63, 'srh': 64, 'srd': 4, 'srr': 28},
    {'id': '2044-323', 'name': 'Wendell Rhodes', 'pos': 'PF', 'ht': '6\'11"', 'wt': '215', 'age': '22', 'in_rat': 'C', 'out_rat': 'A-', 'hn': 'D', 'df': 'C', 'reb': 'C', 'pot': 'C', 'srp': 54, 'sri': 62, 'sro': 2, 'srh': 72, 'srd': 69, 'srr': 32},
    {'id': '2044-418', 'name': 'Rodrigo Linwood', 'pos': 'SF', 'ht': '6\'6"', 'wt': '220', 'age': '23', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C-', 'df': 'B-', 'reb': 'C', 'pot': 'C', 'srp': 55, 'sri': 48, 'sro': 17, 'srh': 61, 'srd': 23, 'srr': 34},
    {'id': '2044-459', 'name': 'Tyrese Orr', 'pos': 'SG', 'ht': '6\'6"', 'wt': '214', 'age': '20', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'C-', 'df': 'B-', 'reb': 'C', 'pot': 'C', 'srp': 56, 'sri': 37, 'sro': 60, 'srh': 47, 'srd': 17, 'srr': 46},
    {'id': '2044-505', 'name': 'Hollis Rowe', 'pos': 'PG', 'ht': '6\'2"', 'wt': '195', 'age': '21', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C+', 'df': 'C+', 'reb': 'C-', 'pot': 'C', 'srp': 57, 'sri': 61, 'sro': 39, 'srh': 19, 'srd': 37, 'srr': 70},
    {'id': '2044-508', 'name': 'Everett Oakes', 'pos': 'PG', 'ht': '6\'4"', 'wt': '185', 'age': '21', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C', 'df': 'C', 'reb': 'C-', 'pot': 'C', 'srp': 58, 'sri': 66, 'sro': 47, 'srh': 27, 'srd': 55, 'srr': 64},
    {'id': '2044-154', 'name': 'Gavin Vance', 'pos': 'C', 'ht': '6\'10"', 'wt': '225', 'age': '22', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'D+', 'df': 'B', 'reb': 'B-', 'pot': 'C', 'srp': 59, 'sri': 38, 'sro': 29, 'srh': 66, 'srd': 7, 'srr': 5},
    {'id': '2044-474', 'name': 'Javon Iverson', 'pos': 'SG', 'ht': '6\'5"', 'wt': '200', 'age': '23', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C-', 'df': 'C+', 'reb': 'C-', 'pot': 'C', 'srp': 60, 'sri': 49, 'sro': 35, 'srh': 43, 'srd': 39, 'srr': 58},
    {'id': '2044-507', 'name': 'Enzo Oglesby', 'pos': 'PG', 'ht': '5\'11"', 'wt': '170', 'age': '20', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'B', 'df': 'B+', 'reb': 'D+', 'pot': 'C', 'srp': 61, 'sri': 71, 'sro': 41, 'srh': 8, 'srd': 5, 'srr': 72},
    {'id': '2044-338', 'name': 'Nathaniel Bledsoe', 'pos': 'PF', 'ht': '6\'11"', 'wt': '238', 'age': '23', 'in_rat': 'B-', 'out_rat': 'B+', 'hn': 'C', 'df': 'C+', 'reb': 'C', 'pot': 'C', 'srp': 62, 'sri': 15, 'sro': 5, 'srh': 36, 'srd': 29, 'srr': 21},
    {'id': '2044-473', 'name': 'Montrell Stallworth', 'pos': 'SG', 'ht': '6\'5"', 'wt': '175', 'age': '21', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C', 'df': 'C+', 'reb': 'C-', 'pot': 'C', 'srp': 63, 'sri': 41, 'sro': 26, 'srh': 31, 'srd': 36, 'srr': 61},
    {'id': '2044-194', 'name': 'Jamarion Marchand', 'pos': 'C', 'ht': '7\'1"', 'wt': '240', 'age': '23', 'in_rat': 'B-', 'out_rat': 'C+', 'hn': 'C-', 'df': 'C', 'reb': 'C+', 'pot': 'C', 'srp': 64, 'sri': 9, 'sro': 42, 'srh': 53, 'srd': 68, 'srr': 11},
    {'id': '2044-467', 'name': 'Knox Deloach', 'pos': 'SG', 'ht': '6\'4"', 'wt': '180', 'age': '23', 'in_rat': 'C', 'out_rat': 'B-', 'hn': 'C', 'df': 'C', 'reb': 'C-', 'pot': 'C', 'srp': 65, 'sri': 58, 'sro': 20, 'srh': 41, 'srd': 52, 'srr': 57},
    {'id': '2044-512', 'name': "Ma'Lik Northcutt", 'pos': 'PG', 'ht': '6\'2"', 'wt': '164', 'age': '20', 'in_rat': 'C-', 'out_rat': 'C+', 'hn': 'C', 'df': 'C', 'reb': 'D+', 'pot': 'C', 'srp': 66, 'sri': 75, 'sro': 48, 'srh': 28, 'srd': 65, 'srr': 75},
    {'id': '2044-347', 'name': 'Cortez Cranford', 'pos': 'PF', 'ht': '6\'10"', 'wt': '220', 'age': '21', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'D+', 'df': 'C', 'reb': 'C', 'pot': 'C', 'srp': 67, 'sri': 40, 'sro': 57, 'srh': 68, 'srd': 58, 'srr': 25},
    {'id': '2044-352', 'name': 'Alonzo Redmond', 'pos': 'PF', 'ht': '6\'11"', 'wt': '210', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'D+', 'df': 'C', 'reb': 'C+', 'pot': 'C', 'srp': 68, 'sri': 24, 'sro': 58, 'srh': 69, 'srd': 60, 'srr': 15},
    {'id': '2044-465', 'name': 'Lamar Westbrook', 'pos': 'SG', 'ht': '6\'7"', 'wt': '192', 'age': '22', 'in_rat': 'C-', 'out_rat': 'B', 'hn': 'C-', 'df': 'C-', 'reb': 'C-', 'pot': 'C', 'srp': 69, 'sri': 72, 'sro': 13, 'srh': 56, 'srd': 74, 'srr': 68},
    {'id': '2044-506', 'name': 'Harlan Hendley', 'pos': 'PG', 'ht': '6\'3"', 'wt': '205', 'age': '23', 'in_rat': 'C+', 'out_rat': 'C', 'hn': 'B+', 'df': 'C+', 'reb': 'C-', 'pot': 'C', 'srp': 70, 'sri': 27, 'sro': 61, 'srh': 1, 'srd': 38, 'srr': 59},
    {'id': '2044-210', 'name': 'Elton Norris', 'pos': 'C', 'ht': '6\'11"', 'wt': '250', 'age': '23', 'in_rat': 'C', 'out_rat': 'D', 'hn': 'C-', 'df': 'C+', 'reb': 'C+', 'pot': 'D', 'srp': 71, 'sri': 45, 'sro': 74, 'srh': 54, 'srd': 35, 'srr': 16},
    {'id': '2044-353', 'name': 'Thaddeus Gaither', 'pos': 'PF', 'ht': '6\'9"', 'wt': '235', 'age': '23', 'in_rat': 'C', 'out_rat': 'D+', 'hn': 'C', 'df': 'C', 'reb': 'C', 'pot': 'D', 'srp': 72, 'sri': 52, 'sro': 73, 'srh': 37, 'srd': 62, 'srr': 23},
    {'id': '2044-440', 'name': "Ke'Andre Goins", 'pos': 'SF', 'ht': '6\'7"', 'wt': '210', 'age': '23', 'in_rat': 'C', 'out_rat': 'C+', 'hn': 'C-', 'df': 'C', 'reb': 'C', 'pot': 'D', 'srp': 73, 'sri': 64, 'sro': 33, 'srh': 50, 'srd': 70, 'srr': 48},
    {'id': '2044-477', 'name': 'Keontae Boudreaux', 'pos': 'SG', 'ht': '6\'5"', 'wt': '201', 'age': '21', 'in_rat': 'C', 'out_rat': 'C', 'hn': 'C', 'df': 'C', 'reb': 'C-', 'pot': 'D', 'srp': 74, 'sri': 65, 'sro': 53, 'srh': 42, 'srd': 72, 'srr': 65},
    {'id': '2044-518', 'name': 'Armand Moncrief', 'pos': 'PG', 'ht': '6\'4"', 'wt': '175', 'age': '22', 'in_rat': 'C-', 'out_rat': 'C', 'hn': 'C', 'df': 'C', 'reb': 'D+', 'pot': 'D', 'srp': 75, 'sri': 74, 'sro': 56, 'srh': 26, 'srd': 71, 'srr': 73},
]

@app.route('/flush_salary_cache', methods=['POST'])
def flush_salary_cache():
    """Delete all cached salary roster entries so TF re-fetches fresh data from SLN."""
    try:
        conn = get_db()
        if USE_POSTGRES:
            conn.execute("DELETE FROM roster_cache WHERE team_url LIKE 'salary:%'")
            conn.commit()
        else:
            conn.execute("DELETE FROM roster_cache WHERE team_url LIKE 'salary:%'")
            conn.commit()
        conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


DRAFT_POOL_VERSION = ','.join(p['name'] for p in DRAFT_PLAYER_POOL)
DRAFT_POOL_CLIENT_VERSION = 4
DRAFT_RESET_KEY = 'draft_before_2044'
DRAFT_STATE_REVISION = '2042-reset-notes-v1'
DRAFT_CLOCK_VERSION = 2
DRAFT_ADMIN_PASSWORDS = tuple(os.environ.get('DRAFT_ADMIN_PASSWORDS', 'Jordo,Hoff,Tyler').split(','))


def get_draft_db():
    """Back up the previous draft and reset selections once for the 2044 class."""
    db = get_db()
    try:
        imported = db.execute('SELECT 1 FROM settings WHERE key=?',
                              (DRAFT_RESET_KEY,)).fetchone()
        row = db.execute('SELECT data FROM draft_state WHERE id=1').fetchone()
        if imported and row and json.loads(row[0]).get('pool_version') == DRAFT_POOL_VERSION:
            return db

        # Serialize the reset even when a new database has no draft row yet.
        if not db._is_pg:
            _lock_draft(db)
        reset = db.execute(
            """INSERT INTO settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO NOTHING RETURNING value""",
            (DRAFT_RESET_KEY, '{}'),
        ).fetchone() is not None
        if db._is_pg:
            _lock_draft(db)
        row = db.execute('SELECT data FROM draft_state WHERE id=1').fetchone()
        state = json.loads(row[0]) if row else {}
        if reset:
            if row:
                db.execute('UPDATE settings SET value=? WHERE key=?', (row[0], DRAFT_RESET_KEY))
            state.update(results=[], currentPick=0, skippedPick=None)
            state.setdefault('playerNotes', {})
            for pick in state.setdefault('order', []):
                pick.update(draftedPlayer=None, draftedPos=None)

        if reset or state.get('pool_version') != DRAFT_POOL_VERSION:
            state.update(pool=_draft_pool_players(state.get('results', [])),
                         pool_version=DRAFT_POOL_VERSION, pool_client_version=DRAFT_POOL_CLIENT_VERSION,
                         state_revision=DRAFT_STATE_REVISION,
                         ts=max(int(time.time() * 1000), int(state.get('ts', 0)) + 1))
            db.execute(
                """INSERT INTO draft_state (id, data, updated_at) VALUES (1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at""",
                (json.dumps(state),),
            )
        db.commit()
        return db
    except Exception:
        db._raw.rollback()
        db.close()
        raise


def _draft_pool_players(results=()):
    """Use the bundled class, excluding selections already made in this draft."""
    drafted = {result.get('playerName') for result in results}
    return [dict(p, out=p['out_rat'], in_rating=p['in_rat'])
            for p in DRAFT_PLAYER_POOL if p['name'] not in drafted]


@app.route('/fetch_draft_players', methods=['POST'])
def fetch_draft_players():
    return jsonify({'players': _draft_pool_players(), 'pool_version': DRAFT_POOL_VERSION})


@app.route('/clear_draft_notes', methods=['POST'])
def clear_draft_notes():
    if (request.get_json(silent=True) or {}).get('state_revision') != DRAFT_STATE_REVISION:
        return jsonify({'error': 'Draft Center updated; refresh the page before editing.'}), 409
    if (request.get_json(silent=True) or {}).get('pool_client_version') != DRAFT_POOL_CLIENT_VERSION:
        return jsonify({'error': 'Draft pool updated; refresh the page before editing.'}), 409
    db = get_draft_db()
    row = db.execute('SELECT data FROM draft_state WHERE id = 1').fetchone()
    if row:
        data = json.loads(row[0])
        data['playerNotes'] = {}
        db.execute('UPDATE draft_state SET data=?, updated_at=CURRENT_TIMESTAMP WHERE id=1', (json.dumps(data),))
        db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/save_draft', methods=['POST'])
def save_draft():
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify({'error': 'No data'}), 400
    if data.get('state_revision') != DRAFT_STATE_REVISION:
        return jsonify({'error': 'Draft Center updated; refresh the page before editing.'}), 409
    if data.get('clock_version') != DRAFT_CLOCK_VERSION:
        return jsonify({'error': 'Draft Center updated; refresh the page before editing.'}), 409
    if data.get('pool_client_version') != DRAFT_POOL_CLIENT_VERSION:
        return jsonify({'error': 'Draft pool updated; refresh the page before editing.'}), 409
    if data.get('pool_version') != DRAFT_POOL_VERSION:
        return jsonify({'error': 'Draft pool updated; refresh the page before editing.'}), 409
    db = get_draft_db()
    _lock_draft(db)
    row = db.execute('SELECT data FROM draft_state WHERE id=1').fetchone()
    previous = json.loads(row[0]) if row else {}
    if not _draft_admin() and not _valid_draft_clock_change(previous, data):
        db.close()
        return jsonify({'error': 'Only a draft admin can skip a pick. Reload the draft and try again.'}), 403
    data['pool'] = _draft_pool_players(data.get('results', []))
    db.execute('''INSERT INTO draft_state (id, data, updated_at)
                  VALUES (1, ?, CURRENT_TIMESTAMP)
                  ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at''',
               (json.dumps(data),))
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/load_draft', methods=['GET'])
def load_draft():
    db = get_draft_db()
    row = db.execute('SELECT data FROM draft_state WHERE id = 1').fetchone()
    db.close()
    if row:
        data = json.loads(row[0])
        data['clock_version'] = DRAFT_CLOCK_VERSION
        data['pool_client_version'] = DRAFT_POOL_CLIENT_VERSION
        return jsonify(data)
    return jsonify({})


def _draft_admin():
    supplied = request.headers.get('X-Draft-Admin', '')
    return bool(supplied) and any(hmac.compare_digest(supplied, password)
                                  for password in DRAFT_ADMIN_PASSWORDS if password)


def _lock_draft(db):
    if db._is_pg:
        db.execute('SELECT id FROM draft_state WHERE id=1 FOR UPDATE')
    else:
        db.execute('BEGIN IMMEDIATE')


def _pick_complete(state, index):
    order = state.get('order', [])
    return (0 <= index < len(order) and bool(order[index].get('draftedPlayer')))


def _valid_draft_clock_change(previous, data):
    old_skip, new_skip = previous.get('skippedPick'), data.get('skippedPick')
    old_clock, new_clock = previous.get('currentPick', 0), data.get('currentPick', 0)
    if old_skip != new_skip:
        # A regular GM may complete the borrowed pick, returning to the deferred team.
        return (old_skip is not None and new_skip is None and new_clock == old_skip
                and _pick_complete(data, old_clock))
    if old_skip is not None and old_clock != new_clock:
        return False
    # Moving forward without completing the on-clock pick would bypass admin skip.
    if new_clock > old_clock and not _pick_complete(data, old_clock):
        return False
    return True


@app.route('/draft_admin_auth', methods=['POST'])
def draft_admin_auth():
    if not _draft_admin():
        return jsonify({'error': 'Incorrect admin password.'}), 403
    return jsonify({'ok': True})


@app.route('/skip_draft_pick', methods=['POST'])
def skip_draft_pick():
    if not _draft_admin():
        return jsonify({'error': 'Only a draft admin can skip a pick.'}), 403
    body = request.get_json(silent=True) or {}
    db = get_draft_db()
    try:
        _lock_draft(db)
        state = json.loads(db.execute('SELECT data FROM draft_state WHERE id=1').fetchone()[0])
        if state.get('skippedPick') is not None:
            return jsonify({'error': 'Finish the next pick and return to the skipped team first.'}), 409
        if body.get('ts') != state.get('ts') or body.get('currentPick') != state.get('currentPick'):
            return jsonify({'error': 'The draft has changed. Reload it before skipping.'}), 409
        current = state.get('currentPick', 0)
        order = state.get('order', [])
        if current >= len(order) or _pick_complete(state, current):
            return jsonify({'error': 'There is no active pick to skip.'}), 400
        next_pick = next((i for i in range(current + 1, len(order)) if not _pick_complete(state, i)), None)
        if next_pick is None:
            return jsonify({'error': 'There is no next pick available.'}), 400
        state.update(skippedPick=current, currentPick=next_pick, clock_version=DRAFT_CLOCK_VERSION,
                     ts=max(int(time.time() * 1000), state.get('ts', 0) + 1))
        db.execute('UPDATE draft_state SET data=?, updated_at=CURRENT_TIMESTAMP WHERE id=1',
                   (json.dumps(state),))
        db.commit()
        return jsonify(state)
    finally:
        db.close()


LEAGUE_YEAR_DEFAULT = 2043

def get_league_year():
    try:
        db = get_db()
        row = db.execute("SELECT value FROM settings WHERE key='league_year'").fetchone()
        db.close()
        if row:
            return int(row[0])
    except Exception as e:
        app.logger.warning("non-critical error suppressed: %s", e)
    return LEAGUE_YEAR_DEFAULT


TEAM_NAME_TO_ABBR = {
    'boston celtics': 'BOS', 'miami heat': 'MIA', 'new jersey nets': 'NJN',
    'new york knicks': 'NYK', 'orlando magic': 'ORL', 'philadelphia 76ers': 'PHI',
    'washington bullets': 'WAS', 'atlanta hawks': 'ATL', 'charlotte hornets': 'CHA',
    'chicago bulls': 'CHI', 'cleveland cavaliers': 'CLE', 'detroit pistons': 'DET',
    'indiana pacers': 'IND', 'milwaukee bucks': 'MIL', 'toronto raptors': 'TOR',
    'dallas mavericks': 'DAL', 'denver nuggets': 'DEN', 'houston rockets': 'HOU',
    'minnesota timberwolves': 'MIN', 'san antonio spurs': 'SAS', 'utah jazz': 'UTA',
    'vancouver grizzlies': 'VAN', 'golden state warriors': 'GSW',
    'los angeles clippers': 'LAC', 'los angeles lakers': 'LAL', 'phoenix suns': 'PHX',
    'portland trail blazers': 'POR', 'sacramento kings': 'SAC',
    'seattle supersonics': 'SEA',
    # Short forms
    'celtics': 'BOS', 'heat': 'MIA', 'nets': 'NJN', 'knicks': 'NYK',
    'magic': 'ORL', '76ers': 'PHI', 'sixers': 'PHI', 'bullets': 'WAS', 'wizards': 'WAS',
    'hawks': 'ATL', 'hornets': 'CHA', 'bulls': 'CHI', 'cavaliers': 'CLE', 'cavs': 'CLE',
    'pistons': 'DET', 'pacers': 'IND', 'bucks': 'MIL', 'raptors': 'TOR',
    'mavericks': 'DAL', 'mavs': 'DAL', 'nuggets': 'DEN', 'rockets': 'HOU',
    'timberwolves': 'MIN', 'wolves': 'MIN', 'spurs': 'SAS', 'sa': 'SAS', 'jazz': 'UTA', 'nj': 'NJN',
    'grizzlies': 'VAN', 'warriors': 'GSW', 'clippers': 'LAC', 'lakers': 'LAL',
    'suns': 'PHX', 'trail blazers': 'POR', 'blazers': 'POR', 'kings': 'SAC',
    'supersonics': 'SEA', 'sonics': 'SEA',
}

ALL_ABBRS = set(TEAM_NAME_TO_ABBR.values())


def find_abbr(text):
    """Find a team abbreviation in a text string."""
    t = text.lower().strip()
    # Direct abbr match
    if t.upper() in ALL_ABBRS:
        return t.upper()
    # Full/partial name match (longest first)
    for name in sorted(TEAM_NAME_TO_ABBR.keys(), key=len, reverse=True):
        if name in t:
            return TEAM_NAME_TO_ABBR[name]
    return None




def parse_owed_picks_from_thread(post_text):
    """Parse owed picks from the SLN owed-picks thread first post.
    Format:
      YYYY:
      TEAM 1st to TEAM
      TEAM 2nd to TEAM [optional notes]
    Returns list of {from_abbr, year, round, to_abbr}.
    """
    owed = []
    seen = set()
    current_year = None

    def _add_swap(from_teams, rnd, qualifier, to_abbr, year):
        if len(from_teams) < 2 or not qualifier:
            return
        idx = 1 if qualifier == 'better' else 0
        from_abbr = find_abbr(from_teams[min(idx, len(from_teams) - 1)])
        swap_partner = find_abbr(from_teams[min(1 - idx, len(from_teams) - 1)])
        if from_abbr and swap_partner and from_abbr != to_abbr:
            key = (from_abbr, year, rnd, to_abbr)
            if key not in seen:
                seen.add(key)
                owed.append({
                    'from_abbr': from_abbr, 'year': year, 'round': rnd,
                    'to_abbr': to_abbr, 'qualifier': qualifier, 'swap_partner': swap_partner,
                })

    for raw_line in post_text.replace('\r', '').split('\n'):
        # Strip leading asterisk (used as bullet in some formats)
        line = raw_line.strip().lstrip('*').strip()
        if not line:
            continue

        # Year header line: "2038:" or "2038"
        year_header = re.match(r'^(20\d{2})\s*:?\s*$', line)
        if year_header:
            current_year = int(year_header.group(1))
            continue

        if not current_year:
            continue

        # Combined swap format: "Better of X/Y 1st to A, Worse to B"
        # Handles single-line encoding of both sides of a pick swap.
        combined_m = re.match(r'^(better|worse)\s+of\s+', line, re.I)
        if combined_m:
            q1 = combined_m.group(1).lower()
            rest = line[combined_m.end():]
            tm = re.match(r'(.+?)\s+(1st|2nd)\s+to\s+(.+)', rest, re.I)
            if tm:
                teams_str = tm.group(1)
                rnd = 1 if tm.group(2).lower() == '1st' else 2
                remainder = tm.group(3)
                comma_parts = remainder.split(',', 1)
                sub_entries = [(q1, comma_parts[0].strip())]
                if len(comma_parts) > 1:
                    q2_m = re.match(r'\s*(worse|better)\s+to\s+(\S+)', comma_parts[1], re.I)
                    if q2_m:
                        sub_entries.append((q2_m.group(1).lower(), q2_m.group(2).strip()))
                from_teams = [t.strip() for t in teams_str.split('/') if t.strip()]
                for q, dest_raw in sub_entries:
                    to_abbr = find_abbr(dest_raw.split()[0] if dest_raw else '')
                    if to_abbr:
                        _add_swap(from_teams, rnd, q, to_abbr, current_year)
            continue

        # Must contain 1st or 2nd
        round_m = re.search(r'\b(1st|2nd)\b', line, re.I)
        if not round_m:
            continue
        rnd = 1 if round_m.group(1).lower() == '1st' else 2

        # Detect pick-swap qualifier: (Worse) / (Better)
        qualifier_m = re.search(r'\b(worse|better)\b', line, re.I)
        qualifier = qualifier_m.group(1).lower() if qualifier_m else None

        # Split on " to "
        parts = re.split(r'\s+to\s+', line, maxsplit=1, flags=re.I)
        if len(parts) < 2:
            continue

        from_part = re.sub(r'\s*\b(1st|2nd)\b.*', '', parts[0], flags=re.I).strip()
        # Strip "N of " prefix (e.g., "2 of BOS/NJ/ATL")
        from_part = re.sub(r'^\d+\s+of\s+', '', from_part, flags=re.I).strip()

        # to_part: stop at notes like "(", "*", " via ", or comma
        to_part = re.split(r'\s*[\(\*]|\s+via\s+|\s+\(', parts[1])[0].strip()
        to_part = to_part.split(',')[0].strip()

        to_abbr = find_abbr(to_part)
        if not to_abbr:
            continue

        # Handle dual-team from like "SA/MIA"
        from_teams = [t.strip() for t in from_part.split('/') if t.strip()]

        if len(from_teams) == 2 and qualifier:
            # Pick swap: "SA/MIA 1st to CHA (Worse)" / "SA/MIA 1st to ATL (Better)"
            # Worse → first team is from_abbr; Better → second team is from_abbr
            _add_swap(from_teams, rnd, qualifier, to_abbr, current_year)
        else:
            # Normal entry — one per team in the from-list
            for ft in from_teams:
                from_abbr = find_abbr(ft)
                if from_abbr and from_abbr != to_abbr:
                    key = (from_abbr, current_year, rnd, to_abbr)
                    if key not in seen:
                        seen.add(key)
                        owed.append({'from_abbr': from_abbr, 'year': current_year, 'round': rnd, 'to_abbr': to_abbr})

    return owed


@app.route('/api/status', methods=['GET'])
def api_status():
    return jsonify({'status': 'ok'})


@app.route('/api/clear_salary_cache', methods=['POST'])
def clear_salary_cache():
    try:
        conn = get_db()
        result = conn.execute("DELETE FROM roster_cache WHERE team_url LIKE 'salary:%'")
        deleted = result.rowcount
        conn.commit()
        conn.close()
        return jsonify({'deleted': deleted, 'status': 'ok'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/picks', methods=['GET'])
def get_picks():
    sync = owed_pick_sync.schedule(_forum_credentials(), enabled=OWED_PICKS_AUTO_SYNC)
    db = get_db()
    row = db.execute('SELECT data, updated_at FROM owed_picks WHERE id = 1').fetchone()
    db.close()
    league_year = get_league_year()
    record = _owed_picks_record(row[0]) if row else {'owed': [], 'years': []}
    future_years = set(range(league_year + 2, league_year + 6))
    return jsonify({'owed': [p for p in record['owed'] if p['year'] in future_years],
                    'owed_years': [year for year in record['years'] if year in future_years],
                    'updated_at': row[1] if row else None,
                    'league_year': league_year, **sync})


def _forum_credentials():
    db = get_db()
    try:
        row = db.execute("SELECT value FROM settings WHERE key='sln_cookie'").fetchone()
    finally:
        db.close()
    return {'cookie': (row[0] if row and row[0] else os.environ.get('SLN_COOKIE', '')).strip(),
            'username': os.environ.get('SLN_USERNAME', ''), 'password': os.environ.get('SLN_PASSWORD', '')}


def _owed_picks_record(raw):
    record = json.loads(raw)
    if isinstance(record, list):
        # Legacy saves only prove coverage for years that contain recorded transfers.
        return {'owed': record, 'years': sorted({p['year'] for p in record})}
    return record


def _save_owed_picks(db, picks, years):
    db.execute('''INSERT INTO owed_picks (id, data, updated_at) VALUES (1, ?, CURRENT_TIMESTAMP)
                  ON CONFLICT (id) DO UPDATE SET data=EXCLUDED.data, updated_at=EXCLUDED.updated_at''',
               (json.dumps({'owed': picks, 'years': sorted(set(years))}),))
    db.commit()




_NO_SNAPSHOT = object()


def _import_owed_text(text, require_all=False, expected_snapshot=_NO_SNAPSHOT):

    years = set()
    current_year = None
    for raw in text.replace('\r', '').split('\n'):
        line = raw.strip().lstrip('*').strip()
        header = re.fullmatch(r'(20\d{2})\s*:?\s*', line)
        if header:
            current_year = int(header.group(1))
            years.add(current_year)
        elif current_year and re.search(r'\b(1st|2nd)\b.*\bto\b', line, re.I):
            if not parse_owed_picks_from_thread(f'{current_year}:\n{line}'):
                raise ValueError(f'Could not read a pick transfer for {current_year}. Check the team names before saving.')
    league_year = get_league_year()
    active_years = sorted(years.intersection(range(league_year + 2, league_year + 6)))
    if not active_years:
        raise ValueError(f'Include year headings for {league_year + 2}–{league_year + 5}. The first two years come from roster pages.')
    if require_all and len(active_years) != 4:
        raise ValueError('The forum post is missing some of the four owed-pick year sections. Saved picks are retained.')
    picks = parse_owed_picks_from_thread(text)
    db = get_db()
    try:
        if not db._is_pg:
            db.execute('BEGIN IMMEDIATE')
        else:
            db.execute("INSERT INTO settings (key, value) VALUES ('owed_import_lock', '1') ON CONFLICT(key) DO NOTHING")
            db.execute("SELECT value FROM settings WHERE key='owed_import_lock' FOR UPDATE")
        row = db.execute('SELECT data FROM owed_picks WHERE id=1' + (' FOR UPDATE' if db._is_pg else '')).fetchone()
        if expected_snapshot is not _NO_SNAPSHOT and (row[0] if row else None) != expected_snapshot:
            raise ValueError('Saved picks changed during the refresh. The newer saved picks were retained.')
        previous = _owed_picks_record(row[0]) if row else {'owed': [], 'years': []}
        combined = [p for p in previous['owed'] if p['year'] not in years] + picks
        _save_owed_picks(db, combined, set(previous['years']) | years)
    finally:
        db.close()
    return {'ok': True, 'total': sum(p['year'] in active_years for p in picks), 'years_saved': active_years}


owed_pick_sync = OwedPickSync(lambda: get_db(),
                             lambda text, snapshot: _import_owed_text(text, require_all=True, expected_snapshot=snapshot),
                             app.app_context)


@app.route('/api/picks/sync', methods=['POST'])
def sync_owed_picks():
    return jsonify(owed_pick_sync.schedule(_forum_credentials(), enabled=OWED_PICKS_AUTO_SYNC, force=True))


@app.route('/api/picks/from-paste', methods=['POST'])
def picks_from_paste():
    """Manual fallback; replaces only pasted year sections."""
    body = request.get_json() or {}
    text = (body.get('text') or '').strip()
    if not text:
        return jsonify({'error': 'text required'}), 400
    try:
        return jsonify(_import_owed_text(text))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400


@app.route('/api/picks/update', methods=['POST'])
def update_picks():
    body = request.get_json() or {}
    if not isinstance(body, dict):
        return jsonify({'error': 'Expected an owed-picks object'}), 400
    owed = body.get('owed', [])
    if not isinstance(owed, list):
        return jsonify({'error': 'owed must be a list'}), 400
    if any(not isinstance(p, dict) or type(p.get('year')) is not int
           or p.get('round') not in (1, 2) or not p.get('from_abbr') or not p.get('to_abbr') for p in owed):
        return jsonify({'error': 'Each pick needs a year, round, original team and receiving team'}), 400
    years = body.get('years', sorted({p['year'] for p in owed}))
    if not isinstance(years, list) or any(type(year) is not int or not 2000 <= year <= 2099 for year in years):
        return jsonify({'error': 'years must contain year numbers'}), 400
    db = get_db()
    _save_owed_picks(db, owed, years)
    db.close()
    return jsonify({'ok': True, 'count': len(owed)})


@app.route('/api/settings/league-year', methods=['GET', 'POST'])
def settings_league_year():
    if request.method == 'GET':
        return jsonify({'league_year': get_league_year()})
    body = request.get_json() or {}
    year = body.get('year')
    if type(year) is not int or year < 2020 or year > 2060:
        return jsonify({'error': 'Invalid year'}), 400
    db = get_db()
    db.execute("INSERT INTO settings (key, value) VALUES ('league_year', ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (str(year),))
    db.commit()
    db.close()
    return jsonify({'ok': True, 'league_year': year})


@app.route('/api/camp-history', methods=['GET'])
def camp_history():
    global _camp_cache, _camp_cache_time
    now = time.time()
    if _camp_cache is not None and now - _camp_cache_time < _CAMP_CACHE_TTL:
        return jsonify(_camp_cache)
    try:
        resp = _fetch_url(_SHEETS_CSV_URL, timeout=15)
        resp.raise_for_status()
        players = _parse_camp_csv(resp.text)
        _camp_cache      = {'players': players}
        _camp_cache_time = now
        return jsonify(_camp_cache)
    except Exception as e:
        return jsonify({'error': str(e), 'players': {}}), 500


@app.route('/api/stat-book', methods=['GET'])
def stat_book():
    global _stat_cache, _stat_cache_time
    now = time.time()
    if _stat_cache is not None and now - _stat_cache_time < _STAT_CACHE_TTL:
        return jsonify(_stat_cache)
    try:
        resp = _fetch_url(_STAT_BOOK_URL, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, 'html.parser')
        tag = soup.find('script', {'type': 'application/json'})
        if not tag:
            return jsonify({'error': 'data not found', 'seasons': [], 'players': []}), 500
        data = json.loads(tag.string)
        _stat_cache      = data
        _stat_cache_time = now
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e), 'seasons': [], 'players': []}), 500


def _get_camp_data():
    """Return cached camp data, refreshing if stale."""
    global _camp_cache, _camp_cache_time
    now = time.time()
    if _camp_cache is not None and now - _camp_cache_time < _CAMP_CACHE_TTL:
        return _camp_cache.get('players', {})
    try:
        resp = _fetch_url(_SHEETS_CSV_URL, timeout=15)
        resp.raise_for_status()
        players = _parse_camp_csv(resp.text)
        _camp_cache      = {'players': players}
        _camp_cache_time = now
        return players
    except Exception:
        return (_camp_cache or {}).get('players', {})


def _build_camp_context(camp_players):
    """Serialize camp data into compact text for LLM context."""
    if not camp_players:
        return ''
    lines = ['--- PLAYER CAMP DATA (training camp ratings by year) ---']
    for key in sorted(camp_players.keys()):
        p = camp_players[key]
        name = p.get('name', key)
        entries = p.get('entries', [])
        total = p.get('total')
        if not entries and not total:
            continue
        parts = [f'{e["year"]}:{e["rating"]}' for e in entries]
        line = f'{name}: {", ".join(parts)}'
        if total:
            line += f' | Total: {total}'
        lines.append(line)
    return '\n'.join(lines)


def _get_stat_data():
    """Return cached stat book data, refreshing if stale."""
    global _stat_cache, _stat_cache_time
    now = time.time()
    if _stat_cache is not None and now - _stat_cache_time < _STAT_CACHE_TTL:
        return _stat_cache
    try:
        resp = _fetch_url(_STAT_BOOK_URL, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, 'html.parser')
        tag = soup.find('script', {'type': 'application/json'})
        if tag:
            data = json.loads(tag.string)
            _stat_cache      = data
            _stat_cache_time = now
            return data
    except Exception:
        pass
    return _stat_cache or {}


def _build_stat_context(data):
    """Build comprehensive stat book context for LLM — all rings, all awards, all careers."""
    from collections import defaultdict

    players_raw = data.get('players', {})
    players = list(players_raw.values()) if isinstance(players_raw, dict) else players_raw
    seasons  = data.get('seasons', [])
    champs   = data.get('champs', {})

    season_year = {s['key']: s['order'] for s in seasons}

    # Championship rings — every player on every championship roster
    ring_map = defaultdict(list)
    for sk, rn in champs.items():
        year = season_year.get(sk, sk)
        for p in players:
            if p.get('season') == sk and p.get('rn') == rn:
                ring_map[p['name']].append(year)

    # Award history — season by season (all seasons, all awards)
    award_by_season = defaultdict(dict)
    award_career    = defaultdict(lambda: defaultdict(int))
    for p in players:
        for aw in (p.get('awards') or []):
            yr = season_year.get(p.get('season'), p.get('season'))
            award_by_season[yr].setdefault(aw, []).append(p['name'])
            award_career[p['name']][aw] += 1

    # Career stats + team history — every player with 2+ seasons or any ring/award
    career       = defaultdict(lambda: {'g': 0, 'pts': 0, 'reb': 0, 'ast': 0, 'stl': 0, 'blk': 0, 'seasons': 0})
    team_history = defaultdict(list)   # name -> [(year, team), ...]
    for p in players:
        if p.get('season') == 'current':
            continue
        n = p['name']
        g = p.get('g', 0) or 0
        yr = season_year.get(p.get('season'), p.get('season'))
        team = p.get('team', '')
        career[n]['g']       += g
        career[n]['pts']     += (p.get('ppg') or 0) * g
        career[n]['reb']     += (p.get('rpg') or 0) * g
        career[n]['ast']     += (p.get('apg') or 0) * g
        career[n]['stl']     += (p.get('spg') or 0) * g
        career[n]['blk']     += (p.get('bpg') or 0) * g
        career[n]['seasons'] += 1
        team_history[n].append((yr, team))

    def cavg(n, stat):
        g = career[n]['g']
        return round(career[n][stat] / g, 1) if g else 0

    lines = []

    lines.append('=== SIM LEAGUE NIRVANA (SLN) STAT BOOK ===')
    played = [s for s in reversed(seasons) if s.get('played')]
    lines.append(f'Seasons covered: {played[-1]["order"] if played else "?"} – {played[0]["order"] if played else "?"}')
    lines.append('')

    # ── Championship rings (ALL ring holders) ──
    lines.append('--- CHAMPIONSHIP RINGS (all players, most rings first) ---')
    for name, years in sorted(ring_map.items(), key=lambda x: (-len(x[1]), x[0])):
        lines.append(f'{name}: {len(years)} ({",".join(str(y) for y in sorted(years))})')
    lines.append('')

    # ── Season-by-season award history (every season, every award) ──
    lines.append('--- SEASON-BY-SEASON AWARDS ---')
    for yr in sorted(award_by_season.keys()):
        parts = [f'{aw}:{",".join(names)}' for aw, names in sorted(award_by_season[yr].items())]
        lines.append(f'{yr}: {" | ".join(parts)}')
    lines.append('')

    # ── Award career totals (all winners, sorted by count) ──
    lines.append('--- ALL-TIME AWARD COUNTS ---')
    award_types = ['MVP', 'DPOY', 'ROY', '6th Man',
                   'All-League 1st', 'All-League 2nd', 'All-League 3rd',
                   'All-Defensive 1st', 'All-Defensive 2nd',
                   'All-Rookie 1st', 'All-Rookie 2nd']
    for aw in award_types:
        winners = sorted(
            [(n, c[aw]) for n, c in award_career.items() if c.get(aw, 0) > 0],
            key=lambda x: -x[1]
        )
        lines.append(f'{aw}: {", ".join(f"{n}({c})" for n,c in winners)}')
    lines.append('')

    # ── Per-team history: stats and awards earned WHILE on each team ──
    # (replaces career summaries — this is the accurate per-franchise view)
    team_player_stats = defaultdict(lambda: defaultdict(
        lambda: {'g': 0, 'pts': 0, 'reb': 0, 'ast': 0, 'seasons': 0, 'awards': [], 'years': []}
    ))
    for p in players:
        if p.get('season') == 'current':
            continue
        team = p.get('team', '')
        name = p['name']
        yr   = season_year.get(p.get('season'), p.get('season'))
        g    = p.get('g', 0) or 0
        team_player_stats[team][name]['g']       += g
        team_player_stats[team][name]['pts']     += (p.get('ppg') or 0) * g
        team_player_stats[team][name]['reb']     += (p.get('rpg') or 0) * g
        team_player_stats[team][name]['ast']     += (p.get('apg') or 0) * g
        team_player_stats[team][name]['seasons'] += 1
        team_player_stats[team][name]['years'].append(yr)
        for aw in (p.get('awards') or []):
            team_player_stats[team][name]['awards'].append(f'{aw}({yr})')

    team_champs = defaultdict(list)
    for sk, rn in champs.items():
        yr = season_year.get(sk, sk)
        for p in players:
            if p.get('season') == sk and p.get('rn') == rn:
                team_champs[p.get('team', '')].append(yr)
                break

    lines.append('--- TEAM HISTORIES (stats/awards earned while on each team) ---')
    for team in sorted(team_player_stats.keys()):
        champ_years = sorted(set(team_champs.get(team, [])))
        champ_str = f' Championships:{",".join(str(y) for y in champ_years)}' if champ_years else ''
        lines.append(f'{team}|{champ_str}')
        roster = team_player_stats[team]
        # Top 12 by PPG while on this team; require at least 41 games (half a season)
        top = sorted(
            [(pn, s) for pn, s in roster.items() if s['g'] >= 41],
            key=lambda x: -(x[1]['pts'] / x[1]['g'])
        )[:12]
        for pname, s in top:
            ppg = round(s['pts'] / s['g'], 1)
            rpg = round(s['reb'] / s['g'], 1)
            apg = round(s['ast'] / s['g'], 1)
            yr_range = f'{min(s["years"])}-{max(s["years"])}'
            ring_here = [y for y in champ_years if y in s['years']]
            ring_str  = f' ring:{",".join(str(y) for y in ring_here)}' if ring_here else ''
            # Deduplicate awards and keep compact
            aw_dedup = sorted(set(s['awards']))
            aw_str   = f' aw:{",".join(aw_dedup)}' if aw_dedup else ''
            lines.append(f' {pname}({yr_range}):{ppg}/{rpg}/{apg} {int(s["g"])}G{ring_str}{aw_str}')
    lines.append('')

    # ── Current season rosters ──
    current = [p for p in players if p.get('season') == 'current']
    if current:
        lines.append('--- CURRENT SEASON ROSTERS ---')
        by_team = defaultdict(list)
        for p in current:
            by_team[p.get('team', '?')].append(f'{p["name"]}({p.get("ppg",0):.1f}ppg)')
        for team in sorted(by_team):
            lines.append(f'{team}: {", ".join(by_team[team])}')

    return '\n'.join(lines)


def _build_player_maps(players):
    """Build name→token and token→name maps using stat book player IDs."""
    name_to_token = {}
    token_to_name = {}
    for p in players:
        name = p.get('name', '').strip()
        pid  = p.get('id')
        if name and pid and name not in name_to_token:
            token = f'PLYR{pid}'
            name_to_token[name] = token
            token_to_name[token] = name
    return name_to_token, token_to_name


def _anonymize(text, name_to_token):
    """Replace player names with PLYR{id} tokens (longest names first)."""
    for name in sorted(name_to_token.keys(), key=len, reverse=True):
        text = text.replace(name, name_to_token[name])
    return text


def _deanonymize(text, token_to_name):
    """Replace PLYR{id} tokens back with real player names."""
    return re.sub(r'PLYR\d+', lambda m: token_to_name.get(m.group(0), m.group(0)), text)


@app.route('/api/faq-query', methods=['POST'])
def faq_query():
    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        return jsonify({'error': 'ANTHROPIC_API_KEY not configured'}), 503

    body = request.get_json(silent=True) or {}
    question   = (body.get('question') or '').strip()
    faq_rules  = (body.get('faq_rules') or '').strip()
    if not question:
        return jsonify({'error': 'No question provided'}), 400

    data = _get_stat_data()
    if not data:
        return jsonify({'error': 'Stat book data unavailable'}), 503

    # Build anonymization maps from stat book player list
    players_raw = data.get('players', {})
    all_players = list(players_raw.values()) if isinstance(players_raw, dict) else players_raw
    name_to_token, token_to_name = _build_player_maps(all_players)

    stat_context = _anonymize(_build_stat_context(data), name_to_token)
    camp_context = _anonymize(_build_camp_context(_get_camp_data()), name_to_token)

    user_content = ''
    if faq_rules:
        user_content += f'=== SLN LEAGUE RULES & FAQ ===\n{faq_rules}\n\n'
    user_content += f'=== SLN STAT BOOK ===\n{stat_context}\n\n'
    if camp_context:
        user_content += f'{camp_context}\n\n'
    user_content += f'Question: {question}'

    system_msg = (
        'You are the assistant for SLN (Sim League Nirvana), a fantasy basketball simulation league. '
        'Every question is about SLN. You have three equally authoritative sources — use ALL of them:\n'
        '1. SLN LEAGUE RULES & FAQ: league rules, salary cap, trades, free agency, draft, season format, dues, etc.\n'
        '2. SLN STAT BOOK: every player career, team history, championships, awards, and game stats.\n'
        '   Player names are replaced with PLYR{id} tokens — use these tokens in your answer.\n'
        '3. PLAYER CAMP DATA: training camp ratings and development history by year for each player.\n'
        'Answer using only the provided data. If something is not in the data, say: "I don\'t see that in the SLN data."'
    )

    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model='claude-sonnet-4-5',
            max_tokens=600,
            system=system_msg,
            messages=[{'role': 'user', 'content': user_content}]
        )
        answer = _deanonymize(msg.content[0].text, token_to_name)
        return jsonify({'answer': answer})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=False, host='0.0.0.0', port=port)
