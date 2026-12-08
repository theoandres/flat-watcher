#!/usr/bin/env python3
"""Flat watcher for Brno rentals: Sreality, Bezrealitky, iDNES Reality, Bazoš,
UlovDomov, Reality Brno (the České reality database), RealityMIX, Eurobydlení.

One run = one round: fetch every portal, compare with SQLite, alert about new
listings (Discord / ntfy / Telegram) and write site/data.json for the dashboard.
A scheduler (GitHub Actions here) starts it; there is no loop or server.

STANDARD LIBRARY ONLY (Python 3.11+). No pip install.

Settings: ../config.toml. Alert channels: environment variables
DISCORD_WEBHOOK, NTFY_URL, TELEGRAM_TOKEN + TELEGRAM_CHAT_ID.

WHY IT FETCHES EVERYTHING, NOT JUST "NEWEST"
-------------------------------------------
Each portal has at most a few hundred matching Brno rentals, so reading the
whole offer is a handful of requests, and a new listing is simply an ID we
haven't seen. No trouble with sorting, promoted listings or edited ads.

SILENCE IS NOT SUCCESS
----------------------
A scraper doesn't crash when a site changes its layout, it just returns zero,
which looks the same as "nothing new today". Every source reports how many
listings it read (before filtering); zero or an error N runs in a row sends
"portal X is down", and another message once it recovers.

  python3 watcher.py              normal run
  python3 watcher.py --dry-run    saves and sends nothing, prints what it would send
  python3 watcher.py --test       sends a test alert
  python3 watcher.py --status     source health and counts

DISTANCE AND TRANSIT
--------------------
Every listing gets coordinates: from the portal, else from the street via
Nominatim (OSM), else only from the postcode/district, and then numbers get "≈".
Straight-line distance to each place in config.toml, and the average transit
time from transit.json (precomputed by transit.py from the IDS JMK GTFS feed).

Comments further down are partly in Czech: the parsing rules were written
against Czech listing texts and are kept as they were verified.
"""
import html, json, math, os, re, sqlite3, sys, time, unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from http.client import IncompleteRead

# ---------------------------------------------------------------- settings
# Everything a user changes lives in config.toml (next to this folder).
# Secrets (where alerts go) come from environment variables / GitHub secrets.
import tomllib
E = os.environ.get
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = E("CONFIG", os.path.join(HERE, "..", "config.toml"))
try:
    with open(CONFIG_PATH, "rb") as _f:
        CFG = tomllib.load(_f)
except tomllib.TOMLDecodeError as _e:
    sys.exit(f"config.toml has a typo: {_e}\n(Check quotes around text, and commas between list items.)")
_P, _F, _L, _A = (CFG.get(k) or {} for k in ("price", "flat", "location", "alerts"))
LANG = "cs" if str(CFG.get("language", "en")).lower().startswith("cs") else "en"
MAX_PRICE = int(_P.get("max_rent", 25000))    # rent without fees: the portals filter on this
# Ceiling for rent INCLUDING fees. Portals can only filter on rent, so we fetch
# everything up to MAX_PRICE and finish the filtering here once fees are known.
# A flat with unknown fees passes: better one alert too many than a missed flat.
MAX_TOTAL = int(_P.get("max_total", MAX_PRICE))
MIN_PRICE = int(_P.get("min_rent", 6000))     # below this it is nearly always a room / price per person
MIN_AREA = int(_F.get("min_area", 30))
MAX_AREA = int(_F.get("max_area", 0) or 0)
MIN_ROOMS = int(_F.get("min_rooms", 0) or 0)
MAX_ROOMS = int(_F.get("max_rooms", 0) or 0)
_FI = CFG.get("filters") or {}
SKIP_LABELS = [str(x).strip().lower() for x in (_FI.get("skip_labels") or []) if str(x).strip()]
REQUIRE_LABELS = [str(x).strip().lower() for x in (_FI.get("require_labels") or []) if str(x).strip()]
FURNITURE = [str(x).strip().lower() for x in (_FI.get("furniture") or []) if str(x).strip()]
SKIP_WORDS = [str(x).strip() for x in (_FI.get("skip_words") or []) if str(x).strip()]
AVAIL_BY = str(_FI.get("available_by") or "")
DB = E("DB_PATH", os.path.join(HERE, "..", "state", "flats.db"))
TG_TOKEN = E("TELEGRAM_TOKEN", "")
TG_CHAT = E("TELEGRAM_CHAT_ID", "")
NTFY_URL = E("NTFY_URL", "")                  # e.g. https://ntfy.sh/some-secret-topic
DISCORD_WEBHOOK = E("DISCORD_WEBHOOK", "")    # https://discord.com/api/webhooks/<id>/<token>
FAIL_ALERT_RUNS = int(_A.get("source_down_after", 6))
SOURCES_ON = [s.strip() for s in (_A.get("sources") or
              "sreality,bezrealitky,idnes,bazos,ulovdomov,realitybrno,realitymix,eurobydleni".split(",")) if s.strip()]
PUBLIC = E("PUBLIC_DIR", os.path.join(HERE, "..", "site"))
MHD_JSON = E("MHD_JSON", os.path.join(os.path.dirname(DB) or ".", "transit.json"))
GEO_BUDGET = int(E("GEO_BUDGET", "15"))       # max new Nominatim lookups per run (their limit: 1/s)


def _place_key(name):
    k = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()).strip("-")
    return k or "place"


# Destinations for distance and transit time. Transit times come from transit.json (same keys).
TARGETS, MAX_MIN = {}, {}
for _pl in (_L.get("places") or []):
    _k = _place_key(_pl["name"])
    while _k in TARGETS:
        _k += "-2"
    TARGETS[_k] = (_pl["name"], float(_pl["lat"]), float(_pl["lon"]))
    MAX_MIN[_k] = int(_pl.get("max_minutes", 0) or 0)
BRNO_BBOX = (49.08, 16.40, 49.32, 16.82)
FULL = False                                  # full crawl for sources that normally read only the first pages
# Districts (MČ) to watch. The flat's position inside the OSM district boundary
# decides (polygons in districts.py), not the listing text: a cadastral area like
# "Zábrdovice" or "Černá Pole" spans two or three districts.
# "*" = all of Brno (all 29 districts), expanded at the end of this file.
AREAS = [a.strip() for a in (_L.get("districts") or ["*"]) if str(a).strip()]
AREAS_MAYBE = [a.strip() for a in (_L.get("districts_maybe") or []) if str(a).strip()]
DAILY_AT = str(_A.get("daily_summary_at", "21:00") or "")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36"


