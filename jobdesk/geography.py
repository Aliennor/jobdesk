"""Conservative location matching for the Europe internship search."""

from functools import lru_cache
import re

# Use country labels and distinctive cities that appear in public job feeds.
# Transcontinental countries are handled through explicitly European locations.
EUROPE_COUNTRIES = {
    "AL": "Albania|Albanien", "AD": "Andorra", "AT": "Austria|Österreich|Oesterreich",
    "BY": "Belarus|Weißrussland", "BE": "Belgium|Belgien|Belgique|België",
    "BA": "Bosnia and Herzegovina|Bosnien und Herzegowina", "BG": "Bulgaria|Bulgarien",
    "HR": "Croatia|Kroatien|Hrvatska", "CY": "Cyprus|Zypern", "CZ": "Czechia|Czech Republic|Tschechien|Česko",
    "DK": "Denmark|Dänemark|Danmark", "EE": "Estonia|Estland|Eesti", "FI": "Finland|Finnland|Suomi",
    "FR": "France|Frankreich", "DE": "Germany|Deutschland", "GR": "Greece|Griechenland|Hellas",
    "HU": "Hungary|Ungarn|Magyarország", "IS": "Iceland",
    "IE": "Ireland|Irland|Éire", "IT": "Italy|Italien|Italia", "XK": "Kosovo|Kosova",
    "LV": "Latvia|Lettland|Latvija", "LI": "Liechtenstein", "LT": "Lithuania|Litauen|Lietuva",
    "LU": "Luxembourg|Luxemburg", "MT": "Malta", "MD": "Moldova|Moldau", "MC": "Monaco",
    "ME": "Montenegro|Crna Gora", "NL": "Netherlands|Niederlande|Nederland|Holland",
    "MK": "North Macedonia|Nordmazedonien|Macedonia", "NO": "Norway|Norwegen|Norge",
    "PL": "Poland|Polen|Polska", "PT": "Portugal", "RO": "Romania|Rumänien|România",
    "SM": "San Marino", "RS": "Serbia|Serbien|Srbija", "SK": "Slovakia|Slowakei|Slovensko",
    "SI": "Slovenia|Slowenien|Slovenija", "ES": "Spain|Spanien|España",
    "SE": "Sweden|Schweden|Sverige", "CH": "Switzerland|Schweiz|Suisse|Svizzera",
    "UA": "Ukraine", "GB": "United Kingdom|Great Britain|England|Scotland|Wales|Northern Ireland",
    "UK": "United Kingdom", "VA": "Vatican City", "FO": "Faroe Islands",
    "GI": "Gibraltar", "GG": "Guernsey", "JE": "Jersey", "IM": "Isle of Man",
}

EUROPE_HUBS = (
    "Munich|München|Munchen|Garching|Berlin|Hamburg|Frankfurt|Stuttgart|Düsseldorf|Cologne|Köln|Bonn|Dresden|"
    "Leipzig|Bremen|Hannover|Karlsruhe|Darmstadt|Nürnberg|Nuremberg|Aachen|Wolfsburg|Ingolstadt|Bayern|Bavaria|"
    "London|Edinburgh|Glasgow|Manchester|Bristol|Oxford|Dublin|Cork|Belfast|"
    "Paris|Lyon|Toulouse|Bordeaux|Lille|Nantes|Grenoble|Nice|Sophia Antipolis|Clermont-Ferrand|Saint-Ouen|"
    "Amsterdam|Rotterdam|Utrecht|Eindhoven|The Hague|Den Haag|Brussels|Bruxelles|Antwerp|Ghent|Leuven|"
    "Zurich|Zürich|Geneva|Genève|Basel|Lausanne|Bern|Zug|Vienna|Wien|Graz|Linz|Salzburg|"
    "Prague|Praha|Brno|Bratislava|Budapest|Warsaw|Warszawa|Krakow|Kraków|Wrocław|Wroclaw|Gdansk|Gdańsk|"
    "Copenhagen|København|Aarhus|Stockholm|Gothenburg|Göteborg|Malmö|Oslo|Trondheim|Helsinki|Espoo|Tampere|"
    "Barcelona|Madrid|Valencia|Málaga|Bilbao|Seville|Sevilla|Lisbon|Lisboa|Porto|Braga|"
    "Milan|Milano|Turin|Torino|Rome|Roma|Bologna|Florence|Firenze|Naples|Napoli|"
    "Tallinn|Tartu|Riga|Vilnius|Kaunas|Bucharest|București|Cluj|Timișoara|Sofia|Plovdiv|"
    "Athens|Thessaloniki|Ljubljana|Zagreb|Belgrade|Sarajevo|Skopje|Tirana|Podgorica|Pristina|Chișinău|"
    "Kyiv|Kiev|Lviv|Reykjavík|Nicosia|Limassol|Valletta|Moscow|Saint Petersburg"
).split("|")
REGIONAL_LABELS = (
    "Europe", "European Union", "European Economic Area", "EU", "EEA", "EU/EEA",
    "Europa", "Europäische Union", "Europe-wide", "Europe only", "EU only", "DACH",
)
# These labels can resolve city-name collisions such as London, Ontario.
NON_EUROPE_HINTS = re.compile(
    r"\b(?:united states(?: of america)?|usa|canada|ontario|quebec|british columbia|alberta|saskatchewan|"
    r"manitoba|nova scotia|new brunswick|texas|california|massachusetts|iowa|florida|idaho|kentucky|ohio|"
    r"mississippi|new jersey|new york|rhode island|missouri|the carolinas|north dakota|south dakota|"
    r"north carolina|south carolina|new hampshire|tennessee|vermont|arizona|oregon|"
    r"australia|new zealand|india|china|japan|singapore|"
    r"united arab emirates|uae|south africa|brazil|mexico|argentina|venezuela|chile|colombia|peru)\b"
    r"|(?:,\s*|\(\s*)(?:us|usa|ca|au|tx|ma|on|fl|ky|oh|id|ri|ms|nj|ny)(?:\s*\)|\s*$)"
)
LOCATION_SPLIT = re.compile(r"[;|\n]+|\s+/\s+|\s+or\s+")
RESTRICTED_REGION = re.compile(
    r"\b(?:outside|excluding|except|not in|ausserhalb)\s+(?:the\s+)?(?:europe|eu|eea|europa)\b"
    r"|\b(?:europe(?:an)?|eu|eea|emea|cest|cet)\s+time\s*zone"
)


@lru_cache(maxsize=4096)
def europe_location(location):
    """Return the published place or region that supports Europe eligibility."""
    # Import lazily to reuse the app's location boundary rules without a module cycle.
    from .matching import fold, includes

    for segment in LOCATION_SPLIT.split(location.strip()):
        normalized = fold(segment)
        if not normalized or RESTRICTED_REGION.search(normalized):
            continue
        country_names = tuple(alias for variants in EUROPE_COUNTRIES.values() for alias in variants.split("|"))
        for index, part in enumerate(re.split(r"[,()]", segment)):
            token = part.strip()
            jurisdiction = fold(token).removesuffix(" only").strip()
            if jurisdiction.upper() in EUROPE_COUNTRIES and (index or token.isupper() or token.lower().endswith(" only")):
                return EUROPE_COUNTRIES[jurisdiction.upper()].split("|")[0]
            for label in (*REGIONAL_LABELS, *country_names):
                if jurisdiction == fold(label):
                    return label
        if NON_EUROPE_HINTS.search(normalized):
            continue
        for label in (*REGIONAL_LABELS, *country_names, *EUROPE_HUBS):
            if includes(segment, label):
                return label
    return ""
