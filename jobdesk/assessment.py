"""Compare explicit posting requirements with applicant-confirmed facts and preferences."""

from datetime import date
import re

from .matching import fold, german_language_review, includes

PROFILE_FIELDS = {
    "available_from": ("Earliest start", "date"),
    "weekly_hours": ("Hours available per week", "number"),
    "available_months": ("Months available", "number"),
    "expected_graduation": ("Expected graduation", "date"),
    "work_authorization": ("Work authorization in Germany", "authorization"),
    "salary_expectation": ("Salary expectation", "text"),
}

SKILLS = {
    "Python": r"\bpython\b", "SQL": r"\bsql\b", "PyTorch": r"\bpytorch\b",
    "TensorFlow": r"\btensorflow\b", "Spark": r"\b(?:apache spark|spark|pyspark)\b",
    "Airflow": r"\bairflow\b", "Docker": r"\bdocker\b", "Kubernetes": r"\b(?:kubernetes|k8s)\b",
    "OpenShift": r"\bopenshift\b", "AWS": r"\b(?:aws|amazon web services)\b",
    "Azure": r"\bazure\b", "Terraform": r"\bterraform\b", "Linux": r"\blinux\b",
    "RAG": r"\b(?:rag|ragflow|retrieval.augmented generation)\b", "Java": r"\bjava\b",
    "JavaScript": r"\bjavascript\b", "TypeScript": r"\btypescript\b", "React": r"\breact\b",
    "C++": r"(?<!\w)c\+\+(?!\w)", "C#": r"(?<!\w)c#(?!\w)", "Excel": r"\bexcel\b",
    "Power BI": r"\bpower\s?bi\b", "Tableau": r"\btableau\b", "Databricks": r"\bdatabricks\b",
    "Git": r"\bgit\b", "CI/CD": r"\bci\s*[/–-]\s*cd\b",
}
SKILLS = {name: re.compile(pattern) for name, pattern in SKILLS.items()}
REQUIRED = re.compile(r"\b(?:required|requirements?|qualifications?|prerequisite|must|need to|what you bring|"
                      r"what you.ll need|voraussetzungen|anforderungen|das bringst du|zwingend|erforderlich)\b")
OPTIONAL = re.compile(r"\b(?:a plus|bonus|nice.to.have|preferred|ideally|desirable|optional|von vorteil|"
                      r"wuenschenswert|wunschenswert|idealerweise|bevorzugt)\b")
OTHER_HEADING = re.compile(r"^(?:your (?:tasks|responsibilities|benefits|role)|responsibilities|benefits|"
                           r"what (?:we offer|you.ll do)|(?:deine |ihre )?aufgaben|wir bieten|about us)[: ]*$")
HOURS = re.compile(r"\b(?:(?P<minimum>at least|min(?:imum|destens)\.?|mind\.?)\s*|"
                   r"(?P<maximum>up to|max(?:imum|imal)?\.?|bis zu)\s*)?"
                   r"(?<![\d.,])(?P<value>\d{1,2})(?:\s*(?:[–-]|bis|to)\s*\d{1,2})?\s*"
                   r"(?:weekly\s+hours?|hours?\s*(?:(?:per|a|/)\s*week|weekly)|(?:wochen)?stunden\s*(?:(?:pro|je|/)\s*woche)?|h\s*/\s*(?:week|woche))\b")
WEEK_HOURS = re.compile(r"\b(?:weekly hours|per week|a week|weekly|woche|wochenstunden|/\s*week)\b")
MONTH_WORDS = dict(zip(
    "one two three four five six seven eight nine ten eleven twelve".split(), range(1, 13),
)) | dict(zip("ein zwei drei vier funf sechs sieben acht neun zehn elf zwolf".split(), range(1, 13)))
DURATION = re.compile(r"\b(?:at least|min(?:imum|destens)\.?|mind\.?)\s*(\d{1,2}|"
                      + "|".join(MONTH_WORDS) + r")\s*(?:months?|monat(?:e|en)?)\b")