def get(url, data=None, headers=None, timeout=25, tries=3, partial_ok=50000):
    h = {"User-Agent": UA, "Accept-Language": "cs-CZ,cs;q=0.9"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    last = None
    for attempt in range(tries):
        try:
            with urlopen(Request(url, data=body, headers=h), timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except IncompleteRead as e:          # iDNES občas utne spojení uprostřed stránky
            last = e
            if attempt == tries - 1 and len(e.partial) > partial_ok:
                return e.partial.decode("utf-8", "replace")   # radši část stránky než nic
        except HTTPError as e:               # musí být před URLError (je to její podtřída)
            if e.code == 429 and attempt < tries - 1:
                ra = e.headers.get("Retry-After", "5")
                time.sleep(min(int(ra) if ra.isdigit() else 5, 15) + 1)
                last = e
                continue
            if e.code < 500:
                raise
            last = e
        except (ConnectionError, TimeoutError, URLError) as e:
            last = e                         # iDNES občas shodí spojení (Errno 104) — zkusit znovu
        if attempt < tries - 1:
            time.sleep(3 * (attempt + 1))
    raise last


def fix_photo(u):
    """Sreality (sdn.cz) vrací obrázek bez parametru `fl` jako 401 — bez něj fotka
    nejde ani v Glance, ani v Telegramu/Discordu. Rozměry jsou jen povolené
    (749×562, 400×300, 221×166 fungují; 640×480 a 800×600 vrací 400)."""
    if u and "sdn.cz/" in u and "?fl=" not in u:
        return u + "?fl=res,749,562,3%7Cshr,,20%7Cjpg,90"
    return u


def txt(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def num(s):
    s = re.sub(r"[^\d]", "", str(s or ""))
    return int(s) if s else None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def area_from(text):
    m = re.search(r"(\d{2,3}(?:[.,]\d+)?)\s*(?:m2|m²|m\s?2|metr)", text or "", re.I)
    return int(float(m.group(1).replace(",", "."))) if m else None


def disp_from(text):
    m = re.search(r"\b(\d)\s*\+\s*(kk|\d)\b", text or "", re.I)
    return f"{m.group(1)}+{m.group(2).lower()}" if m else None


def next_data(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    return json.loads(m.group(1)) if m else None


# Každý zdroj vrací (seznam inzerátů, počet přečtených před filtrem).
# Inzerát: id, source, url, price, fees, area, disp, place, street, photo, note

def src_sreality():
    q = {"category_main_cb": 1, "category_type_cb": 2, "locality_district_id": 72,  # 72 = Brno-město
         "price_to": MAX_PRICE, "usable_area_from": MIN_AREA, "limit": 100}
    out, raw, offset = [], 0, 0
    while True:
        q["offset"] = offset
        d = json.loads(get("https://www.sreality.cz/api/v1/estates/search?" + urlencode(q)))
        res = d.get("results") or []
        raw += len(res)
        for r in res:
            if ((r.get("category_sub_cb") or {}).get("name") or "").lower().startswith("pokoj"):
                continue                       # pokoj ve sdíleném bytě, ne byt
            loc = r.get("locality") or {}
            name = r.get("advert_name") or ""
            sub = (r.get("category_sub_cb") or {}).get("name") or "x"
            slug = "-".join(x for x in [loc.get("city_seo_name"), loc.get("citypart_seo_name"), loc.get("street_seo_name")] if x)
            imgs = r.get("advert_images") or []
            out.append(dict(
                id=str(r["hash_id"]), url=f"https://www.sreality.cz/detail/pronajem/byt/{sub}/{slug or 'brno'}/{r['hash_id']}",
                price=int(r.get("price_czk") or 0) or None, fees=None,
                area=area_from(name), disp=disp_from(name) or sub,
                place=" - ".join(x for x in [loc.get("city"), loc.get("citypart")] if x),
                street=loc.get("street"), photo=fix_photo(("https:" + imgs[0]) if imgs and imgs[0].startswith("//") else (imgs[0] if imgs else None)),
                note="RK" if r.get("premise_id") else "soukromník?",
                lat=loc.get("gps_lat"), lon=loc.get("gps_lon")))
        total = (d.get("pagination") or {}).get("total", 0)
        offset += 100
        if offset >= total or not res or offset >= 500:
            break
    return out, raw


def src_bezrealitky():
    out, raw = [], 0
    for page in range(1, 11):
        url = ("https://www.bezrealitky.cz/vypis/nabidka-pronajem/byt/brno?"
               + urlencode({"priceTo": MAX_PRICE, "surfaceFrom": MIN_AREA, "page": page}))
        d = next_data(get(url))
        cache = d["props"]["pageProps"]["apolloCache"]
        root = cache["ROOT_QUERY"]
        key = next(k for k in root if k.startswith("listAdverts(") and '"discountedOnly"' not in k)
        refs = [x["__ref"] for x in root[key]["list"]]
        raw += len(refs)
        for ref in refs:
            a = cache[ref]
            img = (a.get("mainImage") or {}).get("__ref")
            photo = next((v for k, v in cache.get(img, {}).items() if k.startswith("url(")), None) if img else None
            addr = a.get('address({"locale":"CS"})') or ""
            if a.get("roommate"):
                continue                       # spolubydlení, cena za pokoj
            dsp = (a.get("disposition") or "").replace("DISP_", "").replace("_", "+").lower()
            out.append(dict(
                id=a["id"], url=f"https://www.bezrealitky.cz/nemovitosti-byty-domy/{a['uri']}",
                price=a.get("price"), fees=a.get("charges") or None, area=a.get("surface"),
                disp=dsp, place=addr.replace(", Jihomoravský kraj", ""), street=addr.split(",")[0] if "," in addr else None,
                photo=photo, note=("REZERVOVÁNO" if a.get("reserved") else "bez RK"),
                lat=(a.get("gps") or {}).get("lat"), lon=(a.get("gps") or {}).get("lng")))
        if page * 15 >= root[key].get("totalCount", 0):
            break
    return out, raw


def src_idnes():
    out, raw = [], 0
    for page in range(0, 10):
        url = "https://reality.idnes.cz/s/pronajem/byty/do-%d-za-mesic/brno/?s-qc%%5BusableAreaMin%%5D=%d" % (MAX_PRICE, MIN_AREA)
        if page:
            url += "&page=%d" % page
        p = get(url)
        arts = re.findall(r"<article>(.*?)</article>", p, re.S)
        n = 0
        for a in arts:
            u = re.search(r'href="(https://reality\.idnes\.cz/detail/[^"]+)"', a)
            t = re.search(r'c-products__title">(.*?)</h2>', a, re.S)
            if not (u and t):
                continue                       # reklamní karta
            n += 1
            title = txt(t.group(1))
            if "bytu" not in title:
                continue                       # „pronájem pokoje" apod.
            info = txt((re.search(r'c-products__info">(.*?)</p>', a, re.S) or [None, ""])[1] if re.search(r'c-products__info">(.*?)</p>', a, re.S) else "")
            pr = re.search(r'c-products__price">(.*?)</p>', a, re.S)
            img = re.search(r'data-src="([^"]+)"', a)
            iid = u.group(1).rstrip("/").split("/")[-1]
            out.append(dict(
                id=iid, url=u.group(1), price=num(txt(pr.group(1)).split("Kč")[0]) if pr else None, fees=None,
                area=area_from(title), disp=disp_from(title), place=info,
                street=info.split(",")[0] if "," in info else None, photo=img.group(1) if img else None, note="",
                geo={"street": info.split(",")[0] if "," in info else None,
                     "district": info.split(" - ", 1)[1] if " - " in info else None}))
        raw += n
        if n == 0 or "&amp;page=%d" % (page + 1) not in p:
            break
    return out, raw


def src_bazos():
    out, raw = [], 0
    for off in range(0, 200, 20):
        path = "/pronajmu/byt/" + (f"{off}/" if off else "")
        p = get("https://reality.bazos.cz" + path + "?" + urlencode(
            {"hledat": "", "hlokalita": "60200", "humkreis": "10", "cenaod": "", "cenado": MAX_PRICE, "order": ""}))
        blocks = p.split('class="inzeraty inzeratyflex"')[1:]
        raw += len(blocks)
        for b in blocks:
            m = re.search(r'<h2 class=nadpis><a href="(/inzerat/(\d+)/[^"]+)">(.*?)</a>', b, re.S)
            if not m:
                continue
            title = txt(m.group(3))
            popis = txt((re.search(r"<div class=popis>(.*?)</div>", b, re.S) or [None, ""])[1] if re.search(r"<div class=popis>(.*?)</div>", b, re.S) else "")
            lok = txt((re.search(r'<div class="inzeratylok">(.*?)</div>', b, re.S) or [None, ""])[1] if re.search(r'<div class="inzeratylok">(.*?)</div>', b, re.S) else "")
            cena = txt((re.search(r'<div class="inzeratycena">(.*?)</div>', b, re.S) or [None, ""])[1] if re.search(r'<div class="inzeratycena">(.*?)</div>', b, re.S) else "")
            img = re.search(r'<img src="([^"]+)"', b)
            nt = norm(title + " " + popis)
            # ZAHAZUJÍCÍ pravidlo: poptávky, pokoje, ubytovny, nebytové prostory.
            if re.search(r"\b(hleda|hledam|hledame|poptavam|shanim|sezenu|koupim|vymena|vymenim|pokoj|pokoje|pokoju|"
                         r"ubytovna|ubytovani|dilna|dilny|garaz|sklad|kancelar|spolubydl\w*)\b", norm(title)):
                continue
            if "brno" not in norm(lok) and "brno" not in nt:
                continue
            out.append(dict(
                id=m.group(2), url="https://reality.bazos.cz" + m.group(1), price=num(cena), fees=None,
                area=area_from(title) or area_from(popis), disp=disp_from(title) or disp_from(popis),
                place=lok.replace("\n", " "), street=bazos_street(title, popis), photo=img.group(1).replace("/1t/", "/1/") if img else None,
                note="", geo={"street": bazos_street(title, popis), "psc": (re.search(r"\b(\d{3})\s?(\d{2})\b", lok) or [None])[0]}))
        if f"/pronajmu/byt/{off + 20}/" not in p:
            break
    return out, raw


def src_ulovdomov():
    body = {"offerType": "rent", "propertyType": "flat", "price": {"max": MAX_PRICE},
            "bounds": {"northEast": {"lat": 49.294, "lng": 16.728}, "southWest": {"lat": 49.109, "lng": 16.428}}}
    out, raw = [], 0
    for page in range(1, 6):
        d = json.loads(get(f"https://ud.api.ulovdomov.cz/v1/offer/find?page={page}&perPage=100&sorting=latest",
                           data=body, headers={"Origin": "https://www.ulovdomov.cz"}))
        offers = (d.get("data") or {}).get("offers") or []
        raw += len(offers)
        for o in offers:
            if ((o.get("village") or {}).get("title") or "").lower() != "brno":
                continue
            photos = o.get("photos") or []
            ph = photos[0].get("path") if photos and isinstance(photos[0], dict) else (photos[0] if photos else None)
            out.append(dict(
                id=str(o["id"]), url=o.get("absoluteUrl"), price=(o.get("rentalPrice") or {}).get("value"),
                fees=((o.get("monthlyFeesPrice") or {}).get("value") if o.get("monthlyFeesPrice") else None)
                     or costs_from_text(o.get("description") or "", (o.get("rentalPrice") or {}).get("value"))[0],
                deposit=((o.get("depositPrice") or {}).get("value") if o.get("depositPrice") else None)
                        or costs_from_text(o.get("description") or "", (o.get("rentalPrice") or {}).get("value"))[2],
                area=o.get("area"), disp=disp_from(o.get("title")),
                place="Brno - " + ((o.get("villagePart") or {}).get("title") or ""),
                street=(o.get("street") or {}).get("title"), photo=ph,
                note="bez provize" if o.get("isNoCommission") else "",
                _ud={"floor": f"{o['floorLevel']}. podlaží" if isinstance(o.get("floorLevel"), int) and o["floorLevel"] > 0 else None,
                     "lift": True if "lift" in (o.get("convenience") or []) else None,
                     "outdoor": [w for w, k in (("balkon", "balcony"), ("lodžie", "loggia"), ("terasa", "terrace"))
                                 if k in (o.get("convenience") or [])] or None,
                     "available": _fmt_date(o["availableFrom"]) if o.get("availableFrom") else None,
                     "commission": False if o.get("isNoCommission") else None},
                _ud_desc=o.get("description") or "",
                lat=(o.get("geoCoordinates") or {}).get("lat"), lon=(o.get("geoCoordinates") or {}).get("lng")))
        if page >= ((d.get("extraData") or {}).get("totalPages") or 1):
            break
    return out, raw


def bazos_street(title, popis):
    """Bazoš nemá strukturovanou adresu. Ulice bývá v titulku jako „Bratislavská 215/31"
    nebo v textu jako „ul. Křepelčí". Když nic, vrací None a geokóduje se PSČ."""
    U = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"; L = "a-záčďéěíňóřšťúůýž"
    for part in re.split(r"[,;|]", title):
        m = re.match(rf"\s*((?:[{U}][{L}]+\s)?[{U}][{L}]+)\s+\d+(?:/\d+)?\s*$", part)
        if m:
            return m.group(1)
    m = re.search(rf"(?<!\w)(?:ul\.|ulice|ulici)\s*([{U}][{L}]{{3,}}(?:\s[{U}][{L}]{{3,}})?)(?!\w)", title + " " + popis)
    return m.group(1) if m else None


def src_ceskereality():
    out, raw = [], 0
    for page in range(1, 11):
        url = f"https://www.ceskereality.cz/pronajem/byty/brno-mesto/do-{MAX_PRICE}/" + (f"?strana={page}" if page > 1 else "")
        if page > 1:
            time.sleep(1.5)                   # rychlé stránkování vrací 429
        p = get(url)
        arts = p.split('<article class="i-estate"')[1:]
        raw += len(arts)
        for a in arts:
            m = re.search(r'href="(/pronajem/byty/[^"]+-(\d+)\.html)"', a)
            t = re.search(r'class="i-estate__title-link[^"]*"[^>]*>(.*?)</a>', a, re.S) or re.search(r'alt="([^"]+)"', a)
            if not (m and t):
                continue
            title = txt(t.group(1))
            pr = re.search(r'i-estate__footer-price-value">(.*?)</', a, re.S)
            img = re.search(r'<img src="(https://img-cache[^"]+)"', a)
            # „Pronájem bytu 2+kk 49 m² Brno Slatina, Kigginsova"
            loc = re.search(r"m²\s+(Brno.*)$", title)
            loc = loc.group(1) if loc else "Brno"
            street = loc.split(",", 1)[1].strip() if "," in loc else None
            district = loc.split(",")[0].replace("Brno", "", 1).strip() or None
            out.append(dict(
                id=m.group(2), url="https://www.ceskereality.cz" + m.group(1),
                price=num(txt(pr.group(1)).split("Kč")[0]) if pr else None, fees=None,
                area=area_from(title), disp=disp_from(title) or ("1+kk" if "garsoni" in title.lower() else None),
                place="Brno - " + (district or "?") + (f", {street}" if street else ""), street=street,
                photo=img.group(1) if img else None, note="", geo={"street": street, "district": district}))
        if f"strana={page + 1}" not in p:
            break
    return out, raw


def src_eurobydleni():
    # Filtr ceny jde jen přes POST formulář, URL ho neuloží. Stránky se proto
    # berou bez filtru a filtruje se u nás. Řazení není čistě podle stáří
    # (topované inzeráty), takže jednou za hodinu se projde všechno.
    out, raw = [], 0
    pages = 30 if FULL else 3
    for page in range(1, pages + 1):
        url = "https://www.eurobydleni.cz/byty/brno/pronajem/" + (f"page-{page}/" if page > 1 else "")
        if page > 1:
            time.sleep(1)
        p = get(url)
        items = p.split('<li class="list-items__item ')[1:]
        raw += len(items)
        for a in items:
            m = re.search(r'itemid="(/[^"]*/detail/(\d+)/)"', a)
            if not m or 'data-deleted="1"' in a:
                continue
            mp = dict(re.findall(r'itemprop="(price|latitude|longitude|streetAddress|addressLocality|description)" content="([^"]*)"', a))
            h2 = re.search(r'<h2 class="list-items_[^>]*>(.*?)</h2>', a, re.S)
            title = txt(h2.group(1)) if h2 else ""
            img = re.search(r'<img src="([^"]+)"', a)
            loc = mp.get("addressLocality", "Brno")
            if not loc.startswith("Brno"):
                continue
            desc = html.unescape(mp.get("description", ""))
            out.append(dict(
                id=m.group(2), url="https://www.eurobydleni.cz" + m.group(1), price=num(mp.get("price")), fees=None,
                area=area_from(title), disp=disp_from(title) or disp_from(desc),
                place=loc.replace("Brno, ", "Brno - ") + (f", {mp['streetAddress']}" if mp.get("streetAddress") else ""),
                street=mp.get("streetAddress"), photo=("https:" + img.group(1)) if img and img.group(1).startswith("//") else (img.group(1) if img else None),
                note="", lat=float(mp["latitude"]) if mp.get("latitude") else None,
                lon=float(mp["longitude"]) if mp.get("longitude") else None))
        if f"page-{page + 1}/" not in p:
            break
    return out, raw


def _slug_place(slug):
    """„brno-kralovo-pole" → „Kralovo Pole" (bez diakritiky; Nominatim i KU_AREA to snesou)."""
    s = re.sub(r"^brno-?", "", slug or "")
    return " ".join(w.capitalize() for w in s.split("-")) or None


def src_realitybrno():
    # Stejná databáze jako České reality, ale bez bot-zdi. Filtr ceny jde v URL
    # (/do-23500/), plocha ne → filtruje se u nás. Řazení od nejnovějšího, takže
    # běžné kolo bere 3 stránky a plné kolo (jednou za hodinu) všechny.
    out, raw = [], 0
    pages = 20 if FULL else 3
    for page in range(1, pages + 1):
        url = f"https://www.reality-brno.net/pronajem/byty/obec-brno/do-{MAX_PRICE}/" + (f"?strana={page}" if page > 1 else "")
        if page > 1:
            time.sleep(1)
        p = get(url)
        cards = p.split('<div class="estate">')[1:]
        raw += len(cards)
        for a in cards:
            m = re.search(r'<h3><a href="(/pronajem/byty/([^/"]+)/([^/"]+)/([^/"]+)/[^"]*-(\d+)\.html)"[^>]*>(.*?)</a>', a, re.S)
            if not m:
                continue
            path, sub, city, part, iid, title = m.groups()
            title = txt(title)
            if sub == "pokoje" or re.search(r"sdilen|spolubydl|pokoj", norm(title + " " + path)):
                continue                       # pokoj / sdílené bydlení (zahazující pravidlo → podřetězec stačí)
            if city != "brno":
                continue
            adr = txt((re.search(r'class="fs-14 no-margin-bottom adress">(.*?)</p>', a, re.S) or [None, ""])[1]
                      if re.search(r'class="fs-14 no-margin-bottom adress">(.*?)</p>', a, re.S) else "")
            street = adr.split(",")[0].strip() if "," in adr else None
            district = _slug_place(part)
            pr = re.search(r'class="big text-blue">(.*?)</span>', a, re.S)
            popis = re.search(r'<p class="hidden-xxs-down">(.*?)</p>', a, re.S)
            img = re.search(r'<img src="(https://img-cache[^"]+)"', a)
            out.append(dict(
                id=iid, url="https://www.reality-brno.net" + path,
                price=num(txt(pr.group(1)).split("Kč")[0]) if pr else None, fees=None,
                area=area_from(title) or area_from(txt(popis.group(1)) if popis else ""),
                disp=disp_from(title) or ("1+kk" if "garsoni" in title.lower() else None),
                place="Brno - " + (district or "?") + (f", {street}" if street else ""), street=street,
                photo=img.group(1).replace("/320x320_jpg/", "/640x480_jpg/") if img else None, note="",
                geo={"street": street, "district": district}))
        if f"strana={page + 1}" not in p:
            break
    return out, raw


def src_realitymix():
    # Default listing order = newest first.
    out, raw = [], 0
    pages = 20 if FULL else 3
    for page in range(1, pages + 1):
        if page > 1:
            time.sleep(1)
        # Since late 2026 the old /vypis-nabidek/?form[...] search 404s; the listing lives
        # under a path. The price parameter may be ignored there; matches() filters anyway.
        p = get("https://realitymix.cz/reality/byty/pronajem/jihomoravsky/brno-mesto?" + urlencode(
            dict({"form[cena_normalizovana__to]": MAX_PRICE}, **({"stranka": page} if page > 1 else {}))))
        cards = re.split(r'<li class="w-full advert-item" data-advert-id="', p)[1:]
        raw += len(cards)
        for a in cards:
            iid = a.split('"', 1)[0]
            m = re.search(r'<h2[^>]*>\s*<a href="(https://realitymix\.cz/detail/[^"]+)"[^>]*>\s*<span>(.*?)</span>', a, re.S)
            if not m:
                continue
            url, title = m.group(1), txt(m.group(2))
            if not norm(title).startswith("pronajem bytu") or re.search(r"sdilen|spolubydl|pokoj", norm(title + " " + url)):
                continue                       # pokoje, sdílené bydlení, ateliéry, nebytové prostory
            adr = txt((re.search(r'<p class="text-sm sm:text-base text-(?:body-light|slate-500)">(.*?)</p>', a, re.S) or [None, ""])[1]
                      if re.search(r'<p class="text-sm sm:text-base text-(?:body-light|slate-500)">(.*?)</p>', a, re.S) else "")
            parts = [s.strip() for s in adr.split(",") if s.strip()]
            if not any(s == "Brno" or s.startswith("Brno-") or s.startswith("Brno -") for s in parts):
                continue
            mc = next((s for s in parts if s.startswith("Brno-")), None)
            street = parts[0] if parts and not parts[0].startswith("Brno") else None
            pr = re.search(r'<div class="text-xl font-extrabold mb-2.5">\s*<span>(.*?)</span>', a, re.S)
            img = re.search(r'<img class="absolute inset-0[^"]*"[^>]*src="(https://st\.realitymix\.cz/[^"]+)"', a)
            out.append(dict(
                id=iid, url=url, price=num(txt(pr.group(1)).split("Kč")[0]) if pr else None, fees=None,
                area=area_from(title), disp=disp_from(title) or ("1+kk" if "garsoni" in title.lower() else None),
                place=adr, street=street, photo=img.group(1) if img else None, note="",
                geo={"street": street, "district": mc.replace("Brno-", "") if mc else None}))
        if f"stranka={page + 1}" not in p:
            break
    return out, raw


SOURCES = {"sreality": ("Sreality", src_sreality), "bezrealitky": ("Bezrealitky", src_bezrealitky),
           "idnes": ("iDNES", src_idnes), "bazos": ("Bazoš", src_bazos), "ulovdomov": ("UlovDomov", src_ulovdomov),
           "realitybrno": ("Reality Brno", src_realitybrno), "realitymix": ("RealityMIX", src_realitymix),
           "ceskereality": ("České reality", src_ceskereality), "eurobydleni": ("Eurobydlení", src_eurobydleni)}
# Zdroje, které v běžném kole čtou jen první stránky (plně jednou za hodinu) —
# ve `cur` si proto nechávají i staré položky, které tentokrát neviděly.
PARTIAL = {"eurobydleni", "realitybrno", "realitymix"}


def over_total(x):
    """Nájem + známé poplatky nad MAX_TOTAL. Neznámé poplatky = nevíme = projde."""
    return bool(x.get("price") and x.get("fees") and x["price"] + x["fees"] > MAX_TOTAL)


def matches(x):
    if x["price"] is None or x["price"] > MAX_PRICE or x["price"] < MIN_PRICE:
        return False
    if over_total(x):
        return False
    # Neuvedená plocha (hlavně Bazoš) projde — radši zpráva navíc než propadlý byt.
    if x["area"] is not None and x["area"] < MIN_AREA:
        return False
    if MAX_AREA and x["area"] is not None and x["area"] > MAX_AREA:
        return False
    r = rooms(x)                               # unknown room count passes, like unknown area
    if r is not None and ((MIN_ROOMS and r < MIN_ROOMS) or (MAX_ROOMS and r > MAX_ROOMS)):
        return False
    return True


def rooms(x):
    """Number of rooms from the layout ("2+kk" -> 2, "garsoniéra" -> 1), None if unknown."""
    d = str(x.get("disp") or "").lower()
    m = re.match(r"\s*(\d)", d)
    if m:
        return int(m.group(1))
    if "garson" in d:
        return 1
    return None


# ---------------------------------------------------------------- stav
def db():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript("""
    create table if not exists seen(source text, id text, first_seen integer, price integer, area integer,
                                    street text, url text, primary key(source, id));
    create table if not exists health(source text primary key, fails integer default 0, alerted integer default 0,
                                      last_ok integer, last_count integer, last_error text);
    create table if not exists meta(k text primary key, v text);
    create table if not exists geo(q text primary key, lat real, lon real, approx integer, ts integer);
    create table if not exists cur(source text, id text, data text, primary key(source, id));
    create table if not exists detail(url text primary key, area integer, ts integer);
    create table if not exists costs(url text primary key, fees integer, incl integer, deposit integer, ts integer, tags text, descr text);
    """)
    cols = [r[1] for r in c.execute("pragma table_info(costs)")]
    if "tags" not in cols:
        c.execute("alter table costs add column tags text")
    if "descr" not in cols:
        c.execute("alter table costs add column descr text")
    return c


def meta(c, k, v=None):
    if v is None:
        r = c.execute("select v from meta where k=?", (k,)).fetchone()
        return r[0] if r else None
    c.execute("insert or replace into meta values(?,?)", (k, str(v)))


# ---------------------------------------------------------------- poloha
def dist_m(la1, lo1, la2, lo2):
    x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2))
    return 6371000 * math.hypot(x, math.radians(la2 - la1))


def in_brno(la, lo):
    return la is not None and lo is not None and BRNO_BBOX[0] <= la <= BRNO_BBOX[2] and BRNO_BBOX[1] <= lo <= BRNO_BBOX[3]


_GEO_USED = [0]


def nominatim(c, params, approx):
    q = json.dumps(params, sort_keys=True, ensure_ascii=False)
    r = c.execute("select lat, lon, approx from geo where q=?", (q,)).fetchone()
    if r:
        return r if r[0] is not None else None
    if _GEO_USED[0] >= GEO_BUDGET:
        return None                           # dojde na to v dalším kole
    _GEO_USED[0] += 1
    time.sleep(1.5)                           # pravidla Nominatimu: max 1 dotaz/s (s rezervou)
    try:
        res = json.loads(get("https://nominatim.openstreetmap.org/search?" + urlencode(
            dict(params, format="jsonv2", limit=1, countrycodes="cz")),
            headers={"User-Agent": "flat-watcher/1.0 (personal use)"}))
    except Exception as e:
        print(f"nominatim: {e}", file=sys.stderr)
        if "429" in str(e) or "403" in str(e):
            _GEO_USED[0] = GEO_BUDGET         # zpomal, zkusí se v dalším kole
        return None
    la, lo = (float(res[0]["lat"]), float(res[0]["lon"])) if res else (None, None)
    if not in_brno(la, lo):
        la = lo = None
    c.execute("insert or replace into geo values(?,?,?,?,?)", (q, la, lo, int(approx), int(time.time())))
    return (la, lo, int(approx)) if la is not None else None


def locate(c, x):
    """Doplní x['lat'], x['lon'], x['approx']. Vrací True, když se poloha zná."""
    if in_brno(x.get("lat"), x.get("lon")):
        x["approx"] = False
        return True
    g = x.get("geo") or {}
    tries = []
    if g.get("street"):
        tries.append(({"street": g["street"], "city": "Brno"}, False))
    if g.get("district"):
        tries.append(({"q": f"{g['district']}, Brno"}, True))
    if g.get("psc"):
        tries.append(({"postalcode": g["psc"].replace(" ", ""), "country": "cz"}, True))
    for params, approx in tries:
        r = nominatim(c, params, approx)
        if r:
            x["lat"], x["lon"], x["approx"] = r[0], r[1], bool(r[2])
            return True
    return False


def in_poly(p, la, lo):
    c, j = False, len(p) - 1
    for i in range(len(p)):
        yi, xi = p[i]; yj, xj = p[j]
        if (yi > la) != (yj > la) and lo < (xj - xi) * (la - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


# Katastry, které leží CELÉ v jedné z povolených MČ — záchrana, když poloha chybí.
# Rozdělené katastry (Černá Pole, Ponava, Pisárky, Veveří, Židenice…) tu schválně
# nejsou: tam rozhodne jen poloha.
KU_AREA = {"mesto brno": "Brno-střed", "stare brno": "Brno-střed", "styrice": "Brno-střed",
           "stranice": "Brno-střed", "julianov": "Brno-Židenice", "cernovice": "Brno-Černovice",
           "komarov": "Brno-jih", "horni herspice": "Brno-jih", "dolni herspice": "Brno-jih",
           "prizrenice": "Brno-jih", "zabrdovice": "Brno-střed/Židenice", "trnita": "Brno-střed/jih"}


def area_of(x):
    """Název povolené MČ, None = mimo, "?" = nedá se určit."""
    if x.get("lat") is not None and not x.get("approx"):
        for name in AREAS:
            if name in MC_POLY and in_poly(MC_POLY[name], x["lat"], x["lon"]):
                return name
        return None
    t = norm(" ".join(str(x.get(k) or "") for k in ("place", "street")))
    for ku, name in KU_AREA.items():
        if re.search(rf"\b{ku}\b", t):
            return name
    if x.get("lat") is not None:              # jen PSČ/čtvrť — střed oblasti rozhodne, ale s „≈"
        for name in AREAS:
            if name in MC_POLY and in_poly(MC_POLY[name], x["lat"], x["lon"]):
                return name + " ≈"
        return None
    return "?"


def criteria_text():
    where = T("all of Brno", "celé Brno") if set(AREAS) >= set(MC_POLY) else ", ".join(AREAS)
    money = (T(f"rent + fees up to {fmt_price(MAX_TOTAL)}", f"nájem + poplatky do {fmt_price(MAX_TOTAL)}") if MAX_TOTAL <= MAX_PRICE
             else T(f"rent up to {fmt_price(MAX_PRICE)}, with fees up to {fmt_price(MAX_TOTAL)}",
                    f"nájem do {fmt_price(MAX_PRICE)}, s poplatky do {fmt_price(MAX_TOTAL)}"))
    size = T(f"from {MIN_AREA} m²", f"od {MIN_AREA} m²") + (f"–{MAX_AREA} m²" if MAX_AREA else "")
    rm = ""
    if MIN_ROOMS or MAX_ROOMS:
        rm = ", " + T("rooms ", "pokoje ") + (f"{MIN_ROOMS or 1}–{MAX_ROOMS}" if MAX_ROOMS else f"{MIN_ROOMS}+")
    return f"{where} · {T('to rent', 'pronájem')}, {money}, {size}{rm}"


def T(en, cs):
    return cs if LANG == "cs" else en


# District groups for the dashboard's "area" filter.
ZONE_NAMES = {"z-stred": ("Centre", "Střed"), "z-sever": ("North", "Sever"), "z-vychod": ("East", "Východ"),
              "z-jih": ("South", "Jih"), "z-zapad": ("West", "Západ")}
ZONES = {
    "z-stred": ["Brno-střed"],
    "z-sever": ["Brno-Královo Pole", "Brno-sever", "Brno-Řečkovice a Mokrá Hora", "Brno-Medlánky", "Brno-Ivanovice",
                "Brno-Jehnice", "Brno-Ořešín", "Brno-Útěchov"],
    "z-vychod": ["Brno-Židenice", "Brno-Vinohrady", "Brno-Líšeň", "Brno-Maloměřice a Obřany", "Brno-Slatina", "Brno-Černovice"],
    "z-jih": ["Brno-jih", "Brno-Tuřany", "Brno-Chrlice"],
    "z-zapad": ["Brno-Žabovřesky", "Brno-Komín", "Brno-Bystrc", "Brno-Kníničky", "Brno-Jundrov", "Brno-Žebětín",
                "Brno-Kohoutovice", "Brno-Bosonohy", "Brno-Bohunice", "Brno-Starý Lískovec", "Brno-Nový Lískovec"],
}


def area_label(a):
    if not a or a == "?":
        return T("district unknown", "čtvrť neznámá")
    return a + (T(" (maybe)", " (možná)") if any(a.startswith(m) for m in AREAS_MAYBE) else "")


_MHD = {}


def mhd_data():
    try:
        st = os.stat(MHD_JSON).st_mtime
    except OSError:
        return None
    if _MHD.get("mtime") != st:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import transit as mhd_prep
            _MHD.update(mtime=st, data=json.load(open(MHD_JSON)), fn=mhd_prep.travel)
        except Exception as e:
            print(f"mhd: {e}", file=sys.stderr)
            return None
    return _MHD


def distances(x):
    """{'slatina': {'km': 4.2, 'mhd': 18}, ...} — mhd None, když není předvýpočet."""
    if x.get("lat") is None:
        return {}
    m = mhd_data()
    out = {}
    for k, (name, la, lo) in TARGETS.items():
        mhd = None
        if m and k in m["data"]["targets"]:
            try:
                mhd = m["fn"](m["data"], x["lat"], x["lon"], k)
            except Exception as e:
                print(f"mhd {k}: {e}", file=sys.stderr)
        out[k] = {"name": name, "km": round(dist_m(x["lat"], x["lon"], la, lo) / 1000, 1), "mhd": mhd}
    return out


def dist_text(x, sep=" · "):
    d = x.get("dist") or {}
    if not d:
        return ""
    ap = "≈" if x.get("approx") else ""
    return sep.join(f"{v['name']} {ap}{km(v['km'])} km" + (f", {T('transit', 'MHD')} {ap}~{v['mhd']} min" if v.get("mhd") else "")
                    for v in d.values())


def km(v):
    return str(v) if LANG == "en" else str(v).replace(".", ",")


# ---------------------------------------------------------------- oznámení
def cost_text(x):
    t = fmt_price(x.get("price"))
    if x.get("fees"):
        t += f" + {fmt_price(x['fees'])} {T('fees', 'zálohy')} = {fmt_price(x['price'] + x['fees'])}"
    elif x.get("incl"):
        t += T(" incl. fees", " vč. poplatků")
    else:
        t += T(" + fees not stated", " + zálohy neuvedeny")
    if x.get("deposit"):
        t += f" · {T('deposit', 'kauce')} {fmt_price(x['deposit'])}"
    return t


def fmt_price(p):
    return f"{p:,}".replace(",", " ") + " Kč" if p else T("price not stated", "cena neuvedena")


# Labels. make_tags() reads Czech listings and produces short Czech labels; this
# turns them into the display language and into the fixed English names that
# the config's skip_labels / require_labels use.
_MONTHS_EN = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_TAG_EN = {"přízemí": "ground floor", "výtah": "lift", "bez výtahu": "no lift", "vybavený": "furnished",
           "částečně vybavený": "partly furnished", "nevybavený": "unfurnished", "balkon": "balcony",
           "lodžie": "loggia", "terasa": "terrace", "ihned": "available now", "zvíře OK": "pets OK",
           "bez zvířat": "no pets", "provize RK": "agency fee", "bez provize": "no agency fee",
           "jen pro firmy": "companies only", "nebytový prostor": "non-residential",
           "ateliér": "studio/atelier", "bez trvalého pobytu": "no permanent residence"}


def tag_en(t):
    if t in _TAG_EN:
        return _TAG_EN[t]
    if " + " in t:
        return " + ".join(tag_en(p) for p in t.split(" + "))
    m = re.match(r"(\d{1,2})\. patro$", t)
    if m:
        return f"floor {m.group(1)}"
    m = re.match(r"(\d{1,2})\. podlaží(?: z (\d+))?$", t)
    if m:
        return f"storey {m.group(1)}" + (f" of {m.group(2)}" if m.group(2) else "")
    m = re.match(r"od (\d{1,2})\. (\d{1,2})\.$", t)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"free from {int(m.group(1))} {_MONTHS_EN[int(m.group(2))]}"
    return t


def tags_shown(tags):
    return [tag_en(t) for t in tags or []] if LANG == "en" else list(tags or [])


def labels(tags):
    """Fixed English label set for the config filters ("balkon + lodžie" -> balcony, loggia)."""
    out = set()
    for t in tags or []:
        for part in t.split(" + "):
            out.add(tag_en(part).lower())
    return out


SOURCE_COLOR = {"Sreality": 0xCC0000, "Bezrealitky": 0x00B67A, "iDNES": 0x1E73BE, "Bazoš": 0xF5A623, "UlovDomov": 0x7B3FE4,
                "Reality Brno": 0x0E7C86, "RealityMIX": 0x2A5DB0, "Eurobydlení": 0x6A8E23}


def send(text_plain, html_msg=None, photo=None, url=None, title="New flat", prio="high", embed=None):
    ok = False
    if DISCORD_WEBHOOK:
        # Nový byt jde jako embed (fotka, barva podle portálu, klikací titulek);
        # systémové zprávy (výpadek, denní kontrola) jako obyčejný text.
        payload = {"username": T("Flat watcher", "Hlídač bytů"), "allowed_mentions": {"parse": []}}
        if embed:
            payload["embeds"] = [embed]
        else:
            payload["content"] = text_plain[:2000]
        try:
            get(DISCORD_WEBHOOK.split("?")[0] + "?wait=true", data=payload)
            ok = True
        except HTTPError as e:
            # Discord vrací 400 i kvůli jedné vadné URL obrázku — zkus to bez něj.
            try:
                if embed and embed.get("image"):
                    embed = {k: v for k, v in embed.items() if k != "image"}
                    get(DISCORD_WEBHOOK.split("?")[0] + "?wait=true", data=dict(payload, embeds=[embed]))
                    ok = True
                else:
                    raise
            except Exception as e2:
                print(f"discord: {e} {e.read()[:200] if hasattr(e, 'read') else ''} / {e2}", file=sys.stderr)
        except Exception as e:
            print(f"discord: {e}", file=sys.stderr)
    if TG_TOKEN and TG_CHAT:
        base = f"https://api.telegram.org/bot{TG_TOKEN}/"
        msg = html_msg or html.escape(text_plain)
        try:
            if photo:
                get(base + "sendPhoto", data={"chat_id": TG_CHAT, "photo": photo, "caption": msg[:1000], "parse_mode": "HTML"})
            else:
                get(base + "sendMessage", data={"chat_id": TG_CHAT, "text": msg, "parse_mode": "HTML",
                                                "disable_web_page_preview": False})
            ok = True
        except Exception as e:
            try:  # fotku Telegram občas odmítne (webp, hotlink) — pošli aspoň text
                get(base + "sendMessage", data={"chat_id": TG_CHAT, "text": msg, "parse_mode": "HTML"})
                ok = True
            except Exception as e2:
                print(f"telegram: {e} / {e2}", file=sys.stderr)
    if NTFY_URL:
        h = {"Title": title.encode("utf-8"), "Priority": prio, "Tags": "house"}
        if url:
            h["Click"] = url
        if photo:
            h["Attach"] = photo
        try:
            with urlopen(Request(NTFY_URL, data=text_plain.encode("utf-8"), headers=h), timeout=20):
                ok = True
        except Exception as e:
            print(f"ntfy: {e}", file=sys.stderr)
    return ok


def announce(x, label, dup_of=None):
    head = " · ".join(v for v in [x["disp"], f"{x['area']} m²" if x["area"] else T("size not stated", "plocha neuvedena")] if v)
    price = cost_text(x)
    extra = " · ".join(v for v in [label, note_shown(x.get("note"))] if v)
    dt = dist_text(x, "\n🚋 ")
    place = f"{area_label(x.get('mc'))} · {x['place'] or '?'}"
    tg = " · ".join(tags_shown(x.get("tags")))
    maybe = T(f"maybe the same flat as on {dup_of}", f"možná totéž jako na {dup_of}") if dup_of else ""
    lines = [f"🏠 {head}", f"💰 {price}", f"📍 {place}"] + ([f"🚋 {dt}"] if dt else []) + ([tg] if tg else []) + [extra]
    if dup_of:
        lines.append(f"↔️ {maybe}")
    plain = "\n".join(lines) + "\n" + (x["url"] or "")
    h = (f"🏠 <b>{html.escape(head)}</b>\n💰 {html.escape(price)}\n📍 {html.escape(place)}\n"
         + (f"🚋 {html.escape(dt)}\n" if dt else "")
         + (f"{html.escape(tg)}\n" if tg else "")
         + f"<i>{html.escape(extra)}</i>\n" + (f"↔️ {html.escape(maybe)}\n" if dup_of else "")
         + f'<a href="{html.escape(x["url"] or "")}">{T("Open listing", "Otevřít inzerát")}</a>')
    ap = "≈" if x.get("approx") else ""
    embed = {
        "title": f"🏠 {head} – {fmt_price(x['price'])}"[:256],
        "url": x["url"],
        "color": SOURCE_COLOR.get(label, 0x888888),
        "fields": [f for f in [
            {"name": T("Price", "Cena"), "value": price, "inline": True},
            {"name": T("Where", "Kde"), "value": place[:1024], "inline": True},
            {"name": T("Details", "Parametry"), "value": tg[:1024], "inline": False} if tg else None,
            {"name": T("Source", "Zdroj"), "value": extra or label, "inline": True},
        ] + [
            {"name": v["name"][:256], "value": (f"{ap}{km(v['km'])} km"
                                          + (f"\n{T('transit', 'MHD')} {ap}~{v['mhd']} min" if v.get("mhd") else "")), "inline": True}
            for v in (x.get("dist") or {}).values()
        ] + [
            {"name": T("Note", "Pozor"), "value": maybe, "inline": False} if dup_of else None,
        ] if f],
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if x.get("photo", "") and x["photo"].startswith("http"):
        embed["image"] = {"url": x["photo"]}
    return send(plain, h, photo=x.get("photo"), url=x["url"], title=f"{head} – {fmt_price(x['price'])}", embed=embed)


def note_shown(n):
    if LANG == "cs" or not n:
        return n or ""
    return {"RK": "agency", "soukromník?": "private owner?", "bez RK": "no agency", "REZERVOVÁNO": "RESERVED",
            "bez provize": "no agency fee"}.get(n, n)


# ---------------------------------------------------------------- běh
def same_flat(x, y):
    """Stejný byt na dvou portálech: stejná cena a plocha a (stejná ulice nebo do 200 m)."""
    if not (x.get("price") and x.get("area")) or x.get("price") != y.get("price") or x.get("area") != y.get("area"):
        return False
    if x.get("street") and y.get("street") and norm(x["street"]) == norm(y["street"]):
        return True
    if x.get("lat") and y.get("lat") and not (x.get("approx") or y.get("approx")):
        return dist_m(x["lat"], x["lon"], y["lat"], y["lon"]) < 200
    return False


NUM = r"(\d{1,3}(?:[ .\u00a0\u202f]?\d{3})+|\d{3,6})(?:,-|,00)?\s*(?:Kč|kč|czk|CZK|,-)"
_WORDNUM = {"jednoho": 1, "jedno": 1, "jeden": 1, "1": 1, "dvou": 2, "dvoj": 2, "dva": 2, "dvě": 2, "2": 2,
            "tří": 3, "troj": 3, "tři": 3, "3": 3}


def costs_from_text(t, rent=None):
    """(zálohy/poplatky měsíčně, „včetně poplatků", kauce) z volného textu.
    Ověřeno na textech ze Sreality, iDNES, Českých realit, Eurobydlení a Bazoše:
    „+ 3300,- zálohy na služby", „+ 3.000 Kč za energie a služby", „náklady na bydlení
    4 778 Kč", „Kauce 18000kč", „kauci ve výši jednoho měsíčního nájmu"."""
    t = (t or "").replace("\u200d", "").replace("\u00a0", " ")
    fees = deposit = None
    incl = False
    pats = [
        r"(?i)(?:měsíční\s+)?poplatky(?:\s+za\s+služby)?\s*:?\s*" + NUM,
        r"(?i)\+\s*" + NUM + r"\s*(?:\w+\s+){0,3}?(?:záloh|poplat|služ|energi|náklad|paušál)",
        r"(?i)(?:záloh[yaáuo]?|poplatk[yůu]|náklady\s+na\s+bydlení|služby\s+a\s+energie|energie\s+a\s+služby|paušál\w*)[^0-9\n+]{0,45}?" + NUM,
    ]
    for p in pats:
        for m in re.finditer(p, t):
            v = int(re.sub(r"[^\d]", "", m.group(1)))
            if 300 <= v <= 15000 and v != rent:
                fees = v
                break
        if fees:
            break
    if not fees and re.search(r"(?i)(?:včetně|vč\.|v\s+ceně\s+(?:nájmu\s+)?(?:jsou|je)?)\s*(?:všech\s+)?(?:poplatků|záloh|energií|služeb|energie)", t):
        incl = True
    # [^…+,;] — ať „kauce + provize RK, měsíční poplatky 3 300 Kč" nevezme poplatky jako kauci
    for m in re.finditer(r"(?i)(?:kauc[eií]|vratn[áéou]\s+jistot[auyě]|jistin[auy]|depozit\w*)[^0-9\n+,;]{0,35}?" + NUM, t):
        v = int(re.sub(r"[^\d]", "", m.group(1)))
        if 3000 <= v <= 200000:
            deposit = v
            break
    if deposit is None and rent:
        m = re.search(r"(?i)(?:kauc\w*|jistot\w*)[^.\n]{0,40}?(jednoho|jedno|jeden|1|dvou|dvoj|dva|dvě|2|tří|troj|tři|3)\s*[- ]?(?:měsíční\w*\s+)?(?:nájm|měs)", t)
        if m:
            deposit = _WORDNUM[m.group(1).lower()] * rent
    return fees, incl, deposit


def _fmt_date(v):
    """„ihned" / „od 1. 10." — datum v minulosti je „ihned"."""
    from datetime import date
    try:
        if isinstance(v, (int, float)):
            d = datetime.fromtimestamp(v).date()
        else:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v))
            if m:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                m = re.match(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})?", str(v))
                if not m:
                    return None
                y = int(m.group(3)) if m.group(3) else date.today().year
                d = date(y, int(m.group(2)), int(m.group(1)))
                if not m.group(3) and d < date.today() - timedelta(days=60):
                    d = date(y + 1, d.month, d.day)   # „od 1. 2." v září = příští rok
    except (ValueError, OSError, OverflowError):
        return None
    return "ihned" if d <= date.today() else f"od {d.day}. {d.month}."


def make_tags(p, desc="", note=""):
    """Krátké neutrální štítky. `p` = strukturovaná data portálu (mají přednost),
    `desc` = popis inzerátu (jen popis, ne celá stránka — v hlavičce webů bývají
    filtry „Výtah", „Balkon"…). Když si nejsem jistý, štítek prostě není."""
    t = " " + (desc or "") + " "
    tl = t.lower()
    tags = []
    # patro
    fl = p.get("floor")
    if fl:
        tags.append(fl)
    elif re.search(r"(?i)\b(?:zvýšené\s+)?přízem[íi]\b", t) and not re.search(r"(?i)přízemí\s+(?:domu|budovy)\s+(?:je|se)", t):
        tags.append("přízemí")
    else:
        m = re.search(r"(?i)\b(\d{1,2})\.\s*(patř\w*|patr\w*|podlaží|NP\b|nadzemním\s+podlaží)", t)
        if m:
            tags.append(f"{m.group(1)}. " + ("patro" if m.group(2).lower().startswith("pat") else "podlaží"))
    # výtah
    lift = p.get("lift")
    if lift is None:
        if re.search(r"(?i)bez\s+výtahu|není\s+(?:zde\s+)?výtah|nemá\s+výtah|výtah\s+(?:v domě\s+)?není", t):
            lift = False
        elif re.search(r"(?i)\bvýtah", t):
            lift = True
    if lift is True:
        tags.append("výtah")
    elif lift is False:
        tags.append("bez výtahu")
    # vybavení
    fur = p.get("furnished")
    if not fur:
        if re.search(r"(?i)\b(nevybaven|nezařízen)", t):
            fur = "nevybavený"
        elif re.search(r"(?i)částečně\s+(vybaven|zařízen)", t):
            fur = "částečně vybavený"
        elif re.search(r"(?i)(plně|kompletně|zcela)\s+(vybaven|zařízen)|byt\s+(?:je\s+)?(?:nově\s+)?(vybaven|zařízen)[ýý]?\b", t):
            fur = "vybavený"
    if fur:
        tags.append(fur)
    # venkovní prostor
    out = p.get("outdoor")
    if out is None:
        out = []
        for word, pat in (("balkon", r"balk[oó]n"), ("lodžie", r"lodži"), ("terasa", r"teras")):
            if re.search(r"(?i)" + pat, t) and not re.search(r"(?i)bez\s+" + pat, t):
                out.append(word)
    if out:
        tags.append(" + ".join(out[:2]))
    # od kdy
    av = p.get("available")
    if not av:
        m = re.search(r"(?i)(?:nastěhování|volný|volné|k dispozici|dostupn\w*|od)\s*(?:je\s+)?(?:možné\s+)?(?:ihned|okamžitě)", t)
        if m:
            av = "ihned"
        else:
            m = re.search(r"(?i)(?:nastěhování|volný|volné|k dispozici|dostupn\w*|pronájem|podnájem)\D{0,25}?od\s+(\d{1,2}\.\s*\d{1,2}\.(?:\s*\d{4})?)", t)
            if m:
                av = _fmt_date(m.group(1))
    if av:
        tags.append(av if av.startswith(("ihned", "od ")) else (_fmt_date(av) or ""))
    # zvířata
    pets = p.get("pets")
    if pets is None:
        if re.search(r"(?i)bez\s+(?:domácích\s+)?(?:zvířat|mazlíč)|(?:zvířata|mazlíčci)\s+(?:nejsou|ne)\s+(?:povolen|možn|vítán)|nevhodn\w*\s+pro\s+(?:zvířata|mazlíč)|zvířata\s+ne\b", t):
            pets = False
        elif re.search(r"(?i)(?:zvířata|mazlíčci|mazlíček|pejsek)\s+(?:jsou\s+)?(?:vítán|povolen|možn|ok\b|nevadí)|(?:mazlíč|zvířat)\w*\s+(?:po\s+dohodě|možn)|vhodn\w*\s+i\s+pro\s+(?:zvířata|mazlíč)|pet\s*friendly", t):
            pets = True
    if pets is True:
        tags.append("zvíře OK")
    elif pets is False:
        tags.append("bez zvířat")
    # provize
    com = p.get("commission")
    tn = t + " " + (note or "")
    if com is None:
        if re.search(r"(?i)bez\s+(?:provize|RK\b|realitní|realitky)|přímo\s+od\s+majitele|neplatíte\s+(?:žádnou\s+)?provizi|bez\s+poplatku\s+RK", tn):
            com = False
        elif re.search(r"(?i)provize|služby\s+RK|odměn\w*\s+(?:pro\s+)?RK|poplatek\s+(?:pro\s+)?RK", tn):
            com = True
    if com is True:
        tags.append("provize RK")
    elif com is False:
        tags.append("bez provize")
    # nebytový prostor / bez trvalého pobytu — to je důležité vědět předem
    if re.search(r"(?i)(?:výhradně|pouze|jen)\s+(?:s\s+)?(?:firm|pro\s+firm|podnikatel)|plátc\w*\s+DPH", t):
        tags.append("jen pro firmy")
    if re.search(r"(?i)nebytov\w*\s+(?:prostor|jednotk)", t):
        tags.append("nebytový prostor")
    elif re.search(r"(?i)\bateliér", t):
        tags.append("ateliér")
    elif re.search(r"(?i)(?:trvalý\s+pobyt|trvalé\s+bydliště)\s+(?:není|nelze|ne)\b|(?:nelze|není\s+možné)\s+.{0,40}(?:trvalý\s+pobyt|trvalé\s+bydliště)", t):
        tags.append("bez trvalého pobytu")
    return [x for x in tags if x]


def _yn(v):
    return True if v is True else False if v is False else None


def _detail_text(src, x):
    """(text pro zálohy, známá kauce, strukturované parametry, popis)."""
    if src == "sreality":
        r = json.loads(get(f"https://www.sreality.cz/api/v1/estates/{x['id']}", tries=2)).get("result") or {}
        known = int(r["refundable_deposit"]) if r.get("refundable_deposit") else None
        el = (r.get("elevator") or {}).get("value")
        fu = (r.get("furnished") or {}).get("value")
        fn, fs = r.get("floor_number"), r.get("floors")
        p = {"floor": (f"{fn}. podlaží" + (f" z {fs}" if fs else "")) if isinstance(fn, int) and fn > 0 else None,
             "lift": True if el == 1 else False if el == 2 else None,
             "furnished": {1: "vybavený", 2: "nevybavený", 3: "částečně vybavený"}.get(fu),
             "outdoor": [w for w, k in (("balkon", "balcony"), ("lodžie", "loggia"), ("terasa", "terrace")) if r.get(k)] or None,
             "available": _fmt_date(r["ready_date"]) if r.get("ready_date") else None,
             "commission": False if r.get("tenant_not_pay_commission") else None}
        desc = r.get("advert_description") or ""
        return " ".join(str(r.get(k) or "") for k in ("price_note", "cost_of_living", "advert_description")), known, p, desc, r.get("price_note") or ""
    if src == "bezrealitky":
        d = next_data(get(x["url"], tries=2))
        found = []
        def walk(o):
            if isinstance(o, dict):
                if str(o.get("id")) == str(x["id"]) and ("deposit" in o or "serviceCharges" in o):
                    found.append(o)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(d)
        o = found[0] if found else {}
        et, tf = o.get("etage"), o.get("totalFloors")
        p = {"floor": (f"{et}. podlaží" + (f" z {tf}" if tf else "")) if isinstance(et, int) and et > 0 else None,
             "lift": True if o.get("lift") else None,   # False u Bezrealitek znamená i „nevyplněno"
             "furnished": {"VYBAVENY": "vybavený", "CASTECNE": "částečně vybavený", "NEVYBAVENY": "nevybavený"}.get(o.get("equipped")),
             "outdoor": [w for w, k in (("balkon", "balcony"), ("lodžie", "loggia"), ("terasa", "terrace")) if o.get(k)] or None,
             "available": _fmt_date(o["availableFrom"]) if o.get("availableFrom") else None,
             "pets": True if o.get("petFriendly") else None, "commission": False}
        desc = o.get("description") or ""
        return f"poplatky {o.get('charges') or ''} Kč kauce {o.get('deposit') or ''} Kč", o.get("deposit"), p, desc, ""
    p = get(x["url"], tries=2, partial_ok=15000)   # cena a poznámka k ceně bývají hned na začátku
    if src == "bazos":
        m = re.search(r"<div class=popisdetail>(.*?)</div>", p, re.S)
        d = txt(m.group(1)) if m else ""
        return d, None, {}, d, ""
    params, desc = {}, ""
    if src == "idnes":
        kv = {txt(a): (txt(b), "icon-check" in b, "icon-cross" in b) for a, b in re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", p, re.S)}
        if kv.get("Podlaží"):
            params["floor"] = kv["Podlaží"][0].split(" (")[0]
        if "Výtah" in kv:
            params["lift"] = True if kv["Výtah"][1] or kv["Výtah"][0].lower() == "ano" else False if kv["Výtah"][2] or kv["Výtah"][0].lower() == "ne" else None
        v = (kv.get("Vybavení") or ("",))[0].lower()
        params["furnished"] = "částečně vybavený" if "částečně" in v else "nevybavený" if v.startswith("ne") else "vybavený" if "zaříz" in v or "vybav" in v else None
        if kv.get("Datum nastěhování"):
            params["available"] = _fmt_date(kv["Datum nastěhování"][0])
        m = re.search(r'<div class="b-desc[^"]*"[^>]*>(.*?)</div>', p, re.S)
        desc = txt(m.group(1)) if m else ""
    elif src == "ceskereality":
        kv = {txt(a): txt(b) for a, b in re.findall(r'<span class="i-info__title">(.*?)</span>\s*<span class="i-info__value">(.*?)</span>', p, re.S)}
        if re.match(r"\d{1,2}\.?$", kv.get("Patro", "")):
            params["floor"] = kv["Patro"].rstrip(".") + ". patro"
        if kv.get("Balkóny"):
            params["outdoor"] = [w.strip().lower().replace("balkón", "balkon") for w in kv["Balkóny"].split(",")][:2]
        if "Provize" in kv.get("Cena nezahrnuje", ""):
            params["commission"] = True
        m = re.search(r'<div class="entry-content">(.*?)</div>', p, re.S)
        desc = txt(m.group(1)) if m else ""
    elif src == "realitybrno":
        # „17 500 Kč za měsíc" + „+ 5.829 Kč služby + kauce + provize RK" hned pod fotkami
        lab = re.search(r'<div class="estate-price-info">.*?<span class="label">(.*?)</span>', p, re.S)
        note = txt(lab.group(1)) if lab else ""
        if "provize" in note.lower():
            params["commission"] = True
        kv = {txt(a): txt(b) for a, b in re.findall(r"<tr>\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*</tr>", p, re.S)}
        if re.match(r"\d{1,2}\.?$", kv.get("Patro", "")):
            params["floor"] = kv["Patro"].rstrip(".") + ". patro"
        m = re.search(r'<p data-block-name="description-text">(.*?)</p>', p, re.S)
        desc = txt(m.group(1)) if m else ""
        gps = re.search(r"maps/embed/v1/place\?[^\"]*?q=(4\d\.\d+),(1\d\.\d+)", p)
        if gps and x.get("approx") is not False and in_brno(float(gps.group(1)), float(gps.group(2))):
            x["lat"], x["lon"], x["approx"] = float(gps.group(1)), float(gps.group(2)), False
        return note + " " + desc, None, params, desc, note
    elif src == "realitymix":
        m = re.search(r'(?:Popis nemovitosti|Popis)\s*</h2>(.*?)</div>', p, re.S)
        desc = txt(m.group(1)) if m else ""
    elif src == "eurobydleni":
        m = re.search(r'class="box-params">(.*?)Zobrazit celý popis', p, re.S)
        bp = txt(m.group(1)) if m else ""
        m = re.search(r"Patro, podlaží:\s*(\d{1,2}\.\s*podlaží|přízemí)", bp)
        if m:
            params["floor"] = m.group(1)
        m = re.search(r"Vybavení objektu\s+(.*)$", bp)
        if m:
            vo = m.group(1)
            params["lift"] = True if "Výtah" in vo else None
            if "Zařízeno nábytkem" in vo:
                params["furnished"] = "vybavený"
        m = re.search(r'<div class="box-desc[^"]*">(.*?)</div>', p, re.S)
        desc = txt(m.group(1)) if m else ""
    elif src == "ulovdomov":
        return "", None, x.get("_ud") or {}, x.get("_ud_desc") or "", ""
    t = txt(re.sub(r"<(script|style)[^>]*>.*?</\1>", "", p, flags=re.S))
    cut = re.search(r"Podobné (?:nemovitosti|nabídky|inzeráty)", t)
    return (t[:cut.start()] if cut else t), None, params, desc, ""


_COST_USED = [0]
COST_BUDGET = int(E("COST_BUDGET", "10"))   # listing detail pages fetched per run (fees, deposit, labels)


def fill_costs(c, x, src):
    """Doplní x['fees'], x['incl'], x['deposit'], x['tags'] — z cache, jinak z detailu (omezeně za kolo)."""
    r = c.execute("select fees, incl, deposit, ts, tags, descr from costs where url=?", (x["url"],)).fetchone()
    if r and r[1] == -1 and time.time() - r[3] > 6 * 3600:
        r = None                              # detail se minule nenačetl — zkusit znovu po 6 h
    if r and r[4] is None and r[1] != -1:
        r = None                              # uloženo starší verzí bez štítků
    if not r:
        if _COST_USED[0] >= COST_BUDGET:
            return
        _COST_USED[0] += 1
        try:
            if src != "ulovdomov":
                time.sleep(1)
            text, known_dep, params, desc, note = _detail_text(src, x)
            if src == "ulovdomov":
                f, incl, dep = x.get("fees"), False, x.get("deposit")
            else:
                f, incl, dep = costs_from_text(text, x.get("price"))
            # Jen popis, NIKDY celá stránka: v navigaci webů jsou slova „Ateliéry", „Výtah", „Balkon".
            tags = make_tags(params, desc, note)
            r = (f, int(incl), known_dep or dep, int(time.time()), json.dumps(tags, ensure_ascii=False), (desc or "")[:4000])
            c.execute("insert or replace into costs values(?,?,?,?,?,?,?)", (x["url"], *r))
        except Exception as e:
            print(f"detail {x['url']}: {type(e).__name__}: {e}", file=sys.stderr)
            c.execute("insert or replace into costs values(?,?,?,?,?,?,?)", (x["url"], None, -1, None, int(time.time()), None, None))
            return
    x["fees"] = x.get("fees") or r[0]
    x["incl"] = r[1] == 1 and not x.get("fees")
    x["deposit"] = x.get("deposit") or r[2]
    if r[4]:
        x["tags"] = json.loads(r[4])
    if r[5]:
        x["descr"] = r[5]


def fill_area(c, items, budget=12):
    """Eurobydlení nemá plochu ve výpisu — dotáhne se z detailu a uloží, ať se to dělá jednou."""
    for x in items:
        r = c.execute("select area from detail where url=?", (x["url"],)).fetchone()
        if r:
            x["area"] = r[0]
            continue
        if budget <= 0:
            continue
        budget -= 1
        try:
            time.sleep(1)
            p = txt(get(x["url"]))
            m = re.search(r"Plocha užitná:\s*(\d+(?:[.,]\d+)?)\s*m", p) or re.search(r"Plocha podlahová:\s*(\d+(?:[.,]\d+)?)\s*m", p)
            x["area"] = int(float(m.group(1).replace(",", "."))) if m else None
            c.execute("insert or replace into detail values(?,?,?)", (x["url"], x["area"], int(time.time())))
        except Exception as e:
            print(f"detail {x['url']}: {e}", file=sys.stderr)


def alert_block(x):
    """Why this flat should NOT be alerted (config [filters] and places' max_minutes), or None.
    Used for alerts and for the dashboard's "matches my alert settings" switch."""
    if too_late(x):
        return "late"
    lab = labels(x.get("tags"))
    if FURNITURE:
        fur = next((f for f in ("unfurnished", "partly furnished", "furnished") if f in lab), None)
        if fur and fur not in FURNITURE:
            return "furn"
    if any(l in lab for l in SKIP_LABELS):
        return "label"
    if REQUIRE_LABELS and not all(l in lab for l in REQUIRE_LABELS):
        return "label"
    if SKIP_WORDS:
        hay = norm(" ".join(str(x.get(k) or "") for k in ("disp", "place", "street", "url", "descr", "title")))
        if any(re.search(rf"(?<![a-z0-9]){re.escape(norm(w))}", hay) for w in SKIP_WORDS if norm(w)):
            return "word"
    for k, lim in MAX_MIN.items():
        v = (x.get("dist") or {}).get(k) or {}
        if lim and v.get("mhd") and v["mhd"] > lim:
            return "far"
    return None


def too_late(x):
    if not AVAIL_BY:
        return False
    from datetime import date
    try:
        m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})$", AVAIL_BY.strip()) or re.match(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})$", AVAIL_BY.strip())
        lim = date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if len(m.group(1)) == 4 else date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except (AttributeError, ValueError):
        print(f"available_by: can't read \"{AVAIL_BY}\" (expected e.g. 2027-03-01)", file=sys.stderr)
        return False
    av = avail_date(x.get("tags"))
    return av is not None and av > lim


