import sqlite3
from os import getenv, path
from secrets import token_urlsafe
from urllib.parse import unquote

from dotenv import load_dotenv
from flask import Flask, render_template, request, jsonify, send_from_directory, abort, url_for, flash, redirect
from flask_sitemap import Sitemap
from flask_caching import Cache
from flask_mail import Mail, Message
from jinja2 import ChainableUndefined
from requests import head
from waitress import serve
from json import loads, dumps

from api import get_api_data
from personal_data import name, street, address, mail_impressum
from variables import art, sonderart, region, betriebszustände, betriebsstellen, licenses

from datetime import datetime, timedelta

from markdown import markdown

load_dotenv(dotenv_path='.env')

ANALYTICS_TAG = getenv('ANALYTICS_TAG')
TAG_MANAGER_TAG = getenv('TAG_MANAGER_TAG')
ADSENSE_CLIENT = getenv('ADSENSE_CLIENT')
app = Flask(__name__)
app.jinja_env.undefined = ChainableUndefined
app.config["SITEMAP_INCLUDE_RULES_WITHOUT_PARAMS"] = True
app.config["SITEMAP_URL_SCHEME"] = "https"
app.config['CACHE_TYPE'] = 'SimpleCache'
app.config['MAIL_SERVER'] = getenv('MAIL_SERVER')
app.config['MAIL_PORT'] = int(getenv('MAIL_PORT', 587))
app.config['MAIL_USERNAME'] = getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = getenv('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = getenv('MAIL_DEFAULT_SENDER')
app.config['MAIL_USE_TLS'] = getenv('MAIL_USE_TLS')

app.secret_key = token_urlsafe(32)

print(
    f"Mail Server Config: {app.config['MAIL_SERVER']}, Port: {app.config['MAIL_PORT']}, User: {app.config['MAIL_USERNAME']}")

cache = Cache(app)
mail = Mail(app)
ext = Sitemap(app=app)


def get_db_connection(database='betriebsstellen.db'):
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row

    def normalize_string_for_search(s):
        """
        Normalize a string for search by removing special characters and converting to lowercase.
        :returns: String with ä/ö/ü/ß replaced with a/o/u/ss
        """
        if not s:
            return ""
        s = s.lower()
        s = s.replace('ä', 'a').replace('ö', 'o').replace('ü', 'u')
        s = s.replace('ß', 'ss')
        return s

    connection.create_function("NORMALIZE_FOR_SEARCH", 1, normalize_string_for_search)
    return connection


def get_data_date(database='betriebsstellen.db'):
    """Read the date of the data set, which load_database.py stores in the metadata table.
    Falls back to the DATE environment variable (older setups).
    :returns: Date as string (dd.mm.yyyy) or None"""
    try:
        conn = sqlite3.connect(database)
        try:
            row = conn.execute("SELECT value FROM metadata WHERE key = 'DATE'").fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return row[0]
    except sqlite3.OperationalError:
        pass  # metadata table not created yet (database loaded by an older load_database.py)
    except sqlite3.Error as e:
        print("Fehler beim Lesen des Datenstands:", e)
    return getenv('DATE')


def get_changelog(filename):
    """Read the changelog in a defined location to display if on the landing page
    :returns: Changelog as markdown"""
    file_path = path.join(app.root_path, filename)
    try:
        with open(file_path, encoding='utf-8') as f:
            return markdown(f.read())
    except FileNotFoundError:
        return None

@app.route('/')
def index():
    return render_template('index.html', date=get_data_date(), ANALYTICS_TAG=ANALYTICS_TAG, TAG_MANAGER_TAG=TAG_MANAGER_TAG,
                           ADSENSE_CLIENT=ADSENSE_CLIENT, mail=mail_impressum, changelog=get_changelog("changelog.md"))


CACHE_MAX_AGE = timedelta(days=int(getenv("CACHE_MAX_AGE", 30)))


def cached_flag(value):
    """
    Make sure, the stored value is converted to a boolean if it is not true.
    :returns: true or false
    """
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() not in ("", "0", "false", "None")
    return bool(value)


def check_database_cache(code, check_query, update_query, checked_field, api_url, mode="exists", request_function=None):
    """
    Returns value from database if value is younger than CACHE_MAX_AGE. If it is older, it is queried from the API.
    """
    code = unquote(code).strip().lower()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        today = datetime.now()

        cursor.execute(check_query, (code,))
        row = cursor.fetchone()

        if row and row[checked_field]:
            cache_valid = False
            try:
                last_checked = datetime.strptime(row[checked_field], "%Y-%m-%d")
                cache_valid = today - last_checked < CACHE_MAX_AGE
            except (ValueError, TypeError) as e:
                print("Fehler beim Lesen des Cache-Datums:", e)

            if cache_valid:
                if mode == 'exists':
                    return jsonify({"exists": cached_flag(row[0])}), 200
                elif mode == 'json' and row[0]:
                    data = loads(row[0])
                    return jsonify(data), 404 if "error" in data else 200

        if mode == 'exists':
            try:
                response = head(api_url, timeout=5, allow_redirects=True)
                exists = response.status_code == 200
            except Exception as e:
                print("Fehler bei HEAD-Request:", e)
                exists = False

            cursor.execute(update_query, (int(exists), today.strftime("%Y-%m-%d"), code))
            conn.commit()
            if cursor.rowcount:
                print(f"HEAD-Status für '{code.upper()}' aktualisiert: {exists}")
            else:
                print(f"HEAD-Status für '{code.upper()}': kein Datenbank-Eintrag, kein Caching möglich.")
            return jsonify({"exists": exists}), 200

        elif mode == 'json' and request_function:
            data, status = request_function(code)
            if status in (200, 404):
                try:
                    json_data = dumps(data)
                    cursor.execute(update_query, (json_data, today.strftime("%Y-%m-%d"), code))
                    conn.commit()
                    print(f"API-Daten für '{code.upper()}' gespeichert.")
                except Exception as e:
                    print("Fehler beim Speichern der API-Daten:", e)
            return jsonify(data), status

        else:
            return jsonify({"error": "Ungültiger Aufruf der Funktion."}), 500
    finally:
        conn.close()


@app.route('/api/gleisplan/<code>')
def check_gleisplan(code):
    """
    Since the API uses "_" instead of " ", we need to replace these before doing the request.
    :param code: RIL-100-Code
    :returns: Update Database
    """
    apn_code = unquote(code).replace(' ', '_')
    return check_database_cache(code, """
                                      SELECT gleisplan_exists, gleisplan_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """
                                           UPDATE betriebsstellen
                                           SET gleisplan_exists     = ?,
                                               gleisplan_checked_at = ?
                                           WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "gleisplan_checked_at", f"https://trassenfinder.de/apn/{apn_code}",
                                "exists")


@app.route('/api/stellwerk/<code>')
def check_stellwerk(code):
    """
    Check if an entry at stellwerke.info exists.
    :param code: RIL-100-Code
    :return:
    """
    return check_database_cache(code, """
                                      SELECT stellwerk_exists, stellwerk_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """
                                           UPDATE betriebsstellen
                                           SET stellwerk_exists     = ?,
                                               stellwerk_checked_at = ?
                                           WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "stellwerk_checked_at",
                                f"https://stellwerke.info/stw/?ds100={code}", "exists")

@app.route('/api/abfahrt/<code>/<number>', methods=['GET'])
def check_abfahrt(code, number):
    """
    Check if this station exists at bahnhof.de
    :param code: RL100-Code
    :param number: station number for the URL"""
    return check_database_cache(code, """
                                      SELECT abfahrt_response, abfahrt_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """UPDATE betriebsstellen
                                              SET abfahrt_response   = ?,
                                                  abfahrt_checked_at = ?
                                              WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "abfahrt_checked_at",
                                f"https://www.bahnhof.de/de/id/{number}/abfahrt", "exists")

def get_stada_points(stada, code, name=None):
    """If multiple coordinates are present, these are collected so that all of them can be displayed on the map.
    Entrys that share the same coordinates are bundled.
    :return: all the points and the primary point."""
    if not stada:
        return [], None

    def norm(value):
        return ''.join(str(value or '').split()).lower()

    def extract(entry):
        coords = ((entry or {}).get('geographicCoordinates') or {}).get('coordinates')
        if coords and len(coords) >= 2:
            return coords[1], coords[0]
        return None

    grouped = {}
    for entry in stada.get('ril100Identifiers') or []:
        latlon = extract(entry)
        if latlon:
            ril = entry.get('rilIdentifier')
            group = grouped.setdefault(latlon, {'rils': [], 'current': False})
            group['rils'].append(str(ril))
            group['current'] = group['current'] or norm(ril) == norm(code)
    points = [{'lat': lat, 'lon': lon, 'current': g['current'],
               'label': [{'text': ' '.join(ril.split()), 'url': url_for('details', code=ril)} for ril in g['rils']]}
              for (lat, lon), g in grouped.items()]
    if not points:
        eva_numbers = stada.get('evaNumbers') or []
        main_eva = next((e for e in eva_numbers if e.get('isMain')), eva_numbers[0] if eva_numbers else None)
        latlon = extract(main_eva)
        if latlon:
            points.append({'lat': latlon[0], 'lon': latlon[1], 'current': True,
                           'label': [{'text': name or code.upper(), 'url': url_for('details', code=code)}]})

    primary = next((p for p in points if p['current']), points[0] if points else None)
    return points, primary


@app.route('/api/stada/<code>', methods=['GET'])
def check_stada(code):
    """
    Check if this station exists in the Stada API.
    :param code: RIL100-Code
    :return: Station Data from Stada API
    """
    return check_database_cache(code, """
                                      SELECT stada_response, stada_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """UPDATE betriebsstellen
                                              SET stada_response   = ?,
                                                  stada_checked_at = ?
                                              WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "stada_checked_at", "", "json", request_function=get_api_data)


@app.route('/api/bahnhofsplan/<code>/<number>', methods=['GET'])
def check_bahnhofsplan(code, number):
    """
    Check if the Bahnhofsplan exists.
    :param code: RIL100-Code
    :param number: Station Number
    :return: PDF URL
    """
    return check_database_cache(code, """
                                      SELECT bahnhofsplan_response, bahnhofsplan_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """UPDATE betriebsstellen
                                              SET bahnhofsplan_response   = ?,
                                                  bahnhofsplan_checked_at = ?
                                              WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "bahnhofsplan_checked_at",
                                f"https://www.bahnhof.de/downloads/station-plans/{number}.pdf", "exists")


@app.route('/api/umgebungsplan/<code>/<number>', methods=['GET'])
def check_umgebungsplan(code, number):
    """
    Check if the Umgebungsplan exists
    :param code: RIL100-Code
    :param number: Station Number
    :return: PDF URL
    """
    return check_database_cache(code, """
                                      SELECT umgebungsplan_response, umgebungsplan_checked_at
                                      FROM betriebsstellen
                                      WHERE LOWER(TRIM([RL100-Code])) = ?
                                      """, """UPDATE betriebsstellen
                                              SET umgebungsplan_response   = ?,
                                                  umgebungsplan_checked_at = ?
                                              WHERE LOWER(TRIM([RL100-Code])) = ?
                                           """, "umgebungsplan_checked_at",
                                f"https://www.bahnhof.de/downloads/replacement-service-maps/{number}.pdf", "exists")

@app.route('/search', methods=['GET'])
def search():
    """
    Handles the search functionality for real time search queries. Retrieves the search query from the request,
    performs a database search for matching RL100 codes or long names, and returns the results as a JSON response.
    Special characters are normalized for better matching. Returns: flask.
    :return: JSON response containing the search results.
    """

    query = request.args.get('q', '').lower()
    search_terms = query.split()

    # Without search terms there is nothing to search for: AJAX calls from the search bar get an empty list,
    # direct visits in the browser are redirected to the start page.
    if not search_terms:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify([])
        return redirect(url_for('index'))

    conn = get_db_connection()
    cursor = conn.cursor()

    # SQL query with parameter weighting
    sql_query = """
        SELECT [RL100-Code], [RL100-Langname],
        CASE
        """

    # Conditions for weighting
    for i, term in enumerate(search_terms):
        sql_query += f"""
                    WHEN NORMALIZE_FOR_SEARCH([RL100-Code]) = NORMALIZE_FOR_SEARCH(?) THEN 0
                    WHEN NORMALIZE_FOR_SEARCH([RL100-Code]) LIKE NORMALIZE_FOR_SEARCH(?) || '%' THEN 1
                    WHEN NORMALIZE_FOR_SEARCH([RL100-Langname]) LIKE NORMALIZE_FOR_SEARCH(?) || '%' THEN 2
                """

    sql_query += """
            ELSE 3 END AS relevance FROM betriebsstellen WHERE
    """

    conditions = []
    for term in search_terms:
        conditions.append(
            "(NORMALIZE_FOR_SEARCH([RL100-Code]) LIKE NORMALIZE_FOR_SEARCH(?) || '%' OR "
            "NORMALIZE_FOR_SEARCH([RL100-Langname]) LIKE '%' || NORMALIZE_FOR_SEARCH(?) || '%')"
        )
    sql_query += " AND ".join(conditions)

    # Sort for relevance, then length of code
    sql_query += """
        ORDER BY relevance ASC,
                 LENGTH(REPLACE([RL100-Code], ' ', '')) ASC,
                 [RL100-Code] ASC
        LIMIT 20
    """

    params = []
    for term in search_terms:
        params.extend([
            term,  # exact
            f'{term}%',  # Code starts with
            f'%{term}%'  # Long name contains
        ])

    for term in search_terms:
        params.extend([
            f'%{term}%',  # LIKE Code
            f'%{term}%'  # LIKE long name
        ])

    cursor.execute(sql_query, params)
    results = cursor.fetchall()

    # Only return the fields the search bar actually uses
    return jsonify([
        {
            'code': row['RL100-Code'],
            'name': row['RL100-Langname']
        }
        for row in results
    ])


@app.route('/impressum', methods=['GET'])
@cache.cached(timeout=1440)
def impressum():
    return render_template('impressum.html', name=name, street=street, address=address,
                           mail=mail_impressum, title="Impressum", ANALYTICS_TAG=ANALYTICS_TAG,
                           TAG_MANAGER_TAG=TAG_MANAGER_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT,)


@app.route('/api/data', methods=['GET'])
def api_data():
    """
    API call
    :return: JSON response
    """
    ril_code = request.args.get('ril', '').strip()
    if not ril_code:
        return jsonify({"error": "RIL code is required"}), 400

    # Get API data
    data, status_code = get_api_data(ril_code)

    # Return as JSON
    if status_code == 200:
        return jsonify(data)
    else:
        return jsonify({"error": "Fehler beim Abrufen der Daten"}), status_code


def get_db_data(request_input, database='betriebsstellen.db'):
    """
    Query the database
    :param request_input: Query for the database
    :param database: Database name
    :return: Database query result
    """
    conn = sqlite3.connect(database)
    cursor = conn.cursor()
    query = "SELECT * FROM betriebsstellen WHERE LOWER([RL100-Code]) = ?"
    cursor.execute(query, (request_input.lower(),))
    result = cursor.fetchall()
    return result


def generate_sitemap(database='betriebsstellen.db'):
    """
    Automatic sitemap generator containing all RIL100-Codes
    :param database: Database name
    :return: All RIL100-Codes in the database
    """
    conn = sqlite3.connect(database)
    cursor = conn.cursor()
    cursor.execute("SELECT [RL100-Code] FROM betriebsstellen")
    codes = cursor.fetchall()
    conn.close()
    return [row[0] for row in codes]


def get_date(date):
    """
    Needed to convert the date in the name of the table to integers.
    :param date: date (text)
    :return: date (day, month, year) as integer
    """
    try:
        date = str(date)
        day = date[-2:]
        month = date[-4:-2]
        year = date[0:4]
        return day, month, year
    except IndexError:
        return "-"


@ext.register_generator
def station_sitemap():
    for code in generate_sitemap():
        yield 'details', {'code': code}


@app.route('/typen')
@cache.cached(timeout=1440)
def types():
    return render_template('typen.html', betriebsstellen=betriebsstellen, title="Typen von Betriebsstellen",
                           ANALYTICS_TAG=ANALYTICS_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT, TAG_MANAGER_TAG=TAG_MANAGER_TAG)


@app.route('/license')
@cache.cached(timeout=1440)
def license():
    return render_template('licenses.html', license=licenses, title="Open-Source-Lizenzen",
                           ANALYTICS_TAG=ANALYTICS_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT, TAG_MANAGER_TAG=TAG_MANAGER_TAG)


@app.route('/contact', methods=['GET', 'POST'])
def contact():
    if request.method == 'POST':
        name = request.form.get('name')
        email = request.form.get('email')
        message = request.form.get('message')

        if not name or not email or not message:
            flash("Bitte fülle alle Felder aus.", "warning")
            return redirect('/contact')

        msg = Message(subject=f"Neue Nachricht von {name} über railquery.de",
                      sender=app.config['MAIL_USERNAME'],
                      recipients=[app.config['MAIL_USERNAME']],  # deine eigene Mailadresse
                      body=f"Neue Nachricht über railquery.de\n"
                           f"Name: {name}\n"
                           f"E-Mail: {email}\n\n"
                           f"Nachricht:\n{message}")

        try:
            mail.send(msg)
            flash("Nachricht erfolgreich gesendet!", "success")
        except Exception as e:
            print(e)
            flash("Fehler beim Senden der Nachricht.", "danger")

        return redirect('/contact')
    return render_template('contact.html', title="Kontakt", ANALYTICS_TAG=ANALYTICS_TAG,
                           TAG_MANAGER_TAG=TAG_MANAGER_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT)


@app.route('/regionen')
@cache.cached(timeout=1440)
def regionen():
    return render_template('regionen.html', region=region, title="Eisenbahndirektionen nach RIL100",
                           ANALYTICS_TAG=ANALYTICS_TAG, TAG_MANAGER_TAG=TAG_MANAGER_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT)


@app.route('/betriebszustand')
@cache.cached(timeout=1440)
def betriebszustand():
    print(betriebszustände)
    return render_template('betriebszustand.html', betriebszustaende=betriebszustände, title="Betriebszustände",
                           ANALYTICS_TAG=ANALYTICS_TAG, TAG_MANAGER_TAG=TAG_MANAGER_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT)


@app.template_filter('boolean_icon')
def boolean_icon(value):
    if isinstance(value, str):
        value = value.strip().lower() in ("yes", "true", "1")
    elif isinstance(value, (int, bool)):
        value = bool(value)
    if value:
        return ('<img src="' + url_for('static',
                                       filename='img/bootstrap-icons-1.11.3/check-square.svg')
                + '" class="align-center me-3" alt="Ja" title="Ja">')
    else:
        return ('<img src="' + url_for('static',
                                       filename='img/bootstrap-icons-1.11.3/x-square.svg')
                + '" class="align-center me-3" alt="Nein" title="Nein">')


app.jinja_env.filters['boolean_icon'] = boolean_icon


@app.route('/<code>', methods=['GET'])
def details(code):
    code = unquote(code)
    result = get_db_data(code)
    if len(result) > 1:
        result = (result[0],)
        """ Das ist ein Workaround, wenn mehrere Einträge mit dem gleichen Code in der Datenbank sind. 
        Das kommt vor allem vor, wenn ein Bahnhof in Planung ist, aber bereits ein Inbetriebnahmedatum festgelegt wurde.
        ToDo: Eigentlich sollten beide Ergebnisse angezeigt werden."""
    if not result:
        abort(404)
    data, status = check_stada(code)
    json_str = data.data.decode('utf-8')
    if status == 200:
        stada = loads(json_str)["result"][0]
    else:
        stada = None
    date = get_date(result[0][6]) if result else None
    stada_points, stada_coords = get_stada_points(stada, code, name=result[0][2])
    return render_template('details.html',
                           code=code, result=result, date=date, art=art, region=region, sonderart=sonderart,
                           betriebsstellen=betriebsstellen, betriebszustaende=betriebszustände, stada_data=stada,
                           stada_points=stada_points, stada_coords=stada_coords,
                           date_db=get_data_date(), ANALYTICS_TAG=ANALYTICS_TAG, TAG_MANAGER_TAG=TAG_MANAGER_TAG,
                           ADSENSE_CLIENT=ADSENSE_CLIENT)


# No @cache.cached here: send_from_directory returns a response holding an open file handle (BufferedReader),
# which the cache backend cannot pickle. Browser caching via max_age is used instead.
@app.route("/robots.txt")
def robots():
    return send_from_directory(app.static_folder, "robots.txt", max_age=300)


@app.route("/ads.txt")
def ads():
    return send_from_directory(app.static_folder, "ads.txt", max_age=300)


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "img/favicon.ico", max_age=86400)


