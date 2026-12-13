"""Read labeled upload controls from bounded public application HTML."""

from collections import defaultdict
from dataclasses import dataclass, field
from html.parser import HTMLParser
import re

from .matching import fold

MAX_HTML_CHARS = 512 * 1024
MAX_ELEMENTS = 16_000
MAX_DEPTH = 64
MAX_LABEL_CHARS = 300
MAX_LABEL_LINKS = 8
MAX_HEADING_CHARS = 1_000
MAX_UPLOADS = 40

VOID_TAGS = frozenset("area base br col embed hr img input link meta param source track wbr".split())
INERT_TAGS = {"script", "style", "template", "noscript", "svg"}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)", re.I)
HIDDEN_CLASSES = {"hidden", "sr-only", "visually-hidden", "d-none"}
APPLICATION_HOOKS = {"apply", "apply-form", "application-form", "job-application", "job-application-form"}
APPLICATION_HEADINGS = {
    "apply for this job", "apply for this role", "apply for this position", "job application",
    "your application", "auf diese stelle bewerben", "deine bewerbung", "ihre bewerbung",
}

OPTIONAL = r"(?:optional|freiwillig|not required|not mandatory|nicht erforderlich|kein pflichtfeld|if available|if applicable|falls vorhanden|gegebenenfalls|ggf\.?)"
REQUIRED = r"(?:required|mandatory|pflicht(?:feld|angabe)?|erforderlich|verpflichtend|obligatorisch)"
PICKER_TEXT = re.compile(
    r"(?:choose|select|add|upload|browse for) (?:a |your )?(?:file|pdf|document)s?"
    r"(?: or (?:drop|drag(?: and drop)?)(?: (?:it|them|a file|files))? here)?[.!]?"
    r"|(?:file|document) (?:uploads?|picker)[.!]?"
    r"|datei(?:en)? (?:auswahlen|hinzufugen|hochladen)[.!]?"
)
FORMAT_HINT = r"(?:\.?(?:pdf|docx?|odt|rtf|txt|jpe?g|png|zip)\b|(?:max(?:imum)?\.?|up to|bis zu)\s+\d)[^()[\]]*"
FORMAT_SUFFIX = rf"(?:\(\s*{FORMAT_HINT}\)|\[\s*{FORMAT_HINT}\]|{FORMAT_HINT})"


def _marker_patterns(words):
    marker = rf"(?:\(\s*{words}\s*\)|\[\s*{words}\s*\])"
    return (
        re.compile(rf"(?:\s*{marker}|(?:^|\s|[:–—-])\s*(?:(?:is|ist)\s+)?{words})[.!]?$", re.I),
        re.compile(rf"^(?:{marker}|{words}\b)\s*(?:[:–—-]\s*|\s+|$)", re.I),
        re.compile(rf"\s*{marker}(?=\s*(?:[,–—-]\s*)?{FORMAT_SUFFIX}\s*$)", re.I),
    )


LABEL_MARKERS = {
    "optional": _marker_patterns(OPTIONAL),
    "required": (*_marker_patterns(REQUIRED), re.compile(r"(?<!\*)\*\s*$")),
}
CONFLICTING_MARKERS = re.compile(
    rf"\b(?:{REQUIRED}\s*(?:[/,&]|or|oder|and|und)\s*{OPTIONAL}"
    rf"|{OPTIONAL}\s*(?:[/,&]|or|oder|and|und)\s*{REQUIRED})\b", re.I,
)
DOCUMENT_KINDS = {
    "cv": r"\b(?:c\.?\s*v|resume|curriculum vitae|lebenslauf|lebenslaufe)\b",
    "cover_letter": r"\b(?:cover(?:ing)? letters?|letters? of (?:motivation|application)|(?:bewerbungs|motivations)?anschreiben|bewerbungs(?:schreiben|brief))\b",
    "transcript": r"\b(?:transcripts?(?: of records)?|notenspiegel|notenubersicht(?:en)?|notenauszuge?|leistungs(?:ubersicht(?:en)?|nachweise?))\b",
    "employment_reference": r"\b(?:(?:(?:employment|work|job|professional) )?references?|reference letters?|letters? of (?:reference|recommendation)|arbeitszeugnis(?:se)?|referenz(?:en|schreiben)?|empfehlungsschreiben)\b",
    "certificates": r"\b(?:certificates?|zertifikate?|(?:schul|abschluss)?zeugnis(?:se)?|abschlussurkunden?)\b",
    "enrollment": r"\b(?:proof of (?:university )?enrol{1,2}ment|enrol{1,2}ment (?:certificates?|confirmation|verification)|(?:immatrikulations|studien)bescheinigung(?:en)?)\b",
}
DOCUMENT_KINDS = {kind: re.compile(pattern) for kind, pattern in DOCUMENT_KINDS.items()}