def avail_date(tags):
    """Datum nastěhování ze štítku („ihned" / „od 1. 10."), nebo None, když neuvedeno."""
    from datetime import date
    for t in tags or []:
        if t == "ihned":
            return date.today()
        m = re.match(r"od (\d{1,2})\. (\d{1,2})\.$", t)
        if m:
            today = date.today()
            try:
                d = date(today.year, int(m.group(2)), int(m.group(1)))
            except ValueError:
                return None
            # štítek nese jen den a měsíc; „od 1. 2." v září = příští rok (stejně jako _fmt_date)
            return date(today.year + 1, d.month, d.day) if d < today - timedelta(days=60) else d
    return None


def parse_day(v, default=None):
    from datetime import date
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})$", (v or "").strip())
    if m:
        try:
            return date(*map(int, m.groups()))
        except ValueError:
            pass
    return default


def write_public(c, report_rows):
    """Writes site/data.json for the dashboard: the current matching offer, merged
    across portals, newest first. The page does all filtering/sorting in the browser,
    so this only needs plain numbers."""
    rows = []
    for src, data in c.execute("select source, data from cur"):
        if src not in SOURCES_ON:
            continue                          # source switched off: its old offer is no longer valid
        x = json.loads(data); x["_src"] = src
        rows.append(x)
    # When each source was first stored. What was in it back then never went out
    # as an alert, so it must not show up as NEW on the dashboard either.
    seed = dict(c.execute("select source, min(first_seen) from seen group by source").fetchall())
    for x in rows:
        x["_old"] = x.get("first_seen", 0) <= seed.get(x["_src"], 0) + 60
    rows.sort(key=lambda x: (x["_old"], -x.get("first_seen", 0)))
    for x in rows:                            # position for older items, gradually within the budget
        if x.get("lat") is None and locate(c, x):
            c.execute("update cur set data=? where source=? and id=?",
                      (json.dumps({k: v for k, v in x.items() if not k.startswith("_")}, ensure_ascii=False), x["_src"], x["id"]))
    for x in rows:
        x["mc"] = area_of(x)
    rows = [x for x in rows if x["mc"] not in (None, "?")]
    for x in rows:                            # fees and deposit only for flats that are shown
        before = (x.get("fees"), x.get("deposit"), x.get("incl"), x.get("tags"))
        fill_costs(c, x, x["_src"])
        if (x.get("fees"), x.get("deposit"), x.get("incl"), x.get("tags")) != before:
            c.execute("update cur set data=? where source=? and id=?",
                      (json.dumps({k: v for k, v in x.items() if not k.startswith("_") and k not in ("mc", "dist")}, ensure_ascii=False), x["_src"], x["id"]))
    rows = [x for x in rows if not over_total(x)]
    groups = []
    for x in rows:
        for g in groups:
            if same_flat(g[0], x):
                g.append(x); break
        else:
            groups.append([x])
    now = time.time()
    items = []
    prio = list(SOURCES)                      # order in SOURCES = which portal to trust more for duplicates
    for g in groups:
        g.sort(key=lambda y: (y.get("lat") is None, bool(y.get("approx")), prio.index(y["_src"])))
        x = g[0]
        x["dist"] = distances(x)
        # Old = first seen while seeding the source (no alert). A portal added later can
        # "seed" a flat that came as new from another portal an hour earlier, so the
        # earlier time wins.
        t_old = min((y.get("first_seen", now) for y in g if y["_old"]), default=None)
        t_new = min((y.get("first_seen", now) for y in g if not y["_old"]), default=None)
        old = t_new is None or (t_old is not None and t_old <= t_new)
        first = t_old if old else t_new
        for k in ("fees", "deposit", "descr"):
            if not x.get(k):
                x[k] = next((y.get(k) for y in g if y.get(k)), None)
        if not x.get("fees"):
            x["incl"] = any(y.get("incl") for y in g)
        if not x.get("tags"):
            x["tags"] = next((y.get("tags") for y in g if y.get("tags")), None) or []
        av = avail_date(x.get("tags"))
        zone = next((z for z, names in ZONES.items() if any(n in x["mc"] or n.split("-", 1)[1] in x["mc"] for n in names)), "")
        items.append({
            "title": " · ".join(v for v in [x.get("disp"), f"{x['area']} m²" if x.get("area") else None] if v) or T("flat", "byt"),
            "disp": x.get("disp") or "", "rooms": rooms(x), "area": x.get("area"),
            "price": x.get("price"), "fees": x.get("fees"), "incl": bool(x.get("incl")),
            "total": (x["price"] + x["fees"]) if x.get("fees") and x.get("price") else None,
            "deposit": x.get("deposit"),
            "tags": tags_shown(x.get("tags")), "labels": sorted(labels(x.get("tags"))),
            "avail": av.isoformat() if av else None,
            "district": area_label(x["mc"]), "zone": zone, "place": x.get("place") or "",
            "lat": x.get("lat"), "lon": x.get("lon"), "approx": bool(x.get("approx")),
            "photo": fix_photo(x.get("photo") or next((y.get("photo") for y in g if y.get("photo")), "")) or "",
            "url": x.get("url") or "",
            "src": SOURCES[x["_src"]][0],
            "also": [{"src": SOURCES[y["_src"]][0], "url": y.get("url") or ""} for y in g[1:]],
            "note": note_shown(x.get("note")),
            "first_seen": int(first), "old": old, "new": not old and now - first < 86400,
            "dist": {k: {"km": v["km"], "mhd": v.get("mhd")} for k, v in (x.get("dist") or {}).items()},
            "block": alert_block(x) or "",
        })
    items.sort(key=lambda i: (i["old"], -i["first_seen"]))
    health = [{"name": SOURCES[k][0], "ok": not r[1], "count": r[0], "error": r[1] or ""} for k, r in report_rows.items()]
    out = {"updated": int(now), "lang": LANG, "criteria": criteria_text(), "repo": E("GITHUB_REPOSITORY", ""),
           "alert_filters": {"furniture": FURNITURE, "skip_labels": SKIP_LABELS, "require_labels": REQUIRE_LABELS, "skip_words": SKIP_WORDS,
                             "available_by": AVAIL_BY},
           "count": len(items), "new24": sum(1 for i in items if i["new"]), "sources": health,
           "places": [{"key": k, "name": n, "lat": la, "lon": lo, "max_minutes": MAX_MIN.get(k, 0)}
                      for k, (n, la, lo) in TARGETS.items()],
           "zones": {z: T(*ZONE_NAMES[z]) for z in ZONES},
           "districts": {n: MC_POLY[n] for n in AREAS if n in MC_POLY},
           "transit_info": T("Transit = average door-to-door public transport time on a weekday, "
                             "for arriving in each place's time window (IDS JMK timetable).",
                             "MHD = průměrná doba cesty dveře–dveře v pracovní den s příjezdem v časovém okně "
                             "daného místa (jízdní řád IDS JMK)."),
           "items": items}
    os.makedirs(PUBLIC, exist_ok=True)
    tmp = os.path.join(PUBLIC, "data.json.tmp")
    with open(tmp, "w") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(PUBLIC, "data.json"))


