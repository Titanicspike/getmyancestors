"""Draft edits to the FamilySearch tree, waiting for the user's review

A proposal adds or changes one name, fact, source or memory (a photo, document,
recording or story) of one person. The MCP server writes proposals, review.py
shows them and submits the ones the user approves.
Nothing in this module talks to FamilySearch: it works on person records that
the caller has already fetched, so the MCP server can use it without gaining
any way to change the tree.

Each proposal is its own JSON file. The MCP server only ever creates files and
review.py only ever updates them, so the two processes never compete for one.
"""

import copy
import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import quote, unquote

from classes.constants import FACT_EVEN, FACT_TAGS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDER = os.path.join(ROOT, "output", "proposals")

GEDCOMX = "http://gedcomx.org/"
EVENT_QUALIFIER = "http://familysearch.org/v1/Event"
NAME_ORDER = "http://familysearch.org/v1/"

# these belong to a couple, not to a person
COUPLE_FACTS = {"Marriage", "Divorce", "Annulment", "CommonLawMarriage"}
FACTS = {
    uri.rsplit("/", 1)[-1]: uri
    for uri in list(FACT_TAGS) + list(FACT_EVEN)
    if uri.rsplit("/", 1)[-1] not in COUPLE_FACTS
}
# a person has one of each: a second one is a change, not an addition
SINGLE_FACTS = {"Birth", "Christening", "Death", "Burial"}
# a source is tagged with these by type, and with any other entry by its ID
TYPE_TAGS = ("Name", "Gender", "Birth", "Christening", "Death", "Burial")
# recording one of these makes a living person's private record public
DEATH_FACTS = {"Death", "Burial", "Cremation"}
NAME_TYPES = ("BirthName", "AlsoKnownAs", "MarriedName", "Nickname")
# languages whose names are written surname first
SURNAME_FIRST = ("zh", "ja", "ko", "vi")

# what the user can edit for each kind of proposal
FIELDS = {
    "fact": ("date", "place", "value"),
    "name": ("given", "surname"),
    "source": ("title", "url", "citation", "notes"),
    "memory": ("title", "description"),
}
FACT_FIELDS, NAME_FIELDS = FIELDS["fact"], FIELDS["name"]
# kinds that are kept outside the person's own record
ATTACHMENTS = ("source", "memory")
MEMORY_TYPES = ("Photo", "Document", "Story", "Obituary")
# the web page of a memory, which is also what its source links to
ARTIFACT = "https://www.familysearch.org/photos/artifacts/%s"
MAX_FILE = 15 * 1024 * 1024
MAX_LENGTH = 2000
MAX_ENTRY_LENGTH = 10000  # for the text of an existing source or memory


class ProposalError(Exception):
    """the proposed change cannot be made, with a reason fit for the user"""


# --------------------------------------------------------------------------- #
# reading a FamilySearch record
# --------------------------------------------------------------------------- #


def type_label(uri):
    """'http://gedcomx.org/Birth' -> 'Birth', 'data:,Eagle%20Scout' -> 'Eagle Scout'"""
    uri = uri or ""
    if uri.startswith("data:,"):
        return unquote(uri[6:])
    return uri.rsplit("/", 1)[-1]


def conclusion(person, cid):
    """the name or fact with this ID, or None"""
    for item in person.get("names", []) + person.get("facts", []):
        if cid and item.get("id") == cid:
            return item
    return None


def conclusion_ids(person):
    return {c.get("id") for c in person.get("names", []) + person.get("facts", [])}


def _part(form, kind):
    return " ".join(
        p.get("value", "")
        for p in form.get("parts", [])
        if type_label(p.get("type")) == kind
    )


def form_label(form):
    return form.get("fullText") or " ".join(
        p.get("value", "") for p in form.get("parts", [])
    )


def person_name(person):
    names = person.get("names") or []
    chosen = next((n for n in names if n.get("preferred")), names[0] if names else {})
    forms = chosen.get("nameForms") or [{}]
    return form_label(forms[0]) or person.get("id")