@dataclass(eq=False, slots=True)
class _Element:
    tag: str
    attrs: dict
    parent: "_Element | None"
    hidden: bool
    parts: list = field(default_factory=list)
    closed: bool = False

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    def text(self, limit=MAX_LABEL_CHARS):
        parts = []
        remaining = 2 * limit
        for part in self._text_parts():
            remaining -= len(part)
            if remaining < 0:
                return ""
            parts.append(part)
        text = " ".join("".join(parts).split())
        return text if len(text) <= limit else ""

    def _text_parts(self):
        if self.hidden:
            return
        if self.tag in {"br", "div", "p"}:
            yield " "
        for part in self.parts:
            if isinstance(part, str):
                yield part
            else:
                yield from part._text_parts()
        if self.tag in {"div", "p"}:
            yield " "


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.elements = []
        self.ids = defaultdict(list)
        self.labels = defaultdict(list)

    def handle_starttag(self, tag, attrs):
        if len(self.elements) >= MAX_ELEMENTS or len(self.stack) >= MAX_DEPTH:
            raise ValueError("Application page exceeds the supported HTML structure.")
        attrs = {key: value or "" for key, value in attrs}
        parent = self.stack[-1] if self.stack else None
        hidden = bool(
            (parent and parent.hidden) or tag in INERT_TAGS or "hidden" in attrs or "inert" in attrs
            or HIDDEN_STYLE.search(attrs.get("style", ""))
        )
        node = _Element(tag, attrs, parent, hidden)
        self.elements.append(node)
        if parent:
            parent.parts.append(node)
        if attrs.get("id"):
            self.ids[attrs["id"]].append(node)
        if not hidden and tag == "label" and attrs.get("for"):
            self.labels[attrs["for"]].append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                self.stack[index].closed = True
                del self.stack[index:]
                return

    def handle_data(self, data):
        if self.stack and not self.stack[-1].hidden:
            self.stack[-1].parts.append(data)

    def id(self, identifier):
        matches = self.ids.get(identifier, [])
        return matches[0] if len(matches) == 1 else None


def _normalized_heading(text):
    return re.findall(r"[^\W_]+", fold(text))


def _form(node):
    return next((ancestor for ancestor in node.ancestors() if ancestor.tag == "form"), None)


def _has_hidden_marker(node):
    return node.hidden or any(
        item.attrs.get("aria-hidden", "").casefold() == "true"
        or HIDDEN_CLASSES.intersection(item.attrs.get("class", "").split())
        for item in (node, *node.ancestors())
    )


def _referenced_labels(page, node, form):
    labels = []
    identifiers = node.attrs.get("aria-labelledby", "").split(None, MAX_LABEL_LINKS)
    if len(identifiers) > MAX_LABEL_LINKS:
        return []
    for identifier in dict.fromkeys(identifiers):
        label = page.id(identifier)
        if label is not None and _form(label) in {None, form}:
            labels.append(label.text())
    return [text for text in labels if text]


def _has_application_markup(page, form, heading_scopes):
    labels = [form.attrs.get("aria-label", ""), *_referenced_labels(page, form, form)]
    if any(" ".join(_normalized_heading(label)) in APPLICATION_HEADINGS for label in labels):
        return True
    if form in heading_scopes or form.parent in heading_scopes:
        return True
    return any(
        node.tag in {"form", "div", "section", "article"}
        and (node.attrs.get("id", "").casefold() in APPLICATION_HOOKS
             or APPLICATION_HOOKS.intersection(node.attrs.get("class", "").casefold().split()))
        for node in (form, *form.ancestors())
    )


def _personio_group(page, control, form):
    # Personio renders a labeled documents group, with matching doc-label-*,
    # doc-input-*, and documents.* hooks for each upload category.
    key = control.attrs.get("id", "").removeprefix("doc-input-")
    if not re.fullmatch(r"[a-z0-9-]{1,80}", key) or control.attrs.get("id") != f"doc-input-{key}":
        return None
    if control.attrs.get("name") != f"documents.{key}":
        return None
    identifier = f"doc-label-{key}"
    label = page.id(identifier)
    if label is None or label.hidden:
        return None
    return next((
        node for node in control.ancestors()
        if node.attrs.get("role") == "group" and node.attrs.get("aria-labelledby") == identifier
        and "document-field-wrapper" in node.attrs.get("class", "").split()
        and node in label.ancestors() and _form(node) is form
    ), None)


def _personio_picker(node):
    return (
        isinstance(node, _Element) and not node.hidden and (
            (node.tag == "button" and node.attrs.get("type") == "button" and "disabled" not in node.attrs
             and "add-file-button" in node.attrs.get("class", "").split())
            or any(_personio_picker(part) for part in node.parts)
        )
    )


def _label_texts(page, control, form, group):
    texts = _referenced_labels(page, group, form) if group else []
    texts.extend(_referenced_labels(page, control, form))
    identifier = control.attrs.get("id", "")
    explicit_labels = page.labels.get(identifier, [])
    if page.id(identifier) is control and len(explicit_labels) <= MAX_LABEL_LINKS:
        texts.extend(
            label.text() for label in explicit_labels if label.closed and _form(label) in {None, form}
        )
    for parent in control.ancestors():
        if parent is form:
            break
        if parent.tag == "label" and parent.closed and parent.attrs.get("for", identifier) == identifier:
            texts.append(parent.text())
            break
    return [text for text in dict.fromkeys(texts) if text]