def run(dry=False):
    global FULL
    c = db()
    now = int(time.time())
    first_run = meta(c, "seeded") is None
    # Po změně kritérií (cena, plocha, MČ) by jinak najednou přišla celá dosud
    # odfiltrovaná nabídka — u 18 → 23,5 tis. a celého Brna to jsou stovky zpráv.
    # Takové kolo proto nabídku jen uloží jako viděnou (na Glance je vidět celá)
    # a pošle jedno shrnutí; zprávy pak chodí jen za opravdu nové inzeráty.
    # Značka je PO ZDROJÍCH a zapíše se jen po úspěšném čtení: když zdroj v kole
    # změny spadne (iDNES občas utne spojení), uloží se potichu až v dalším
    # povedeném kole — jinak by z něj pak naráz přišla celá odložená nabídka.
    crit = f"{MAX_PRICE}|{MAX_TOTAL}|{MIN_AREA}|{MIN_PRICE}|{MAX_AREA}|{MIN_ROOMS}|{MAX_ROOMS}|{','.join(sorted(AREAS))}"
    # Sources that only read their first pages do a full crawl about once an hour.
    # (Scheduled runs don't land on exact minutes, so this goes by the last full crawl.)
    full_due = now - int(meta(c, "last_full") or 0) >= 55 * 60
    reseeded = []
    new_total, report, report_rows = 0, [], {}
    for key in SOURCES_ON:
        label, fn = SOURCES[key]
        # A source that has never been read successfully is "first" (src_first below), not "changed settings".
        prev_crit = meta(c, f"criteria:{key}")
        reseed = not first_run and prev_crit is not None and prev_crit != crit
        src_first = reseed or not c.execute("select 1 from seen where source=? limit 1", (key,)).fetchone()
        FULL = src_first or full_due
        try:
            items, raw = fn()
            err = None if raw > 0 else "read 0 listings (site changed or blocked?)"
        except Exception as e:
            items, raw, err = [], 0, f"{type(e).__name__}: {e}"[:300]
        # Topovaný inzerát („Tip regionu" na RealityMIXu) bývá na stránce dvakrát.
        items = list({x["id"]: x for x in items}.values())
        for x in items:
            if not in_brno(x.get("lat"), x.get("lon")):
                x["lat"] = x["lon"] = None     # Eurobydlení občas posílá 0,0
        if key == "eurobydleni":
            fill_area(c, [x for x in items if x.get("area") is None and matches(x)])
        hit = [x for x in items if matches(x)]
        fresh = [x for x in hit if not c.execute("select 1 from seen where source=? and id=?", (key, x["id"])).fetchone()]
        report_rows[key] = (len(hit), err)
        others = [json.loads(d) for (d,) in c.execute("select data from cur where source<>?", (key,))]
        skipped = {"outside": 0, "later": 0}
        for x in fresh:
            x["first_seen"] = now
            if not (first_run or src_first):
                budget_left = _GEO_USED[0] < GEO_BUDGET
                located = locate(c, x)
                x["mc"] = area_of(x)
                if x["mc"] is None or x["mc"] == "?":
                    if not located and not budget_left and x["mc"] == "?":
                        skipped["later"] += 1  # poloha se dohledá v dalším kole; zatím neukládat jako viděný
                        continue
                    skipped["outside"] += 1
                    if not dry:
                        c.execute("insert or ignore into seen values(?,?,?,?,?,?,?)",
                                  (key, x["id"], now, x["price"], x["area"], x.get("street"), x["url"]))
                    continue
            if not (first_run or src_first) and not dry:
                fill_costs(c, x, key)
                if over_total(x):             # poplatky z detailu přetáhly strop „nájem + poplatky"
                    skipped["over budget"] = skipped.get("over budget", 0) + 1
                    c.execute("insert or ignore into seen values(?,?,?,?,?,?,?)",
                              (key, x["id"], now, x["price"], x["area"], x.get("street"), x["url"]))
                    continue
            dup = None
            for y in others:
                if y.get("price") == x.get("price") and y.get("area") == x.get("area") and x.get("price") and x.get("area"):
                    if same_flat(x, y):
                        dup = "SAME"; break
                    dup = dup or "?"
            if dup == "?":
                dup = next((SOURCES[s][0] for (s, d) in c.execute("select source, data from cur where source<>?", (key,))
                            if json.loads(d).get("price") == x.get("price") and json.loads(d).get("area") == x.get("area")), None)
            if dry:
                x["dist"] = distances(x)
                print(("DUP " if dup == "SAME" else "NEW ") + f"[{label}] {x['disp']} {x['area']} m² {x['price']} {x['place']} | {dist_text(x)} | {x['url']}")
            elif not (first_run or src_first) and dup != "SAME" and (x.update(dist=distances(x)) or alert_block(x)):
                why = alert_block(x)
                skipped["filtered: " + why] = skipped.get("filtered: " + why, 0) + 1
            elif not (first_run or src_first) and dup != "SAME":
                announce(x, label, dup_of=dup)
                new_total += 1
                time.sleep(1.2)                # Telegram limit ~1 zpráva/s na chat
            if not dry:
                c.execute("insert or ignore into seen values(?,?,?,?,?,?,?)",
                          (key, x["id"], now, x["price"], x["area"], x.get("street"), x["url"]))
        report.append(f"{label}: read {raw}, matching {len(hit)}, new {len(fresh)}"
                      + "".join(f" ({k} {v})" for k, v in skipped.items() if v)
                      + (f", ERROR {err}" if err else ""))
        if not dry and not err:
            # aktuální nabídka zdroje; při chybě zůstává poslední známá, ať Glance nezeje prázdnotou
            old = {i: json.loads(d) for i, d in c.execute("select id, data from cur where source=?", (key,))}
            fs = dict(c.execute("select id, first_seen from seen where source=?", (key,)).fetchall())
            c.execute("delete from cur where source=?", (key,))
            # zdroje s částečným procházením (mimo plné kolo) si nechají i neviděné staré položky
            keep = {}
            if not FULL and key in PARTIAL:
                for i, o in old.items():
                    if not in_brno(o.get("lat"), o.get("lon")):
                        o["lat"] = o["lon"] = None
                    if o.get("area") is None or o.get("area", 0) > 300:
                        r = c.execute("select area from detail where url=?", (o.get("url"),)).fetchone()
                        o["area"] = r[0] if r else None
                    if matches(o):
                        keep[i] = o
            merged = dict(keep)
            for x in hit:
                o = old.get(x["id"], {})
                for k in ("lat", "lon", "approx"):
                    if x.get(k) is None and o.get(k) is not None:
                        x[k] = o[k]
                x["first_seen"] = fs.get(x["id"], now)
                x.pop("dist", None)
                merged[x["id"]] = x
            c.executemany("insert into cur values(?,?,?)", [(key, i, json.dumps(x, ensure_ascii=False)) for i, x in merged.items()])
        if not dry:
            h = c.execute("select fails, alerted from health where source=?", (key,)).fetchone() or (0, 0)
            if err:
                fails = h[0] + 1
                c.execute("insert or replace into health(source,fails,alerted,last_ok,last_count,last_error) "
                          "values(?,?,?,(select last_ok from health where source=?),?,?)", (key, fails, h[1], key, raw, err))
                if fails >= FAIL_ALERT_RUNS and not h[1]:
                    send(T(f"⚠️ Flat watcher: {label} has returned nothing for {fails} checks in a row.\n{err}",
                           f"⚠️ Hlídač bytů: zdroj {label} nejede už {fails} běhů.\n{err}"),
                         title=T("Flat watcher – portal down", "Hlídač bytů – výpadek zdroje"), prio="default")
                    c.execute("update health set alerted=1 where source=?", (key,))
            else:
                if h[1]:
                    send(T(f"✅ Flat watcher: {label} is working again ({raw} listings).",
                           f"✅ Hlídač bytů: {label} zase jede ({raw} inzerátů)."),
                         title=T("Flat watcher – portal back", "Hlídač bytů – zdroj obnoven"), prio="low")
                c.execute("insert or replace into health values(?,?,?,?,?,?)", (key, 0, 0, now, raw, None))
            if not err:
                if reseed:
                    reseeded.append(label)
                meta(c, f"criteria:{key}", crit)
        c.commit()
    if not dry:
        if full_due:
            meta(c, "last_full", now)
        dash = T(" It's all on the dashboard.", " Celá je na dashboardu.")
        if first_run:
            meta(c, "seeded", now)
            n = c.execute("select count(*) from seen").fetchone()[0]
            send(T(f"🟢 Flat watcher is running. {criteria_text()}.\n"
                   f"The current offer ({n} listings) is saved as already seen.{dash} From now on you only get alerts for new flats.\n\n",
                   f"🟢 Hlídač bytů běží. {criteria_text()}.\n"
                   f"Aktuální nabídka ({n} inzerátů) je uložená jako viděná.{dash} Odteď chodí jen nové.\n\n") + "\n".join(report),
                 title=T("Flat watcher started", "Hlídač bytů spuštěn"), prio="default")
        elif reseeded and meta(c, "criteria_note") != crit:
            # One summary per settings change, not one per late source.
            send(T(f"🔧 Flat watcher: new settings: {criteria_text()}.\n"
                   f"Everything that matches right now is saved as already seen.{dash} Alerts continue for new flats.\n\n",
                   f"🔧 Hlídač bytů: nová kritéria: {criteria_text()}.\n"
                   f"Současná nabídka je uložená jako viděná.{dash} Zprávy odteď chodí za nové inzeráty.\n\n")
                 + "\n".join(report), title=T("Flat watcher – new settings", "Hlídač bytů – nová kritéria"), prio="default")
            meta(c, "criteria_note", crit)
        meta(c, "last_run", now)
        meta(c, "new_today", (int(meta(c, "new_today") or 0) if meta(c, "today") == datetime.now().strftime("%F") else 0) + new_total)
        meta(c, "today", datetime.now().strftime("%F"))
        if DAILY_AT and datetime.now().strftime("%H:%M") >= DAILY_AT and meta(c, "daily_sent") != datetime.now().strftime("%F"):
            bad = [r for r in report if "ERROR" in r]
            send(T(f"Flat watcher is running. New today: {meta(c, 'new_today')}.\n", f"Hlídač bytů běží. Dnes nových: {meta(c, 'new_today')}.\n")
                 + ("\n".join(bad) if bad else T("All portals OK.", "Všechny zdroje OK.")),
                 title=T("Flat watcher – daily check", "Hlídač bytů – denní kontrola"), prio="min")
            meta(c, "daily_sent", datetime.now().strftime("%F"))
        try:
            write_public(c, report_rows)
        except Exception as e:
            print(f"dashboard data: {type(e).__name__}: {e}", file=sys.stderr)
        c.commit()
    print(datetime.now().strftime("%F %T"), "|", " | ".join(report), f"| geocoded {_GEO_USED[0]}")



