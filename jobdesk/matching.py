"""Role eligibility and evidence-based ranking."""

import re
import unicodedata

from .geography import LOCATION_SPLIT, NON_EUROPE_HINTS, europe_location

ROLE_LABELS = {"working-student": "Working student", "internship": "Internship"}
DEFAULT_LOCATIONS = [
    "Munich", "München", "Munchen", "Garching", "Unterhaching", "Ottobrunn",
    "Taufkirchen", "Planegg", "Martinsried", "Gilching", "Weßling",
    "Oberpfaffenhofen", "Ismaning", "Unterschleißheim", "Dornach",
    "Aschheim", "Unterföhring", "Gräfelfing", "Haar", "Germering",
]
WORKING_STUDENT = re.compile(r"\b(?:werkstudi\w*|werkstudent\w*|working[\s-]*student\w*|student assistant\w*|studentisch\w* hilfskr\w*)\b")
INTERN = re.compile(
    r"\b(?:interns?|internships?|(?:pflicht|hochschul|freiwilligen?)?prakti(?:kum\w*|kant\w*)|"
    r"stagiaires?|stagiairs?|afstudeerstages?|tirocini[oi]|stagist[aei]|becari[oa]s?|practicas (?:profesionales|universitarias)|"
    r"estagi(?:o|ari[oa])s?|staz(?:yst[ay])?)\b|^practicas\b|^stage\s+(?:\d+\s+mois\b|"
    r"(?:[-:|]\s*)?(?:d['’]|de\b|en\b|a\b|\(|ingenieur\b|developpement\b|informatique\b|data\b|"
    r"software\b|machine learning\b|recherche\b|assistant\b|product\b|devops\b|cybersecurite\b))"
)
TOKENS = re.compile(r"[\w+#]+")
STOP_WORDS = set("""
and are can das der die einem for from have ich mit oder our that the their this und von was will with you
a an am as at be by en er es i im in is it of on or to we zu
""".split())
CEFR_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
GERMAN = r"\b(?:german(?:\s+(?:language|skills|proficiency|fluency)){0,2}|deutsch(?:kenntnisse|sprachkenntnisse|level)?|deutsche sprachkenntnisse)\b"
LEVEL = r"\b([abc][12])\b"
GERMAN_LEVEL = (
    re.compile(
        rf"{GERMAN}[ :(/-]*(?:(?:is required|are required|with|at least|at|of|on|auf|a|dem|level|niveau|cefr|ger|"
        rf"mind(?:estens)?\.?|min\.?|minimum)\s+)*{LEVEL}"
    ),
    re.compile(
        rf"{LEVEL}(?:[ -](?:level|niveau))?\s*(?:(?:or (?:higher|above|better)|oder hoher)\s+)?"
        rf"(?:(?:in|of|in der|fur)\s+)?{GERMAN}"
    ),
)
LANGUAGE_SIGNAL = re.compile(
    rf"\b(?:deutschkenntnisse|deutschsprachkenntnisse|deutsche sprachkenntnisse)\b"
    rf"|{GERMAN}\s+(?:language|skills|proficiency|fluency|kenntnisse|kenntnissen|in wort|in writing|and english|und englisch)\b"
    rf"|\b(?:gute[sn]?|fliessend\w*|verhandlungssicher\w*|muttersprachlich\w*|sehr gut\w*|"
    rf"fluent|fluency|native|proficiency|proficient|command|knowledge|speak|speaking|written|spoken)\s+"
    rf"(?:(?:in|of|auf)\s+)?{GERMAN}"
    rf"|{GERMAN}\s+(?:(?:is|are|ist|sind)\s+)?"
    rf"(?:required|mandatory|essential|optional|preferred|desirable|a (?:plus|bonus|must|nice.to.have)|"
    rf"von vorteil|erforderlich|voraussetzung|vorausgesetzt|erwunscht|wunschenswert|nicht erforderlich|"
    rf"not required|kein muss)\b"
)
REQUIRED_LANGUAGE = re.compile(
    r"\b(?:required|mandatory|essential|must(?: have)?|at least|minimum|min\.?|"
    r"(?:you|applicants|candidates) need|we require|or (?:higher|above|better)|"
    r"mind(?:estens)?\.?|oder (?:hoher|besser)|erforderlich|voraussetz\w*|zwingend|notwendig|pflicht)\b"
)
OPTIONAL_LANGUAGE = re.compile(
    r"\b(?:optional|preferred|preferably|desirable|desired|a plus|bonus|nice.to.have|"
    r"(?:not|isn['’]t|aren['’]t) (?:strictly )?(?:required|needed|necessary|mandatory|essential|a must)|"
    r"advantage(?:ous)?|helpful|beneficial|ideal(?:ly|erweise)|von vorteil|pluspunkt|erwunscht|"
    r"wunschenswert|(?:kein|keine) (?:muss|voraussetzung|pflicht)|"
    r"nicht (?:notwendig|erforderlich|vorausgesetzt|zwingend))\b"
)
LANGUAGE_ALTERNATIVE = re.compile(
    r"\b(?:or(?!\s+(?:higher|above|better)\b)|oder(?!\s+(?:hoher|besser)\b))\b"
    r"|\b(?:either|if|when|unless|depending on|only (?:required )?for|for client(?:-facing)? (?:work|projects?|assignments?)|"
    r"alternativ|sofern|falls|wenn|je nach|nur fur|bei kunden\w*)\b"
    r"|\b[abc][12]\s*(?:[-/]|to\b|bis\b)\s*[abc][12]\b"
    r"|\b(?:german\s*/\s*english|deutsch\s*/\s*englisch|english\s*/\s*german|englisch\s*/\s*deutsch)\b"
)
LANGUAGE_NEGATION = re.compile(r"\b(?:no|not|without|kein\w*|nicht|ohne)\b")
REQUIREMENTS_HEADING = re.compile(
    r"(?:requirements|(?:basic|minimum) qualifications|what you bring(?: to the table)?|qualifications|"
    r"your profile|your qualifications|what we(?: are|'re) looking for|"
    r"anforderungen|(?:dein|ihr) profil|das bringst du mit|was du mitbringst|mindestanforderungen)"
)
OPTIONAL_HEADING = re.compile(
    r"(?:nice.to.have(?:s)?|preferred qualifications|desirable qualifications|optional|bonus points|"
    r"wunschenswert|von vorteil|idealerweise|optionale anforderungen)"
)
OTHER_HEADING = re.compile(r"(?:benefits|our offer|what we offer|responsibilities|about us|"
                           r"deine aufgaben|uber uns|was wir bieten|unser angebot)")