def _split_markers(text):
    if CONFLICTING_MARKERS.search(text):
        return text, {"required", "optional"}
    statuses = set()
    while text:
        match = next((
            (status, marker) for status, patterns in LABEL_MARKERS.items() for pattern in patterns
            if (marker := pattern.search(text))
        ), None)
        if match is None:
            break
        status, marker = match
        statuses.add(status)
        text = " ".join((text[:marker.start()].rstrip(), text[marker.end():].lstrip())).strip(" :–—-")
    return text, statuses


def _document_kind(label):
    label = fold(label)
    matches = [
        (kind, match.span()) for kind, pattern in DOCUMENT_KINDS.items()
        for match in pattern.finditer(label)
    ]
    # "Enrollment certificate" is a single specific category, as opposed to
    # "Enrollment certificate or degree certificate".
    kinds = {
        kind for kind, span in matches if not any(
            span != other and other[0] <= span[0] and span[1] <= other[1] for _, other in matches
        )
    }
    return next(iter(kinds)) if len(kinds) == 1 else "other"


def _upload_field(page, control, form, group):
    attrs = control.attrs
    input_type = attrs.get("type", "text").casefold()
    if input_type != "file" and not (input_type == "text" and group and _personio_picker(group)):
        return None
    if any(node.hidden or (node.tag == "fieldset" and "disabled" in node.attrs) for node in control.ancestors()):
        return None
    if "disabled" in attrs or attrs.get("aria-disabled", "").casefold() == "true":
        return None
    texts = _label_texts(page, control, form, group)
    if not texts and control.hidden:
        return None
    statuses = set()
    aria_required = attrs.get("aria-required", "").strip().casefold()
    if "required" in attrs or aria_required == "true":
        statuses.add("required")
    if aria_required == "false":
        statuses.add("optional")
    names = []
    for text in texts:
        label, evidence = _split_markers(text)
        statuses.update(evidence)
        if label and not PICKER_TEXT.fullmatch(fold(label)):
            names.append(label)
    if not names and len(attrs.get("aria-label", "")) <= MAX_LABEL_CHARS:
        fallback, evidence = _split_markers(" ".join(attrs.get("aria-label", "").split()))
        if fallback and not PICKER_TEXT.fullmatch(fold(fallback)):
            names.append(fallback)
        statuses.update(evidence)
    status = next(iter(statuses)) if len(statuses) == 1 else "unknown"
    label = " / ".join(dict.fromkeys(names))
    if not label:
        if input_type != "file" or status != "required" or _has_hidden_marker(control):
            return None
        label = "Unlabeled upload"
    if len(label) > MAX_LABEL_CHARS:
        return None
    return {"label": label, "status": status, "kind": _document_kind(label)}


def parse_upload_fields(html, title, *, allow_localized=False):
    """Find upload labels and explicit requirement evidence on this role's public form."""
    if (
        not isinstance(html, str) or len(html) > MAX_HTML_CHARS
        or not isinstance(title, str) or len(title) > MAX_HEADING_CHARS
    ):
        return []
    expected = _normalized_heading(title)
    if not expected:
        return []
    page = _Page()
    try:
        page.feed(html)
        page.close()
    except (AssertionError, ValueError):
        return []
    heading_scopes = set()
    title_matches = visible_h1 = False
    for node in page.elements:
        if not node.closed or node.hidden or node.tag not in HEADING_TAGS:
            continue
        heading = _normalized_heading(node.text(MAX_HEADING_CHARS))
        title_matches |= heading == expected
        visible_h1 |= node.tag == "h1" and bool(heading) and not _has_hidden_marker(node)
        if " ".join(heading) in APPLICATION_HEADINGS:
            scope = _form(node) or node.parent
            if scope and scope.tag in {"form", "div", "section", "article"}:
                heading_scopes.add(scope)
    if not title_matches and not (allow_localized and visible_h1):
        return []
    candidates = [
        node for node in page.elements if node.tag == "input"
        and (node.attrs.get("type", "").casefold() == "file" or node.attrs.get("id", "").startswith("doc-input-"))
    ]
    if len(candidates) > MAX_UPLOADS:
        return []
    by_form = defaultdict(list)
    personio_forms = set()
    for node in candidates:
        form_id = node.attrs.get("form")
        form = page.id(form_id) if form_id is not None else _form(node)
        if form is None or form.tag != "form" or form.hidden or not form.closed:
            continue
        group = _personio_group(page, node, form)
        if upload := _upload_field(page, node, form, group):
            by_form[form].append(upload)
            if group:
                personio_forms.add(form)
    application_forms = [
        uploads for form, uploads in by_form.items()
        if form in personio_forms or (title_matches and _has_application_markup(page, form, heading_scopes))
    ]
    if len(application_forms) != 1:
        return []
    return application_forms[0]