START = re.compile(r"\b(?:start(?:\s+date)?|beginn|eintritt(?:sdatum)?)\s*(?::|on|am|by|zum)?\s*"
                   r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b")
WORK_AUTH = re.compile(r"\b(?:work authori[sz]ation|right to work|work permit|arbeitserlaubnis|arbeitsberechtigung)\b")
CLAUSE_BOUNDARY = re.compile(r"\n+|;\s*|(?<=[.!?])\s+(?=[A-ZÄÖÜ])")
NON_BINDING = re.compile(r"\b(?:no (?:minimum|requirement|need)|not\s+(?:\w+\s+){0,2}(?:required|necessary|mandatory)|"
                         r"if|unless|depending on|alternatively|for some|or\s+\d+\s+months?|falls|soweit|sofern|"
                         r"nicht (?:erforderlich|notwendig))\b")
NEGATED_EXPERIENCE = re.compile(r"\b(?:no\b.{0,45}\b(?:experience|knowledge)|never|haven.t|have not|"
                                r"keine?\b.{0,45}\b(?:erfahrung|kenntnisse)|noch nie)\b")
SKILL_EXCLUDED = re.compile(r"\b(?:not (?:used|needed|required)|no (?:requirement|need)|don.t use|do not use|"
                            r"will not use|nicht (?:eingesetzt|benotigt|erforderlich))\b")


def profile_fields(previous, submitted):
    """Validate explicit values while preserving fields omitted by older clients."""
    result = {}
    for key, (label, kind) in PROFILE_FIELDS.items():
        value = submitted.get(key, previous.get(key, "")).strip()
        if value and kind == "date":
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise ValueError(f"Choose a valid date for {label.lower()}.") from None
        elif value and kind == "number":
            maximum = 40 if key == "weekly_hours" else 120
            if not value.isascii() or not value.isdigit() or len(value) > 3 or not 1 <= int(value) <= maximum:
                raise ValueError(f"Enter a whole number from 1 to {maximum} for {label.lower()}.")
        elif value and kind == "authorization" and value not in {"yes", "no"}:
            raise ValueError("Choose a listed work authorization answer.")
        elif len(value) > 100:
            raise ValueError(f"Use up to 100 characters for {label.lower()}.")
        result[key] = value
    return result


def _listing_statements(description):
    section = ""
    for part in CLAUSE_BOUNDARY.split(description):
        statement = part.strip().lstrip("•*- ").strip()
        if not statement:
            continue
        normalized = fold(statement)
        if OTHER_HEADING.fullmatch(normalized):
            section = ""
        elif (len(normalized) <= 45 and OPTIONAL.search(normalized)
              and (normalized.endswith(":") or normalized in {"nice to have", "preferred qualifications", "optional"})):
            section = "optional"
        elif REQUIRED.fullmatch(normalized.rstrip(":")):
            section = "required"
        yield statement, normalized, section


def _date(value):
    if not value:
        return None
    try:
        if "." in value:
            day, month, year = map(int, value.split("."))
            return date(year, month, day)
        return date.fromisoformat(value)
    except ValueError:
        return None


def assess(job, profile, locations=()):
    requirements = {}
    supported_skills = set()
    fields = profile.get("search_preferences", {})
    verified_facts = [(fact, fold(fact)) for fact in profile.get("facts", ())]
    skill_facts = {skill: next((fact for fact, clean in verified_facts
                              if not NEGATED_EXPERIENCE.search(clean) and pattern.search(clean)), "")
                   for skill, pattern in SKILLS.items()}
    priority = {"optional": 0, "information": 1, "match": 2, "confirm": 3, "conflict": 4}

    def record(kind, label, status, quote, evidence="", *, hard=False):
        row = {"label": label, "status": status, "quote": quote, "evidence": evidence, "hard": hard}
        previous = requirements.get(kind)
        if previous is None or priority[status] > priority[previous["status"]]:
            requirements[kind] = row

    location = job.get("location", "")
    if location:
        fits = next((candidate for candidate in locations if includes(location, candidate)), "")
        record("location", "Location", "match" if fits else "information", location,
               f"Saved search includes {fits}." if fits else "Check on-site and hybrid expectations on the employer page.")
    else:
        record("location", "Location", "confirm", "", "The posting has no location field.")

    description = job.get("description", "")
    for note in german_language_review(description, profile.get("german_cefr", "")):
        level_known = bool(profile.get("german_cefr"))
        minimum = " required" in note["label"]
        status = "conflict" if note["shortfall"] else "match" if minimum and level_known else (
            "optional" if "optional" in note["label"] else "confirm"
        )
        record(("german", note["label"]), note["label"], status, note["evidence"],
               f"Saved German level is {profile['german_cefr']}." if level_known else "German level is unspecified.",
               hard=note["shortfall"])

    for statement, normalized, section in _listing_statements(description):
        optional = section == "optional" or bool(OPTIONAL.search(normalized))
        binding_clause = not optional and not NON_BINDING.search(normalized)
        required = binding_clause and (section == "required" or bool(REQUIRED.search(normalized)))
        skills = [name for name, pattern in SKILLS.items() if pattern.search(normalized)]
        if skills and not SKILL_EXCLUDED.search(normalized):
            supported = [name for name in skills if skill_facts[name]]
            supported_skills.update(supported)
            positions = sorted(SKILLS[name].search(normalized).span() for name in skills)
            connectors = [normalized[left[1]:right[0]].strip() for left, right in zip(positions, positions[1:])]
            plain_alternative = bool(connectors and re.fullmatch(r",?\s*(?:or|oder|/)", connectors[-1])
                                     and all(connector == "," for connector in connectors[:-1]))
            sufficient = len(supported) == len(skills) or (plain_alternative and bool(supported))
            status = "match" if sufficient else "optional" if optional else "confirm"
            evidence = " ".join(dict.fromkeys(skill_facts[name] for name in supported))
            if not evidence:
                evidence = "No saved fact establishes this experience."
            elif not sufficient:
                evidence += " Other listed skills still need confirming."
            record(("skill", tuple(skills)), " / ".join(skills), status, statement, evidence)
        weekly = HOURS.search(normalized)
        if weekly and WEEK_HOURS.search(normalized):
            available = fields.get("weekly_hours", "")
            minimum = int(weekly["value"])
            binding = binding_clause and not weekly["maximum"] and (
                weekly["minimum"] or required or bool(re.search(r"[–-]|\b(?:to|bis)\b", weekly[0]))
            )
            if 1 <= minimum <= 60:
                insufficient = bool(binding and available and int(available) < minimum)
                status = "conflict" if insufficient else "match" if binding and available else "confirm"
                record("hours", "Weekly hours", status, statement,
                       f"Saved availability is up to {available} hours per week." if available else "Confirm your weekly availability.",
                       hard=insufficient)
        months = DURATION.search(normalized)
        if months:
            available = fields.get("available_months", "")
            minimum = int(months[1]) if months[1].isdigit() else MONTH_WORDS[months[1]]
            insufficient = bool(binding_clause and available and int(available) < minimum)
            status = "conflict" if insufficient else "match" if binding_clause and available else "confirm"
            record("months", "Minimum duration", status,
                   statement, f"Saved availability is {available} months." if available else "Confirm how many months you can commit.",
                   hard=insufficient)
        start = START.search(normalized)
        if start and (target := _date(start[1])):
            available = _date(fields.get("available_from", ""))
            # A date in the listing may be negotiable unless the requirement says otherwise.
            late = available is not None and available > target
            conflict = bool(late and required)
            record("start", "Start date", "conflict" if conflict else "match" if available and not late else "confirm",
                   statement, f"Saved earliest start is {available.isoformat()}." if available else "Confirm your earliest start.",
                   hard=conflict)
        if WORK_AUTH.search(normalized):
            authorization = fields.get("work_authorization", "")
            conflict = required and authorization == "no"
            record("authorization", "Work authorization", "conflict" if conflict else "match" if authorization == "yes" else "confirm",
                   statement, f"Your saved work authorization answer is {authorization}." if authorization else
                   "Check your answer for this employer’s form.", hard=conflict)

    if not description.strip() or job.get("source_unconfirmed") or not job.get("available", True):
        record("source", "Posting needs confirmation", "confirm", "", "Open the original posting to check the current requirements.")
    evidence_rows = sorted(requirements.values(), key=lambda item: -priority[item["status"]])
    hard_count = sum(row["hard"] for row in evidence_rows)
    confirmed = sum(row["status"] == "match" for row in evidence_rows)
    score = len(supported_skills) * 3 + min(confirmed, 4) - hard_count * 15
    return {"requirements": evidence_rows, "score": score, "blocked": bool(hard_count),
            "supported_skills": sorted(supported_skills),
            "strong": bool(supported_skills and not hard_count and "source" not in requirements)}


def rank_assessed(jobs, profile, locations=()):
    enriched = (job | {"assessment": assess(job, profile, locations)} for job in jobs)
    return sorted(enriched, key=lambda job: (job["assessment"]["blocked"], not job["assessment"]["strong"],
                                            -job["assessment"]["score"]))