SENTENCES = re.compile(
    r";\s*|(?<!\bz\.)(?<!\bB\.)(?<!\bDr\.)(?<!\be\.g\.)(?<!\bmind\.)(?<!\bmin\.)(?<=[.!?])\s+(?=[A-ZÄÖÜ])"
)
LANGUAGE_CLAUSES = re.compile(r",|\b(?:but|while|aber|wahrend)\b|\b(?:and|und)\b(?=\s+(?:english|englisch|german|deutsch\w*)\b)")
SHARED_REQUIREMENT = re.compile(r"\b(?:are|sind|werden) (?:required|mandatory|erforderlich|vorausgesetzt)\b")
SHARED_PREFERENCE = re.compile(rf"\b(?:are|sind|werden)\s+{OPTIONAL_LANGUAGE.pattern}")
LANGUAGE_PREDICATE = re.compile(r"\b(?:is|are|ist|sind|werden|need|require)\b")
CONTRAST = re.compile(r"\s+(?:but|aber)\s+", re.IGNORECASE)


def fold(text):
    normalized = unicodedata.normalize("NFKD", text.casefold())
    return "".join(
        "-" if unicodedata.category(char) == "Pd" or char == "−" else char
        for char in normalized if not unicodedata.combining(char)
    )


def includes(text, term):
    return bool(re.search(r"(?<!\w)" + re.escape(fold(term)) + r"(?!\w)", fold(text)))


def classify(title, type_hint=""):
    for signal in (fold(title), fold(type_hint)):
        if WORKING_STUDENT.search(signal):
            return "working-student"
        if INTERN.search(signal):
            return "internship"
    return ""


def words(text):
    return {word for word in TOKENS.findall(fold(text)) if len(word) >= 2 and word not in STOP_WORDS}


def evidence_in_order(title, description, facts):
    title_words = words(title)
    description_words = words(description)

    def rank(fact):
        fact_words = words(fact)
        return 3 * len(fact_words & title_words) + len(fact_words & description_words)

    return sorted(facts, key=rank, reverse=True)


def language_statements(line):
    for statement in SENTENCES.split(line):
        sides = CONTRAST.split(statement, maxsplit=1)
        if len(sides) == 2:
            preference, requirement = map(fold, sides)
            if (re.search(GERMAN, preference) and OPTIONAL_LANGUAGE.search(preference)
                    and re.search(GERMAN, requirement) and REQUIRED_LANGUAGE.search(requirement)):
                yield from sides
                continue
        yield statement