def fields_of(item, form=0):
    """the editable text of a fact, or of one written form of a name"""
    if "nameForms" in item:
        forms = item["nameForms"]
        if form >= len(forms):
            return None
        return {"given": _part(forms[form], "Given"), "surname": _part(forms[form], "Surname")}
    return {
        "date": item.get("date", {}).get("original") or "",
        "place": item.get("place", {}).get("original") or "",
        "value": item.get("value") or "",
    }


def taggable(person):
    """[{key, label}] for each detail of the person that a source can support

    The key is what FamilySearch tags it by: one of TYPE_TAGS for the main name,
    the gender and the vital facts, and the ID for other names and facts.
    """
    names = person.get("names") or []
    main = next((n for n in names if n.get("preferred")), names[0] if names else None)
    found = {}
    for item in names:
        key = "Name" if item is main else item.get("id")
        kind = "Name" if item is main else type_label(item.get("type")) or "Other name"
        forms = " / ".join(form_label(f) for f in item.get("nameForms", []))
        found.setdefault(key, "%s: %s" % (kind, forms))
    if person.get("gender"):
        found["Gender"] = "Gender: %s" % type_label(person["gender"].get("type"))
    for item in person.get("facts", []):
        kind = type_label(item.get("type"))
        if kind == "LifeSketch":
            continue
        text = ", ".join(v for v in fields_of(item).values() if v)
        key = kind if kind in SINGLE_FACTS else item.get("id")
        found.setdefault(key, "%s: %s" % (kind, text) if text else kind)
    return [{"key": key, "label": label} for key, label in found.items() if key]


def tag_keys_of(person, cid):
    """the keys a source may be tagged with to support this name or fact"""
    item = conclusion(person, cid) or {}
    kind, keys = type_label(item.get("type")), {cid}
    if "nameForms" in item:
        names = person["names"]
        if item is next((n for n in names if n.get("preferred")), names[0]):
            keys.add("Name")
    elif kind in SINGLE_FACTS:
        keys.add(kind)
    return keys


def tag_key(tag):
    """the key, as in taggable(), of a tag on a source reference"""
    return tag.get("conclusionId") or type_label(tag.get("resource"))


def comparable(value):
    """drop what can differ between two reads of an unchanged record"""
    if isinstance(value, dict):
        return {
            k: comparable(v)
            for k, v in value.items()
            if k not in ("links", "attribution", "normalized", "description")
        }
    if isinstance(value, list):
        return [comparable(v) for v in value]
    return value