def status():
    c = db()
    print("last run:", datetime.fromtimestamp(int(meta(c, "last_run") or 0)))
    for r in c.execute("select source, fails, alerted, datetime(last_ok,'unixepoch','localtime'), last_count, last_error from health"):
        print(r)
    for r in c.execute("select source, count(*) from seen group by source"):
        print(r)


from districts import MC_POLY

if AREAS == ["*"]:
    AREAS[:] = list(MC_POLY)
_bad = [a for a in AREAS + AREAS_MAYBE if a not in MC_POLY]
if _bad:
    sys.exit(f"config.toml: unknown district(s) {_bad}. Use the exact names from README.md, "
             f"e.g. \"Brno-střed\". Valid names: {', '.join(MC_POLY)}")
_badl = [l for l in SKIP_LABELS + REQUIRE_LABELS if l not in {v.lower() for v in _TAG_EN.values()}]
_badf = [f for f in FURNITURE if f not in ("furnished", "partly furnished", "unfurnished")]
if _badf:
    sys.exit(f"config.toml: furniture can only contain \"furnished\", \"partly furnished\" and \"unfurnished\", not {_badf}")
if _badl:
    print(f"warning: config.toml label(s) {_badl} are not labels the watcher produces; they will never match", file=sys.stderr)


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--test" in a:
        if not (DISCORD_WEBHOOK or NTFY_URL or (TG_TOKEN and TG_CHAT)):
            sys.exit("No alert channel is set up. Add NTFY_URL or DISCORD_WEBHOOK as a repository secret (README, step 2).")
        print("sent" if send(T("🧪 Test alert from the flat watcher. If you can read this, alerts work.",
                               "🧪 Zkušební zpráva z hlídače bytů. Když tohle čteš, zprávy fungují."),
                             title=T("Flat watcher – test", "Hlídač bytů – test"), prio="default")
              else "NOT SENT. Check the NTFY_URL / DISCORD_WEBHOOK / TELEGRAM_TOKEN + TELEGRAM_CHAT_ID secrets.")
    elif "--telegram-chat-id" in a:
        # Botovi musí nejdřív někdo napsat; getUpdates pak vrátí ID toho chatu.
        if not TG_TOKEN:
            sys.exit("TELEGRAM_TOKEN is missing")
        for _ in range(40):
            d = json.loads(get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"))
            ids = [(u.get("message") or u.get("my_chat_member") or {}).get("chat", {}).get("id") for u in d.get("result", [])]
            ids = [i for i in ids if i]
            if ids:
                print(ids[-1]); break
            time.sleep(3)
        else:
            sys.exit("nobody has messaged the bot yet: send it /start in Telegram")
    elif "--status" in a:
        status()
    else:
        run(dry="--dry-run" in a)