@app.errorhandler(404)
def page_not_found(e):
    return render_template("404.html", date=get_data_date(), error=e, ANALYTICS_TAG=ANALYTICS_TAG,
                           TAG_MANAGER_TAG=TAG_MANAGER_TAG, ADSENSE_CLIENT=ADSENSE_CLIENT), 404


@app.template_filter('tojson_utf8')
def tojson_utf8(value, indent=2):
    return dumps(value, ensure_ascii=False, indent=indent)


@app.template_filter('add_icons')
def add_icons(feature_tuple):
    key, value = feature_tuple

    feature_map = {
        "hasTaxiRank": ("Taxistand", "taxi-front.svg", "bootstrap-icons-1.11.3"),
        "hasWiFi": ("WLAN", "wifi.svg", "bootstrap-icons-1.11.3"),
        "hasParking": ("Parkplätze", "p-square.svg", "bootstrap-icons-1.11.3"),
        "hasBicycleParking": ("Fahrradstellplätze", "bicycle.svg", "bootstrap-icons-1.11.3"),
        "hasLockerSystem": ("Schließfächer", "key.svg", "bootstrap-icons-1.11.3"),
        "hasPublicFacilities": ("Öffentliche Einrichtungen", "public.svg", "icons-8-custom"),
        "hasLostAndFound": ("Fundbüro", "lost-and-found.svg", "icons-8-custom"),
        "hasCarRental": ("Autovermietung", "car-front.svg", "bootstrap-icons-1.11.3"),
        "hasRailwayMission": ("Bahnhofsmission", "volunteering.svg", "icons-8-custom"),
        "hasTravelNecessities": ("Einkaufsmöglichkeiten", "basket.svg", "bootstrap-icons-1.11.3"),
        "hasLocalPublicTransport": ("ÖPNV-Anschluss", "bus-front.svg", "bootstrap-icons-1.11.3"),
        "hasTravelCenter": ("Reisezentrum", "suitcase2.svg", "bootstrap-icons-1.11.3"),
        "hasDBLounge": ("DB Lounge", "cup-hot.svg", "bootstrap-icons-1.11.3"),
    }

    if key not in feature_map:
        return ""

    label, icon, iconset = feature_map[key]
    icon_html = f'<img src="/static/img/{iconset}/{icon}" class="align-center me-3" alt="{label}" title="{label}">'
    yes_no_icon = (f'<img src="/static/img/bootstrap-icons-1.11.3/{"check-square.svg" if value else "x-square.svg"}" '
                   f'class="align-center ms-3" style="filter: {"invert(41%) sepia(97%) saturate(747%) hue-rotate(85deg) brightness(94%) contrast(89%);" if value else "invert(23%) sepia(97%) saturate(7482%) hue-rotate(357deg) brightness(95%) contrast(105%);"} '
                   f'alt="{"Ja" if value else "Nein"}" title="{"Ja" if value else "Nein"}">')

    return f'''
        <li class="list-group-item">
        <div class="row">
            <div class="col-10">
                {icon_html}
                {label} 
            </div>
            <div class="col">
                {yes_no_icon}
            </div>
        </div>
        </li>
        '''


if __name__ == '__main__':
    debug_mode = eval(getenv('DEBUG', False))
    print(f"DEBUG MODE: {debug_mode}")
    if debug_mode:
        app.run(host=getenv('HOST', "0.0.0.0"), port=getenv('PORT', 5000))
    else:
        serve(app, host=getenv('HOST', "0.0.0.0"), port=getenv('PORT', 5000))