def fingerprint(person):
    """changes whenever the person's names, facts, gender or living flag do"""
    record = {
        "id": person.get("id"),
        "living": person.get("living"),
        "gender": person.get("gender", {}).get("type"),
    }
    for key in ("names", "facts"):
        record[key] = sorted(
            (comparable(c) for c in person.get(key, [])), key=lambda c: c.get("id") or ""
        )
    text = json.dumps(record, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# making and checking a proposal
# --------------------------------------------------------------------------- #


def tidy(text, limit=MAX_LENGTH):
    text = (text or "").replace("\r\n", "\n").strip()  # forms send \r\n
    if len(text) > limit:
        raise ProposalError("That text is too long (over %d characters)." % limit)
    return text


def tidy_field(proposal, text):
    return tidy(text, MAX_ENTRY_LENGTH if is_entry_edit(proposal) else MAX_LENGTH)


def is_name(proposal):
    return proposal["what"] == "name"


def is_attachment(proposal):
    return proposal["what"] in ATTACHMENTS


def is_entry_edit(proposal):
    """a change to a source or memory that is already on FamilySearch"""
    return is_attachment(proposal) and bool(proposal["target"])


def field_names(proposal):
    """what the user can edit; a source with a file links to that file"""
    if proposal["what"] == "family":  # see family.py
        return list(proposal["new"])
    linked = proposal["what"] == "source" and proposal.get("file")
    return [f for f in FIELDS[proposal["what"]] if not (linked and f == "url")]


def artifact_url(proposal):
    """the web page of the memory that this proposal uploaded, or None"""
    number = proposal.get("memory_id")
    if proposal["what"] == "memory" and proposal["target"]:
        number = proposal["target"]
    elif proposal["what"] == "memory" and proposal["status"] == "done":
        number = proposal.get("saved_as")
    return ARTIFACT % number if re.fullmatch(r"\d+", number or "") else None


def same_upload(proposal):
    """another proposal with the same file, or None

    FamilySearch refuses a second copy of a file from the same user, whoever it
    is for. One that is there already comes first, then one that may still be
    sent. A proposal that failed or was rejected without uploading is no obstacle.
    """
    digest, waiting = proposal["file"]["sha256"], None
    for other in load_all():
        if other["id"] == proposal["id"] or (other.get("file") or {}).get("sha256") != digest:
            continue
        if artifact_url(other):
            return other
        if other["status"] in ("draft", "unknown"):
            waiting = waiting or other
    return waiting


def describe_upload(other):
    """where the same file is, for a message"""
    whose = "draft %s for %s" % (other["id"], other["person"]["name"])
    if artifact_url(other):
        return "this file was already uploaded with %s: %s" % (whose, artifact_url(other))
    return "%s uploads the same file" % whose


def refuse_second_upload(proposal):
    other = same_upload(proposal)
    if not other:
        return
    if not artifact_url(other):
        advice = "The user has to submit that one first, and a source can then link to its upload"
        advice += " with memory_proposal_id."
    elif other["status"] == "done":
        advice = "A source can link to it: give that ID as memory_proposal_id instead of the file."
    else:
        advice = "A source can link to it: give that address as url instead of the file."
    text = describe_upload(other)
    raise ProposalError(
        "%s. FamilySearch refuses a second copy. %s" % (text[0].upper() + text[1:], advice)
    )


def blank(fid, what, uri, new, reason, evidence):
    """a proposal without what is read from the tree"""
    return {
        "id": "%s-%s" % (time.strftime("%Y%m%d%H%M%S"), secrets.token_hex(3)),
        "created": time.time(),
        "status": "draft",
        "person": {"id": fid, "name": fid},
        "what": what,
        "target": None,
        "type": uri,
        "form": None,
        "old": None,
        "base": None,
        "new": new,
        "reason": tidy(reason),
        "evidence": tidy(evidence),
        "message": "",
    }


def _new(
    person, what, item, uri, form, new, reason, evidence, upload=None, entry=None, tags=None
):
    """
    :param upload: (content, original path) of a file to send along
    :param entry: the source or memory to change, as it is now
    :param tags: keys of the details that a source supports
    """
    proposal = blank(person["id"], what, uri, new, reason, evidence)
    proposal.update(target=item["id"] if item else None, form=form)
    if entry:
        proposal["target"] = entry["id"]
    if what == "source":
        proposal["tags"] = tags or []
    if upload:
        data, origin = upload
        mime, extension = media_type(data)
        proposal["file"] = {
            "stored": proposal["id"] + extension,
            "name": os.path.basename(origin) or "story.txt",
            "origin": origin,
            "mime": mime,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        refuse_second_upload(proposal)
    snapshot(proposal, person, entry)
    check(proposal, person)
    if upload:
        os.makedirs(FOLDER, exist_ok=True)
        with open(_path(proposal["id"], extension), "wb") as out:
            out.write(data)
    return proposal


def fact_type(text):
    """the type URI for a fact name, with 'custom:...' for anything else"""
    text = text.strip()
    if text.lower().startswith("custom:") and text[7:].strip():
        return "data:," + quote(text[7:].strip())
    for label, uri in FACTS.items():
        if label.lower() == text.replace(" ", "").lower():
            return uri
    raise ProposalError(
        "Unknown fact type %r. Use one of %s, or 'custom:Some title'."
        % (text, ", ".join(sorted(FACTS)))
    )


def propose_fact(person, fact_id, kind, date, place, value, reason, evidence):
    """draft a new fact, or a change to one; None keeps a field as it is"""
    item = None
    if fact_id:
        item = conclusion(person, fact_id)
        if item is None or "nameForms" in item:
            raise ProposalError("%s has no fact with ID %s." % (person["id"], fact_id))
        uri = item.get("type")
        if type_label(uri) == "LifeSketch":
            raise ProposalError("Life sketches have to be edited on FamilySearch.")
    else:
        uri = fact_type(kind)
    new = fields_of(item) if item else dict.fromkeys(FACT_FIELDS, "")
    for key, text in (("date", date), ("place", place), ("value", value)):
        if text is not None:
            new[key] = tidy(text)
    return _new(person, "fact", item, uri, None, new, reason, evidence)


def propose_name(person, name_id, kind, language, given, surname, reason, evidence):
    """draft a new name, or a change to one written form of an existing name"""
    language = language.strip()
    if name_id:
        item = conclusion(person, name_id)
        if item is None or "nameForms" not in item:
            raise ProposalError("%s has no name with ID %s." % (person["id"], name_id))
        forms = item["nameForms"]
        matches = [i for i, f in enumerate(forms) if f.get("lang") == language]
        if not language and len(forms) == 1:
            matches = [0]
        if len(matches) != 1:
            raise ProposalError(
                "Say which written form to change, by language: %s."
                % ", ".join("%s (%s)" % (f.get("lang"), form_label(f)) for f in forms)
            )
        index, uri = matches[0], item.get("type")
        new = fields_of(item, index)
    else:
        kinds = {k.lower(): k for k in NAME_TYPES}
        if kind.strip().lower() not in kinds:
            raise ProposalError("The name type must be one of %s." % ", ".join(NAME_TYPES))
        uri = GEDCOMX + kinds[kind.strip().lower()]
        item, index = None, 0
        new = dict.fromkeys(NAME_FIELDS, "")
    for key, text in (("given", given), ("surname", surname)):
        if text is not None:
            new[key] = tidy(text)
    proposal = _new(person, "name", item, uri, index, new, reason, evidence)
    if item:
        language = item["nameForms"][index].get("lang") or ""
    proposal["language"] = language or "en"
    return proposal


def _tags(person, wanted, kept=()):
    """the keys of the details to tag, in the order of the record

    :param kept: tags that the source has now, which may name a deleted detail
    """
    known = [t["key"] for t in taggable(person)]
    known += [k for k in kept if k not in known]
    lookup = {k.lower(): k for k in known}
    wanted = [w.strip().lower() for w in wanted]
    unknown = [w for w in wanted if w not in lookup]
    if unknown:
        raise ProposalError(
            "Cannot tag %s: this person has no such detail. Use one of: %s."
            % (
                ", ".join(unknown),
                "; ".join("%(key)s (%(label)s)" % t for t in taggable(person)),
            )
        )
    chosen = {lookup[w] for w in wanted}
    return [k for k in known if k in chosen]


def propose_source(
    person, title, url, citation, notes, tags, path, uploaded_by, reason, evidence
):
    """draft a new source to attach to the person

    :param tags: keys, as in taggable(), of the details that it supports
    :param path: a scan or photo of the source, which becomes a memory of the
        person that the source links to
    :param uploaded_by: ID of a submitted proposal, to link to what it uploaded
    """
    if sum(bool(v.strip()) for v in (url, path, uploaded_by)) > 1:
        raise ProposalError("Give only one of: a web address, a file, an earlier upload.")
    tags, upload = _tags(person, tags or []), None
    if uploaded_by.strip():
        earlier = load(uploaded_by.strip())
        url = artifact_url(earlier) if earlier["status"] == "done" else None
        if not url:
            raise ProposalError(
                "That draft has no upload on FamilySearch. The user has to submit it "
                "first, or give the file itself instead."
            )
    if path.strip():
        upload = read_original(path)
        if media_type(upload[0])[0] not in ("image/jpeg", "image/png", "application/pdf"):
            raise ProposalError("The file of a source must be a JPEG, PNG or PDF.")
    new = {"title": title, "url": url, "citation": citation, "notes": notes}
    new = {k: tidy(v) for k, v in new.items()}
    return _new(
        person, "source", None, "Source", None, new, reason, evidence, upload, tags=tags
    )


def attached_sources(data):
    """{reference ID: source, with its tags} from the list of a person's sources"""
    found = {s.get("id"): s for s in data.get("sourceDescriptions", [])}
    return {
        ref["id"]: {
            **found.get(ref.get("descriptionId"), {"id": ref.get("descriptionId")}),
            "reference": ref["id"],
            "tags": [tag_key(t) for t in ref.get("tags", [])],
            # as FamilySearch wrote them, to send back those that are kept
            "raw_tags": {tag_key(t): t for t in ref.get("tags", [])},
        }
        for person in data.get("persons", [])
        for ref in person.get("sources", [])
    }


def _texts(entry, key, name="value"):
    return [i.get(name) or "" for i in entry.get(key) or []]


def entry_state(what, entry):
    """what matters of a source or memory: its text, and the tags of a source"""
    parts = {"title": _texts(entry, "titles")}
    if what == "source":
        parts["url"] = [entry.get("about") or ""]
        parts["citation"] = _texts(entry, "citations")
        parts["notes"] = _texts(entry, "notes", "text")
    else:
        parts["description"] = _texts(entry, "descriptions")
    if any(len(v) > 1 for v in parts.values()):
        raise ProposalError("This has several titles or texts: edit it on FamilySearch.")
    state = {
        "fields": {k: "".join(v).replace("\r\n", "\n").strip() for k, v in parts.items()},
        "coverage": copy.deepcopy(entry.get("coverage") or []),
    }
    if what == "source":
        state["tags"] = sorted(entry["tags"])
    return state


def wanted_state(proposal):
    """entry_state() as it should be after the edit"""
    state = {**proposal["base"], "fields": proposal["new"]}
    if proposal["what"] == "source":
        state["tags"] = sorted(proposal["tags"])
    return state


def entry_body(proposal, fields, reason):
    """the request body that stores the text of an existing source or memory"""

    def listed(key, name="value"):
        return [{name: fields[key]}] if fields[key] else []

    entry = {"id": proposal["target"], "titles": listed("title")}
    if proposal["what"] == "source":
        entry["about"] = fields["url"]
        entry["citations"] = listed("citation")
        entry["notes"] = listed("notes", "text")
        entry["attribution"] = {"changeMessage": reason}
    else:
        entry["descriptions"] = listed("description")
    if proposal["base"]["coverage"]:  # its date and place, which are not edited here
        entry["coverage"] = proposal["base"]["coverage"]
    return {"sourceDescriptions": [entry]}


def propose_source_edit(
    person, entry, title, url, citation, notes, tags, reason, evidence
):
    """draft a change to an attached source; None keeps a part as it is

    :param entry: the source, from attached_sources()
    :param tags: keys of all the details that it supports from then on
    """
    new = entry_state("source", entry)["fields"]
    given = {"title": title, "url": url, "citation": citation, "notes": notes}
    for key, text in given.items():
        if text is not None:
            new[key] = tidy(text, MAX_ENTRY_LENGTH)
    tags = list(entry["tags"]) if tags is None else _tags(person, tags, entry["tags"])
    return _new(
        person, "source", None, "Source", None, new, reason, evidence, entry=entry, tags=tags
    )


def propose_memory_edit(person, entry, title, description, reason, evidence):
    """draft a change to the title or description of a memory"""
    new = entry_state("memory", entry)["fields"]
    for key, text in (("title", title), ("description", description)):
        if text is not None:
            new[key] = tidy(text, MAX_ENTRY_LENGTH)
    return _new(person, "memory", None, "Memory", None, new, reason, evidence, entry=entry)


def media_type(data):
    """(MIME type, extension) from the content, whatever the file is called"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"%PDF-"):
        return "application/pdf", ".pdf"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg", ".mp3"
    try:
        if "\0" not in data.decode("utf-8"):
            return "text/plain", ".txt"
    except UnicodeDecodeError:
        pass
    raise ProposalError("Only JPEG, PNG, PDF, MP3 and plain text files can be added.")


def read_original(path):
    """(content, full path) of a file that is to be uploaded"""
    origin = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    try:
        if os.path.getsize(origin) > MAX_FILE:
            raise ProposalError("That file is over 15 MB.")
        with open(origin, "rb") as handle:
            return handle.read(MAX_FILE + 1), origin
    except OSError as exc:
        raise ProposalError("Cannot read %s." % origin) from exc


def propose_memory(person, path, story, title, description, kind, reason, evidence):
    """draft a photo, document, recording or story, from a file or from text

    The file is copied now: the user reviews that copy, and it is what gets
    sent, even if the original is edited or replaced in the meantime.
    """
    if bool(path.strip()) == bool(story.strip()):
        raise ProposalError("Give either a file or the text of a story.")
    if story.strip():
        data, origin = story.strip().encode("utf-8"), ""
    else:
        data, origin = read_original(path)
    if not data or len(data) > MAX_FILE:
        raise ProposalError("That file is empty or over 15 MB.")
    mime = media_type(data)[0]
    if kind.strip():
        kinds = {k.lower(): k for k in MEMORY_TYPES}
        if kind.strip().lower() not in kinds:
            raise ProposalError("The type must be one of %s." % ", ".join(MEMORY_TYPES))
        kind = kinds[kind.strip().lower()]
    else:
        kind = {"image": "Photo", "application": "Document"}.get(mime.split("/")[0], "Story")
    new = {"title": tidy(title), "description": tidy(description)}
    return _new(
        person, "memory", None, kind, None, new, reason, evidence, (data, origin)
    )


def read_file(proposal):
    """the stored copy, or ProposalError if it is not what was drafted"""
    info = proposal.get("file")
    if not info:
        raise ProposalError("This draft has no file.")
    extension = os.path.splitext(info["stored"])[1]
    try:
        with open(_path(proposal["id"], extension), "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise ProposalError("The stored copy of the file is missing.") from exc
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        raise ProposalError("The stored copy of the file has changed since the draft.")
    return data


def _read_only(what, entry):
    """whether FamilySearch keeps this user from changing the text"""
    if what == "source":
        return entry.get("resourceType") == "FSREADONLY"
    return any(a.get("editable") is False for a in entry.get("artifactMetadata", []))


def snapshot(proposal, person, entry=None):
    """record what the tree says now, which is what the user will compare with

    :param entry: the source or memory that the proposal changes, if it does
    """
    editing = is_entry_edit(proposal)
    item = entry if editing else conclusion(person, proposal["target"])
    if proposal["target"] and item is None:
        raise ProposalError("The entry this edit was meant to change no longer exists.")
    if editing:
        proposal["base"] = entry_state(proposal["what"], entry)
        proposal["old"] = dict(proposal["base"]["fields"])
        proposal["read_only"] = _read_only(proposal["what"], entry)
        proposal["reference"] = entry.get("reference")
        proposal["raw_tags"] = copy.deepcopy(entry.get("raw_tags", {}))
    else:
        old = fields_of(item, proposal["form"] or 0) if item else None
        if item and old is None:
            raise ProposalError("The written form this edit was meant to change is gone.")
        proposal["old"] = old
        proposal["base"] = copy.deepcopy(item)
    proposal["person"].update(name=person_name(person), living=person.get("living"))
    proposal["fingerprint"] = fingerprint(person)
    if proposal["what"] == "source":
        proposal["taggable"] = taggable(person)
        known = {t["key"] for t in proposal["taggable"]}
        for key in (entry or {}).get("tags", []):
            if key not in known:
                label = "%s (not among this person's details now)" % key
                proposal["taggable"].append({"key": key, "label": label})
                known.add(key)
        proposal["tags"] = [k for k in proposal.get("tags", []) if k in known]


def check(proposal, person):
    """raise ProposalError unless the proposal makes sense for this record"""
    new, label = proposal["new"], type_label(proposal["type"])
    if is_attachment(proposal):
        if not new["title"]:
            raise ProposalError("A title is required.")
        changed = new != proposal["old"]
        if proposal.get("read_only") and changed:
            also = ", only what it is tagged with" if proposal["what"] == "source" else ""
            raise ProposalError(
                "FamilySearch does not let this %s be edited%s." % (proposal["what"], also)
            )
        if changed and new.get("url") and not re.match(r"https?://[^\s/]", new["url"]):
            raise ProposalError("The web address must start with http:// or https://.")
        if changed and proposal["what"] == "source" and not (
            new["url"] or new["citation"] or proposal.get("file")
        ):
            raise ProposalError("A source needs a web address, a citation or a file.")
    if not any(new.values()):
        raise ProposalError("The new entry is empty. Deleting is not supported here.")
    if is_entry_edit(proposal):
        same = wanted_state(proposal) == proposal["base"]
    else:
        same = new == proposal["old"]
    if same:
        raise ProposalError("The new values are the same as the current ones.")
    if not proposal["reason"]:
        raise ProposalError("A reason is required.")
    if proposal["what"] == "fact":
        if label in DEATH_FACTS and person.get("living") is not False:
            raise ProposalError(
                "This person is marked as living. Recording a death would make the "
                "private record public, so it has to be done on FamilySearch."
            )
        existing = {type_label(f.get("type")) for f in person.get("facts", [])}
        if not proposal["target"] and label in SINGLE_FACTS & existing:
            raise ProposalError("%s is already recorded: change it instead." % label)


# --------------------------------------------------------------------------- #
# what would be sent
# --------------------------------------------------------------------------- #


def rename(form, new):
    """a written form with another given name and surname, other parts kept"""
    form = copy.deepcopy(form)
    order = [type_label(i.get("order")) for i in form.get("nameFormInfo", [])]
    lang = (form.get("lang") or "").lower()
    surname_first = "Sinotypic" in order or (
        not order and lang.split("-")[0] in SURNAME_FIRST
    )
    sequence = ("surname", "given") if surname_first else ("given", "surname")
    core = [
        {"type": GEDCOMX + key.capitalize(), "value": new[key]}
        for key in sequence
        if new[key]
    ]
    others = {"Prefix": [], "Suffix": []}
    for part in form.get("parts", []):
        others.get(type_label(part.get("type")), []).append(part)
    form["parts"] = others["Prefix"] + core + others["Suffix"]
    # Chinese and Japanese script is written without a space between the parts
    joined = "".join(p["value"] for p in core)
    space = "" if re.fullmatch(r"[぀-ヿ㐀-鿿\U00020000-\U000323af]+", joined) else " "
    text = [p["value"] for p in others["Prefix"]] + [space.join(p["value"] for p in core)]
    form["fullText"] = " ".join(text + [p["value"] for p in others["Suffix"]])
    return form


def new_form(lang, new):
    """the written form of a new name, in the order its language uses"""
    first = lang.lower().split("-")[0] in SURNAME_FIRST
    order = NAME_ORDER + ("Sinotypic" if first else "Eurotypic")
    return rename({"lang": lang, "nameFormInfo": [{"order": order}]}, new)


def sendable(item):
    """an existing conclusion without what FamilySearch fills in by itself"""
    item = copy.deepcopy(item)
    for key in ("links", "attribution"):
        item.pop(key, None)
    # refers to another part of the answer it came in
    item.get("place", {}).pop("description", None)
    return item


def body(proposal, item, reason):
    """the request body that stores one name or fact"""
    item["attribution"] = {"changeMessage": reason}
    key = "names" if is_name(proposal) else "facts"
    return {"persons": [{"id": proposal["person"]["id"], key: [item]}]}


def edited(proposal):
    """the conclusion as it should be after the edit"""
    new = proposal["new"]
    item = sendable(proposal["base"]) if proposal["base"] else {"type": proposal["type"]}
    if is_name(proposal):
        if proposal["base"]:
            forms = item["nameForms"]
            forms[proposal["form"]] = rename(forms[proposal["form"]], new)
            return item
        item.update(preferred=False, nameForms=[new_form(proposal["language"], new)])
        return item
    old = proposal["old"] or {}
    for key in ("date", "place"):
        # an untouched date keeps its formal value; a new one has none yet
        if new[key] != old.get(key, ""):
            item.pop(key, None)
            if new[key]:
                item[key] = {"original": new[key]}
    item.pop("value", None)
    if new["value"]:
        item["value"] = new["value"]
    if not proposal["base"] and proposal["type"].startswith("data:,"):
        event = "true" if new["date"] or new["place"] else "false"
        item["qualifiers"] = [{"name": EVENT_QUALIFIER, "value": event}]
    return item


def original(proposal):
    """the conclusion as it was before the edit"""
    return sendable(proposal["base"])


def upload_details(proposal):
    """what describes the uploaded file on FamilySearch"""
    new, source = proposal["new"], proposal["what"] == "source"
    details = {
        "title": new["title"],
        # sent in the address, which must not get too long
        "description": new["citation"][:500] if source else new["description"],
        "filename": proposal["file"]["name"],
        "type": "Document" if source else proposal["type"],
    }
    return {k: v for k, v in details.items() if v}


def source_url(proposal):
    """what the source links to: its own upload, or the address given"""
    return artifact_url(proposal) or proposal["new"]["url"]


def source_body(proposal):
    """the request body that creates the source itself"""
    new = proposal["new"]
    source = {
        "titles": [{"value": new["title"]}],
        "attribution": {"changeMessage": proposal["reason"]},
    }
    if source_url(proposal):
        source["about"] = source_url(proposal)
    if new["citation"]:
        source["citations"] = [{"value": new["citation"]}]
    if new["notes"]:
        source["notes"] = [{"text": new["notes"]}]
    return {"sourceDescriptions": [source]}


def source_reference_body(proposal, address, tags, reason):
    """the request body that attaches the source to the person, or retags it

    The list of tags is always complete: FamilySearch does not say if it
    replaces the previous one or adds to it, and this is safe in both cases.
    """
    raw = proposal.get("raw_tags", {})
    reference = {"description": address, "attribution": {"changeMessage": reason}}
    if proposal["target"]:
        reference["id"] = proposal["reference"]
    if tags or proposal["target"]:
        reference["tags"] = [
            raw.get(key)
            or ({"resource": GEDCOMX + key} if key in TYPE_TAGS else {"conclusionId": key})
            for key in tags
        ]
    return {"persons": [{"id": proposal["person"]["id"], "sources": [reference]}]}


def tag_labels(proposal, keys):
    labels = {t["key"]: t["label"] for t in proposal.get("taggable", [])}
    return [labels.get(key, key) for key in keys]


def find_saved(proposal, person, ids_before=()):
    """the ID under which the proposed values are now in the record, or None

    :param ids_before: conclusion IDs that were there before the edit, so that
        an older identical entry is not mistaken for the new one
    """
    key, form = ("names" if is_name(proposal) else "facts"), proposal["form"] or 0
    for item in person.get(key, []):
        ours = item.get("id") == proposal["target"] or item.get("id") not in ids_before
        same_type = type_label(item.get("type")) == type_label(proposal["type"])
        if ours and same_type and fields_of(item, form) == proposal["new"]:
            return item.get("id")
    return None


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #


def revision(proposal):
    """identifies exactly what the user was looking at"""
    shown = {k: v for k, v in proposal.items() if k != "message"}
    text = json.dumps(shown, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _path(pid, extension=".json"):
    if not re.fullmatch(r"\d{14}-[0-9a-f]{6}", pid or ""):
        raise ProposalError("No such proposal.")
    return os.path.join(FOLDER, pid + extension)


def save(proposal):
    """write the proposal in one step, so a reader never sees half of it"""
    path = _path(proposal["id"])
    os.makedirs(FOLDER, exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as out:
        json.dump(proposal, out, ensure_ascii=False, indent=1)
    for attempt in range(10):
        try:
            os.replace(path + ".tmp", path)
            return
        except PermissionError:  # Windows: the other process is reading it
            if attempt == 9:
                raise
            time.sleep(0.05)


def load(pid):
    try:
        with open(_path(pid), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise ProposalError("No such proposal.") from exc


def load_all():
    """every readable proposal, newest first"""
    try:
        files = sorted(os.listdir(FOLDER), reverse=True)
    except OSError:
        return []
    found = []
    for name in files:
        if name.endswith(".json"):
            try:
                found.append(load(name[:-5]))
            except ProposalError:
                continue
    return found