def german_language_review(description, german_cefr):
    """Quote German language evidence and compare only clear CEFR minimums."""
    notes = []
    section = ""
    section_has_content = False
    seen = set()
    for line in description.splitlines():
        line = line.strip().lstrip("•*- ").strip()
        heading = fold(line).rstrip(":")
        optional_heading = OPTIONAL_HEADING.fullmatch(heading)
        if optional_heading or REQUIREMENTS_HEADING.fullmatch(heading):
            section = "optional" if optional_heading else "required"
            section_has_content = False
            continue
        if not heading or OTHER_HEADING.fullmatch(heading):
            if heading or section_has_content:
                section = ""
            continue
        section_has_content = True
        for statement in language_statements(line):
            statement = statement.strip()
            normalized = fold(statement)
            levels = {level.upper() for pattern in GERMAN_LEVEL for level in pattern.findall(normalized)}
            language_signal = LANGUAGE_SIGNAL.search(normalized) or (section and re.fullmatch(GERMAN, normalized))
            if statement in seen or not (levels or language_signal):
                continue

            seen.add(statement)
            clauses = LANGUAGE_CLAUSES.split(normalized)
            german_clause = next((clause for clause in clauses if re.search(GERMAN, clause)), normalized)
            explicit_requirement = REQUIRED_LANGUAGE.search(german_clause)
            shared_preference = SHARED_PREFERENCE.search(normalized) and not LANGUAGE_PREDICATE.search(german_clause)
            uncertain_optional = any(
                OPTIONAL_LANGUAGE.search(clause)
                and not (explicit_requirement and re.search(r"\b(?:english|englisch\w*)\b", clause))
                for clause in clauses
            )
            shortfall = False
            if section == "optional" or OPTIONAL_LANGUAGE.search(german_clause) or shared_preference:
                label = "German mentioned as optional"
                attention = False
            elif (
                len(levels) == 1
                and not LANGUAGE_ALTERNATIVE.search(normalized)
                and not LANGUAGE_NEGATION.search(german_clause)
                and not uncertain_optional
                and (section == "required" or explicit_requirement
                     or SHARED_REQUIREMENT.search(normalized))
            ):
                minimum = next(iter(levels))
                shortfall = german_cefr in CEFR_LEVELS and CEFR_LEVELS.index(german_cefr) < CEFR_LEVELS.index(minimum)
                attention = shortfall
                label = f"German {minimum} required"
                if attention:
                    label += f" · Profile {german_cefr}"
            else:
                label = "German requirement to confirm"
                attention = True
            notes.append({"label": label, "evidence": statement, "attention": attention, "shortfall": shortfall})
    return notes


def match(job, settings, facts=()):
    """Return a rank and readable reasons, or None when a search filter excludes the job."""
    role = job.get("role_override") or classify(job["title"], job["type_hint"])
    if role not in settings["roles"]:
        return None

    eligible_locations = [segment for segment in LOCATION_SPLIT.split(job["location"])
                          if not NON_EUROPE_HINTS.search(fold(segment))]
    local_terms = {fold(term) for term in DEFAULT_LOCATIONS}
    locations = [term for term in settings["locations"] if includes(job["location"], term)
                 and (fold(term) not in local_terms or any(includes(segment, term) and not re.search(
                     rf"\b(?:outside|excluding|except|not in|ausserhalb)\s+{re.escape(fold(term))}\b", fold(segment),
                 ) for segment in eligible_locations))]
    european_scope = role == "internship" and settings.get("internship_region") == "europe"
    european_place = europe_location(job["location"]) if european_scope else ""
    if european_scope and not european_place and not any(fold(term) in local_terms for term in locations):
        return None
    if not european_scope and settings["locations"] and not locations:
        return None

    text = job["title"] + "\n" + job["description"]
    keywords = [term for term in settings["keywords"] if includes(text, term)]
    if settings["keywords"] and not keywords:
        return None

    reasons = [ROLE_LABELS[role]]
    score = 10
    if locations:
        reasons.append(f"Location matches {locations[0]}")
        score += 10
    elif european_place:
        reasons.append(f"European internship location: {european_place}")
        score += 10
    if keywords:
        reasons.append("Keywords found: " + ", ".join(keywords))
        score += 4 * len(keywords) + 6 * sum(includes(job["title"], term) for term in keywords)
    shared = words(text) & words(" ".join(facts))
    if shared:
        reasons.append("Also in your profile: " + ", ".join(sorted(shared)[:5]))
        score += min(len(shared), 5)
    return {"role": role, "score": score, "reasons": reasons}
