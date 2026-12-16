"""Draft edits to families: people to add or delete, and the links between them

FamilySearch has two kinds of links: a couple (with events such as a marriage)
and a child with one or two parents (with a type, such as adoptive, for each
parent). A proposal of this kind keeps the links of everyone involved as they
were when it was drafted. From those, expected() works out how the main
person's links should look after the edit, which is what the review page shows
and what the result is compared with.

Like proposals.py, this module only reads: the steps() and inverse() of a
proposal are descriptions of requests, which only review.py sends.
"""

import copy
import json
import re
from urllib.parse import quote, urlencode

from classes import proposals
from classes.proposals import GEDCOMX, ProposalError, type_label

ATOM = {"Accept": "application/x-gedcomx-atom+json"}
FULL = {"Accept": "application/x-fs-v1+json"}
PERSONS = "/platform/tree/persons"
COUPLES = "/platform/tree/couple-relationships"
TRIOS = "/platform/tree/child-and-parents-relationships"
API = "https://api.familysearch.org"

LINEAGES = ("Biological", "Adoptive", "Step", "Foster", "Guardian")
EVENTS = ("Marriage", "CommonLawMarriage", "Divorce", "Annulment")
RELATIONS = ("parent", "spouse", "child")
SLOTS = ("parent1", "parent2")
SEXES = ("Male", "Female", "Unknown")
YES_NO = ("yes", "no")
MAX_CANDIDATES = 8
NEW = "new"  # stands for the person who does not exist yet

TITLES = {
    "add": "Add a new %s",
    "link": "Link an existing %s",
    "event": "%s a couple's event",
    "lineage": "Change the type of a parent",
    "replace": "Replace a person in a family link",
    "remove": "Remove a family link",
    "delete": "Delete this person",
}
# asks for an extra tick on the review page
DANGEROUS = ("replace", "remove", "delete")

LABELS = {
    "given": "Given name",
    "surname": "Surname",
    "roman_given": "Given name, romanized",
    "roman_surname": "Surname, romanized",
    "sex": "Sex",
    "living": "Living now",
    "birth_date": "Birth date",
    "birth_place": "Birth place",
    "death_date": "Death date",
    "death_place": "Death place",
    "lineage": "Type of parent",
    "other_lineage": "Type of the other parent",
    "event": "Event",
    "date": "Date",
    "place": "Place",
}
CHOICES = {
    "sex": SEXES,
    "living": YES_NO,
    "lineage": ("",) + LINEAGES,
    "other_lineage": ("",) + LINEAGES,
    "event": EVENTS,
}


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #


def ref(link, key):
    return (link.get(key) or {}).get("resourceId")


class Reader:
    """what has to be looked up in the tree

    :param get: a function (url, headers) that returns the decoded answer, None
        if there is nothing there, and raises if FamilySearch does not answer
    """

    def __init__(self, get):
        self._get = get

    def person(self, fid):
        data = self._get("%s/%s" % (PERSONS, fid), None) or {}
        person = next(iter(data.get("persons", [])), None)
        if person is None:
            raise ProposalError("%s was not found, was deleted, or is private." % fid)
        if person.get("id") != fid:
            raise ProposalError("%s was merged into %s." % (fid, person.get("id")))
        return person

    def family(self, fid):
        """(the person, their links by ID, {ID: what to show of each relative})"""
        person = self.person(fid)
        data = self._get("%s/%s/families" % (PERSONS, fid), FULL) or {}
        people = {p["id"]: info(p) for p in data.get("persons", []) if p.get("id")}
        people[fid] = info(person)
        return person, links_of(data, fid), people

    def ancestors(self, fid):
        query = urlencode({"person": fid, "generations": 8})
        data = self._get("/platform/tree/ancestry?" + query, None) or {}
        return {p.get("id") for p in data.get("persons", [])}

    def search(self, terms):
        data = self._get("/platform/tree/search?" + urlencode(terms), ATOM) or {}
        for entry in data.get("entries", []):
            persons = entry.get("content", {}).get("gedcomx", {}).get("persons", [])
            hit = next((p for p in persons if p.get("id") == entry.get("id")), None)
            if hit:
                yield hit

    def counts(self, fid):
        """(sources, memories) attached to the person; memories stop at 100"""
        base = "%s/%s" % (PERSONS, fid)
        sources = self._get(base + "/sources", None) or {}
        memories = self._get(base + "/memories?start=0&count=100", None) or {}
        return tuple(len(d.get("sourceDescriptions", [])) for d in (sources, memories))


def info(person):
    """what is shown of a person, and what the checks need"""

    def event(kind):
        for fact in person.get("facts", []):
            if type_label(fact.get("type")) == kind:
                return ", ".join(v for v in proposals.fields_of(fact).values() if v)
        display = person.get("display", {})
        parts = (display.get(kind.lower() + "Date"), display.get(kind.lower() + "Place"))
        return ", ".join(p for p in parts if p)

    names = person.get("names") or [{}]
    main = next((n for n in names if n.get("preferred")), names[0])
    return {
        "name": proposals.person_name(person),
        "parts": proposals.fields_of({"nameForms": main.get("nameForms") or [{}]}),
        "sex": type_label(person.get("gender", {}).get("type")),
        "birth": event("Birth"),
        "death": event("Death"),
        "living": person.get("living"),
    }


def _facts(facts):
    return [proposals.sendable(f) for f in facts or []]


def links_of(data, fid):
    """{link ID: link} for the couples and parent links that the person is in"""
    links = {}
    for item in data.get("relationships", []):
        if type_label(item.get("type")) == "Couple":
            links[item["id"]] = {
                "kind": "couple",
                "person1": ref(item, "person1"),
                "person2": ref(item, "person2"),
                "facts": _facts(item.get("facts")),
            }
    for item in data.get("childAndParentsRelationships", []):
        links[item["id"]] = {
            "kind": "parents",
            "child": ref(item, "child"),
            **{slot: ref(item, slot) for slot in SLOTS},
            **{slot + "Facts": _facts(item.get(slot + "Facts")) for slot in SLOTS},
        }
    return {i: link for i, link in links.items() if fid in members(link)}


def members(link):
    keys = ("person1", "person2") if link["kind"] == "couple" else ("child",) + SLOTS
    return [link[k] for k in keys if link[k]]


def slot_of(link, fid):
    """the place of a person in a link, such as parent1"""
    keys = ("person1", "person2") if link["kind"] == "couple" else SLOTS
    return next((k for k in keys if link[k] == fid), None)


def canon(links):
    """the links without IDs, formal dates and order, for comparisons"""
    plain = []
    for link in links.values():
        plain.append(
            json.dumps(
                {
                    key: sorted(
                        [type_label(f.get("type")), *proposals.fields_of(f).values()]
                        for f in value
                    )
                    if isinstance(value, list)
                    else value
                    for key, value in link.items()
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
    return sorted(plain)


def lineage_label(facts):
    kinds = [re.sub("Parent$", "", type_label(f.get("type"))) for f in facts]
    return ", ".join(kinds)


# --------------------------------------------------------------------------- #
# drafting
# --------------------------------------------------------------------------- #


def title(proposal):
    action, change = proposal["action"], proposal["change"]
    if action in ("add", "link"):
        return TITLES[action] % change["relation"]
    if action == "event":
        return TITLES[action] % ("Change" if change.get("fact") else "Add")
    return TITLES[action]


def label(proposal, key):
    """the name of a field, saying which parent a type belongs to"""
    change, parent = proposal["change"], None
    if key == "other_lineage":
        parent = change["other_parent"]
    elif key == "lineage" and change.get("relation") == "child":
        parent = proposal["person"]["id"]
    elif key == "lineage":
        parent = change.get("parent") or change.get("relative")
    if parent:
        return "%s is which kind of parent" % proposal["people"][parent]["name"]
    return LABELS[key]


def _clean(name, value, choices):
    """match a choice whatever its case, such as 'adoptive' or 'AdoptiveParent'"""
    text = re.sub("parent$", "", (value or "").strip().lower()).replace(" ", "")
    for choice in choices:
        if choice.lower() == text:
            return choice
    raise ProposalError(
        "%s must be one of: %s." % (LABELS[name], ", ".join(c for c in choices if c))
    )


def draft(reader, fid, action, change, new, reason, evidence):
    """a checked proposal

    :param change: which people and link it is about, which the user cannot
        edit on the review page
    :param new: the values that the user can edit there
    """
    new = {
        key: _clean(key, value, CHOICES[key]) if key in CHOICES else proposals.tidy(value)
        for key, value in new.items()
    }
    proposal = proposals.blank(fid, "family", action, new, reason, evidence)
    proposal.update(action=action, change=change)
    proposal["type"] = title(proposal)
    refresh(proposal, reader)
    check(proposal)
    return proposal


def draft_relative(reader, fid, relation, relative, person, details, reason, evidence):
    """link a relative, who is created first if there is no ID

    :param relative: ID of someone in the tree, or None to add a new person
    :param person: the names and facts of the new person
    :param details: other_parent, link, lineage, other_lineage, date, place
    """
    relation = relation.strip().lower()
    if relation not in RELATIONS:
        raise ProposalError("The relation must be parent, spouse or child.")
    change = {
        "relation": relation,
        "relative": relative,
        "other_parent": details["other_parent"] or None,
        "link": details["link"] or None,
    }
    new = dict(person) if not relative else {}
    if relation == "spouse":
        if change["other_parent"] or change["link"] or details["lineage"]:
            raise ProposalError("Parent details do not apply to a spouse.")
        new.update(date=details["date"], place=details["place"])
    else:
        if details["date"] or details["place"]:
            raise ProposalError("A marriage date or place only applies to a spouse.")
        new["lineage"] = details["lineage"]
    if relation == "parent" and change["other_parent"]:
        raise ProposalError("Add one parent at a time: give the link to fill instead.")
    if relation == "child":
        if change["link"]:
            raise ProposalError("A new child gets a link of its own.")
        if change["other_parent"]:
            new["other_lineage"] = details["other_lineage"]
    return draft(reader, fid, "link" if relative else "add", change, new, reason, evidence)


def draft_event(reader, fid, link_id, fact_id, kind, date, place, reason, evidence):
    """add an event to a couple, or change one; None keeps a value as it is"""
    new = {"event": kind, "date": date or "", "place": place or ""}
    if fact_id:
        link = reader.family(fid)[1].get(link_id) or {}
        fact = find_fact(link, fact_id)
        fields = proposals.fields_of(fact)
        new = {
            "event": type_label(fact.get("type")),
            "date": fields["date"] if date is None else date,
            "place": fields["place"] if place is None else place,
        }
    change = {"link": link_id, "fact": fact_id or None}
    return draft(reader, fid, "event", change, new, reason, evidence)


def draft_replacement(reader, fid, link_id, old, relative, lineage, reason, evidence):
    """put someone else in the place of a parent or spouse"""
    link = reader.family(fid)[1].get(link_id) or {}
    new = {"lineage": lineage} if link.get("kind") == "parents" else {}
    change = {"link": link_id, "old": old, "relative": relative}
    return draft(reader, fid, "replace", change, new, reason, evidence)


def parties(proposal):
    """IDs of the existing people that the proposal names"""
    change = proposal["change"]
    ids = [proposal["person"]["id"]]
    ids += [change.get(k) for k in ("relative", "other_parent", "old", "parent")]
    return [i for i in dict.fromkeys(ids) if i]


def refresh(proposal, reader):
    """read everyone involved again: this is what the user will compare with"""
    states, people, fid = {}, {}, proposal["person"]["id"]
    for party in parties(proposal):
        person, links, relatives = reader.family(party)
        people = {**relatives, **people, party: info(person)}
        states[party] = links
        if party == fid:
            proposal["person"].update(
                name=proposals.person_name(person), living=person.get("living")
            )
            proposal["fingerprint"] = proposals.fingerprint(person)
    proposal.update(states=states, people=people)
    action, change = proposal["action"], proposal["change"]
    if change.get("link") and change["link"] not in states[fid]:
        raise ProposalError("%s has no family link with ID %s." % (fid, change["link"]))
    link = states[fid].get(change.get("link"))
    if action == "event":
        fact = find_fact(link, change.get("fact"))
        proposal["old"] = {}
        if fact:
            fields = proposals.fields_of(fact)
            proposal["old"] = {
                "event": type_label(fact.get("type")),
                "date": fields["date"],
                "place": fields["place"],
            }
    elif action == "lineage":
        slot = slot_of(link, change["parent"]) if link["kind"] == "parents" else None
        if not slot:
            raise ProposalError("%s is not a parent in that link." % change["parent"])
        proposal["old"] = {"lineage": lineage_label(link[slot + "Facts"])}
    if action == "delete":
        proposal["counts"] = reader.counts(fid)
    if action in ("link", "replace"):
        _refuse_loop(proposal, reader)
    proposal["candidates"] = candidates(proposal, reader) if action == "add" else []
    proposal["warnings"] = warnings(proposal)


def find_fact(link, cid):
    if not cid:
        return None
    for fact in link.get("facts", []):
        if fact.get("id") == cid:
            return fact
    raise ProposalError("That link has no event with ID %s." % cid)


def _refuse_loop(proposal, reader):
    """nobody can be their own ancestor"""
    fid, change = proposal["person"]["id"], proposal["change"]
    pairs = []
    if proposal["action"] == "replace":
        link = proposal["states"][fid][change["link"]]
        if link["kind"] == "parents":
            pairs = [(change["relative"], link["child"])]
    elif change["relation"] == "parent":
        pairs = [(change["relative"], fid)]
    elif change["relation"] == "child":
        pairs = [(p, change["relative"]) for p in (fid, change["other_parent"]) if p]
    for parent, child in pairs:
        if parent == child or child in reader.ancestors(parent):
            raise ProposalError("%s is already an ancestor of %s." % (child, parent))


def candidates(proposal, reader):
    """people in the tree who may be the one that is about to be added

    Only deceased people can be found: living ones are private to their users.
    """
    new, fid = proposal["new"], proposal["person"]["id"]
    if new["living"] == "yes":
        return []
    relation, relative = proposal["change"]["relation"], proposal["people"][fid]
    role = {"child": "father", "parent": "", "spouse": "spouse"}[relation]
    if relation == "child" and relative["sex"] == "Female":
        role = "mother"
    year = birth_year(new["birth_date"])
    found = {}
    for given, surname in (
        (new["given"], new["surname"]),
        (new["roman_given"], new["roman_surname"]),
    ):
        if not (given or surname):
            continue
        terms = {"q.givenName": given, "q.surname": surname, "q.birthLikeDate": year}
        terms = {k: v for k, v in terms.items() if v}
        searches = [terms]
        if role:
            parts = {"GivenName": relative["parts"]["given"], "Surname": relative["parts"]["surname"]}
            near = {"q.%s%s" % (role, k): v for k, v in parts.items() if v}
            searches.insert(0, {**terms, **near})
        for query in searches:
            for hit in list(reader.search({**query, "count": 5}))[:5]:
                found.setdefault(hit["id"], info(hit))
    # relatives with the same name come first, whatever the search says
    same = {
        i: p
        for i, p in proposal["people"].items()
        if p["name"] in names_of(new) and i in _relatives(proposal, fid)
    }
    merged = {**same, **found}
    merged.pop(fid, None)
    return [{"id": i, **p} for i, p in list(merged.items())[:MAX_CANDIDATES]]


def _relatives(proposal, fid):
    links = proposal["states"][fid].values()
    return {m for link in links for m in members(link)} - {fid}


def names_of(new):
    """the full names under which the new person may be recorded"""
    pairs = ((new["given"], new["surname"]), (new["roman_given"], new["roman_surname"]))
    found = set()
    for given, surname in pairs:
        if given and surname:
            found |= {surname + given, "%s %s" % (given, surname), "%s %s" % (surname, given)}
    return found


def birth_year(text):
    match = re.search(r"\b(1\d{3}|20\d{2})\b", text or "")
    return int(match.group(1)) if match else None


def warnings(proposal):
    """what is possible, but unusual enough to look at twice"""
    action, change, people = proposal["action"], proposal["change"], proposal["people"]
    fid, out = proposal["person"]["id"], []
    links = proposal["states"][fid]
    if action in ("add", "link"):
        child = {"parent": fid, "child": change["relative"]}.get(change["relation"])
        sets = proposal["states"].get(child, {}).values()
        sets = [s for s in sets if s["kind"] == "parents" and s["child"] == child]
        if sets and not change["link"]:
            out.append(
                "%s already has parents in the tree. This adds another set of parents "
                "next to them." % people[child]["name"]
            )
            if change["relation"] == "parent" and any(not all(s[k] for k in SLOTS) for s in sets):
                out.append(
                    "One of those sets has only one parent. To complete it instead, the "
                    "draft has to name that link."
                )
    if action in ("add", "link", "replace"):
        out += _age_warnings(proposal)
    if action == "replace" and links[change["link"]].get("facts"):
        out.append("The couple's events stay on the link. Check that they fit the new couple.")
    if action == "delete":
        sources, memories = proposal["counts"]
        if sources or memories:
            out.append(
                "This person has %d sources and %s memories."
                % (sources, "100 or more" if memories >= 100 else memories)
            )
        if links:
            out.append("Family links that are deleted too: %d." % len(links))
    return out


def _age_warnings(proposal):
    """parents who would be too young, too old or dead"""
    people = {**proposal["people"], NEW: new_info(proposal["new"])}
    before, out = canon(proposal["states"][proposal["person"]["id"]]), []
    for key, link in expected(proposal).items():
        if link["kind"] != "parents" or canon({key: link})[0] in before:
            continue
        child = people.get(link["child"], {})
        born = birth_year(child.get("birth"))
        for slot in SLOTS:
            parent = people.get(link[slot])
            if not parent or not born:
                continue
            start, end = birth_year(parent["birth"]), birth_year(parent["death"])
            if start and not 13 <= born - start <= 70:
                out.append(
                    "%s was born in %d and %s in %d, which is unlikely for a parent and child."
                    % (parent["name"], start, child["name"], born)
                )
            if end and born > end + 1:
                out.append(
                    "%s died in %d, before the birth of %s in %d."
                    % (parent["name"], end, child["name"], born)
                )
    return out


def new_info(new):
    """info() of the person that is about to be added"""
    if "given" not in new:
        return {"name": "", "birth": "", "death": "", "sex": "", "living": None}
    form = proposals.rename({"lang": script(new)[0]}, new)
    return {
        "name": form["fullText"],
        "sex": new["sex"],
        "birth": ", ".join(v for v in (new["birth_date"], new["birth_place"]) if v),
        "death": ", ".join(v for v in (new["death_date"], new["death_place"]) if v),
        "living": new["living"] == "yes",
    }


def script(new):
    """(language of the name, language of its romanized form)"""
    text = new["surname"] + new["given"]
    if re.search("[぀-ヿ]", text):
        return "ja", "ja-Latn"
    if re.search("[가-힯]", text):
        return "ko", "ko-Latn"
    if re.search("[㐀-鿿\U00020000-\U000323af]", text):
        return "zh", "zh-Latn"
    return "en", "en"


def check(proposal):
    """raise ProposalError unless the edit makes sense"""
    new, action, change = proposal["new"], proposal["action"], proposal["change"]
    fid, people = proposal["person"]["id"], proposal["people"]
    links = proposal["states"][fid]
    link = links.get(change.get("link"))
    if not proposal["reason"]:
        raise ProposalError("A reason is required.")
    for key in CHOICES.keys() & new.keys():
        if new[key] not in CHOICES[key]:
            raise ProposalError("Choose a valid value for: %s." % LABELS[key])
    ids = parties(proposal)
    named = [fid] + [change.get(k) for k in ("relative", "other_parent") if change.get(k)]
    if action in ("add", "link") and len(set(named)) != len(named):
        raise ProposalError("The same person is named twice.")

    if action == "add":
        if not (new["given"] or new["surname"]):
            raise ProposalError("A name is required.")
        if new["living"] == "yes" and (new["death_date"] or new["death_place"]):
            raise ProposalError("Someone who is living cannot have a death date or place.")
        if script(new)[0] == "en" and (new["roman_given"] or new["roman_surname"]):
            raise ProposalError("The name is already in Latin script: leave the romanized one out.")
    if action in ("add", "link") and change["link"]:
        if link["kind"] != "parents" or link["child"] != fid or all(link[s] for s in SLOTS):
            raise ProposalError("That link has no empty place for a parent of %s." % fid)
    if action == "link":
        _refuse_existing(proposal)
    if action == "event":
        if link["kind"] != "couple":
            raise ProposalError("That link is not a couple.")
        if new == proposal["old"]:
            raise ProposalError("The new values are the same as the current ones.")
        if proposal["old"] and proposal["old"]["event"] != new["event"]:
            raise ProposalError("The kind of event cannot be changed: add another event.")
    if action == "lineage":
        slot = slot_of(link, change["parent"])
        if len(link[slot + "Facts"]) > 1:
            raise ProposalError("This parent has several types: edit them on FamilySearch.")
        if not new["lineage"] or new == proposal["old"]:
            raise ProposalError("Choose a type of parent that is different from the current one.")
    if action == "replace":
        if change["old"] == fid:
            raise ProposalError("Draft this from the record of someone who stays in the link.")
        if not slot_of(link, change["old"]):
            raise ProposalError("%s is not a parent or spouse in that link." % change["old"])
        if change["relative"] in members(link):
            raise ProposalError("%s is already in that link." % change["relative"])
        if "lineage" in new and not new["lineage"] and link[slot_of(link, change["old"]) + "Facts"]:
            raise ProposalError("Choose a type for the new parent.")
    if action == "remove" and change["old"]:
        if link["kind"] != "parents" or not slot_of(link, change["old"]):
            raise ProposalError("%s is not a parent in that link." % change["old"])
    if action == "delete":
        shared = [
            people.get(item["child"], {}).get("name") or item["child"]
            for item in links.values()
            if item["kind"] == "parents" and item["child"] != fid and all(item[s] for s in SLOTS)
        ]
        if shared:
            raise ProposalError(
                "Deleting a person deletes every link to them, which could cut these "
                "children off from their other parent: %s. Remove this person from those "
                "links first." % ", ".join(shared)
            )
    if action != "delete" and canon(expected(proposal)) == canon(links):
        raise ProposalError("This changes nothing.")
    if len(ids) != len(proposal["states"]):
        raise ProposalError("Not everyone involved could be read.")


def _refuse_existing(proposal):
    """the two people may be linked in this way already"""
    fid, change = proposal["person"]["id"], proposal["change"]
    for link in proposal["states"][fid].values():
        if change["relative"] not in members(link):
            continue
        if change["relation"] == "spouse":
            found = link["kind"] == "couple"
        else:
            child = fid if change["relation"] == "parent" else change["relative"]
            found = link["kind"] == "parents" and link["child"] == child
        if found:
            raise ProposalError(
                "%s is already recorded as a %s of %s."
                % (change["relative"], change["relation"], fid)
            )


# --------------------------------------------------------------------------- #
# the result
# --------------------------------------------------------------------------- #


def in_order(proposal, one, two):
    """FamilySearch puts the husband or father first"""
    people = {**proposal["people"], NEW: new_info(proposal["new"])}
    first, second = (people.get(i, {}).get("sex") if i else None for i in (one, two))
    swap = (first == "Female" and second != "Female") or (second == "Male" and first != "Male")
    return (two, one) if swap else (one, two)


def lineage_fact(label):
    return [{"type": "%s%sParent" % (GEDCOMX, label)}] if label else []


def event_fact(new, old=None):
    """the couple's event; an untouched date or place keeps its formal value"""
    fact = copy.deepcopy(old) if old else {"type": GEDCOMX + new.get("event", "Marriage")}
    before = proposals.fields_of(fact)
    for key in ("date", "place"):
        if new[key] != before[key]:
            fact.pop(key, None)
            if new[key]:
                fact[key] = {"original": new[key]}
    return fact


def expected(proposal):
    """the links of the main person after the edit; a new one has the ID NEW"""
    new, action, change = proposal["new"], proposal["action"], proposal["change"]
    fid = proposal["person"]["id"]
    links = copy.deepcopy(proposal["states"][fid])
    link = links.get(change.get("link"))
    if action in ("add", "link"):
        relative = change["relative"] or proposal.get("created_person") or NEW
        other = change["other_parent"]
        if change["relation"] == "spouse":
            one, two = in_order(proposal, fid, change["relative"] or NEW)
            facts = [event_fact(new)] if new["date"] or new["place"] else []
            made = {"kind": "couple", "person1": one, "person2": two, "facts": facts}
            links[NEW] = {k: relative if v == NEW else v for k, v in made.items()}
        elif link:
            slot = next((s for s in SLOTS if not link.get(s, "a couple")), None)
            if slot:
                link[slot], link[slot + "Facts"] = relative, lineage_fact(new["lineage"])
        else:
            is_child = change["relation"] == "child"
            parent = fid if is_child else (change["relative"] or NEW)
            types = {parent: new["lineage"], other: new.get("other_lineage")}
            made = {"kind": "parents", "child": relative if is_child else fid}
            for slot, who in zip(SLOTS, in_order(proposal, parent, other)):
                made[slot] = relative if who == NEW else who
                made[slot + "Facts"] = lineage_fact(types[who]) if who else []
            links[NEW] = made
    elif action == "event":
        old = find_fact(link, change.get("fact"))
        link["facts"] = [f for f in link["facts"] if f is not old] + [event_fact(new, old)]
    elif action == "lineage":
        link[slot_of(link, change["parent"]) + "Facts"] = lineage_fact(new["lineage"])
    elif action == "replace":
        slot = slot_of(link, change["old"])
        if slot:
            link[slot] = change["relative"]
            if "lineage" in new:
                link[slot + "Facts"] = lineage_fact(new["lineage"])
    elif action == "remove":
        slot = slot_of(link, change["old"]) if change["old"] else None
        if slot and all(link[s] for s in SLOTS) and change["old"] != fid:
            link[slot], link[slot + "Facts"] = None, []
        else:
            links.pop(change["link"])
    elif action == "delete":
        links = {}
    return links


def lines(proposal, links, fid=None):
    """the links of one person, by default the main one, in words"""
    people = {**proposal["people"], NEW: new_info(proposal["new"])}
    if proposal.get("created_person"):
        people[proposal["created_person"]] = people[NEW]
    fid = fid or proposal["person"]["id"]

    def who(i):
        if not i:
            return "nobody"
        person = people.get(i) or {"name": "someone private", "birth": "", "death": ""}
        years = [birth_year(person[k]) for k in ("birth", "death")]
        text = " %s-%s" % tuple(y or "?" for y in years) if any(years) else ""
        return "%s (%s)%s" % (person["name"], "new" if i == NEW else i, text)

    def parent(link, slot):
        kind = lineage_label(link[slot + "Facts"])
        return who(link[slot]) + (", %s" % kind.lower() if kind else "")

    out = []
    for link in links.values():
        if link["kind"] == "couple":
            events = [
                " ".join(
                    v
                    for v in (
                        type_label(f.get("type")),
                        proposals.fields_of(f)["date"],
                        proposals.fields_of(f)["place"],
                    )
                    if v
                )
                for f in link["facts"]
            ]
            other = link["person2"] if link["person1"] == fid else link["person1"]
            out.append("Spouse: %s" % "; ".join([who(other)] + events))
        elif link["child"] == fid:
            both = [parent(link, s) for s in SLOTS if link[s]]
            out.append("Parents: %s" % " and ".join(both))
        else:
            own = slot_of(link, fid)
            kind = lineage_label(link[own + "Facts"]) if own else ""
            other = "parent2" if own == "parent1" else "parent1"
            text = "Child: %s" % who(link["child"])
            if kind:
                text += ", %s child" % kind.lower()
            if link[other]:
                text += ", with %s" % parent(link, other)
            out.append(text)
    order = ("Parents", "Spouse", "Child")
    return sorted(out, key=lambda t: order.index(t.split(":")[0]))


def differences(proposal, links, wanted):
    """what is not as it should be, in words"""
    have, want = lines(proposal, links), lines(proposal, wanted)
    out = ["missing: " + t for t in want if t not in have]
    return out + ["unexpected: " + t for t in have if t not in want]


def person_differences(proposal, person):
    """which parts of the new person were not saved as approved"""
    want, have = proposal["new"], info(person)
    expect = new_info(want)
    names = {
        "".join(proposals.fields_of(n, i).values())
        for n in person.get("names", [])
        for i in range(len(n.get("nameForms", [])))
    }
    out = []
    if want["given"] + want["surname"] not in names:
        out.append("the name")
    if want["roman_given"] + want["roman_surname"] not in names | {""}:
        out.append("the romanized name")
    if have["sex"] != expect["sex"]:
        out.append("the sex")
    if bool(have["living"]) != expect["living"]:
        out.append("whether they are living")
    facts = {type_label(f.get("type")): proposals.fields_of(f) for f in person.get("facts", [])}
    for kind in ("birth", "death"):
        fact = facts.get(kind.capitalize(), {"date": "", "place": ""})
        if [fact["date"], fact["place"]] != [want[kind + "_date"], want[kind + "_place"]]:
            out.append("the " + kind)
    return out


# --------------------------------------------------------------------------- #
# what would be sent
# --------------------------------------------------------------------------- #


def _resource(fid):
    return {"resource": "%s%s/%s" % (API, PERSONS, fid), "resourceId": fid}


def _signed(facts, reason):
    return [{**f, "attribution": {"changeMessage": reason}} for f in facts]


def person_body(proposal):
    """the request body that creates the new person"""
    new, note = proposal["new"], {"changeMessage": proposal["reason"]}
    main, roman = script(new)
    form = proposals.new_form(main, new)
    forms = [form]
    if new["roman_given"] or new["roman_surname"]:
        latin = {"given": new["roman_given"], "surname": new["roman_surname"]}
        forms.append(proposals.new_form(roman, latin))
    facts = []
    for kind in ("birth", "death"):
        fact = {"type": GEDCOMX + kind.capitalize(), "attribution": note}
        for key in ("date", "place"):
            if new["%s_%s" % (kind, key)]:
                fact[key] = {"original": new["%s_%s" % (kind, key)]}
        if len(fact) > 2:
            facts.append(fact)
    name = {"type": GEDCOMX + "BirthName", "preferred": True, "nameForms": forms}
    return {
        "persons": [
            {
                "living": new["living"] == "yes",
                "gender": {"type": GEDCOMX + new["sex"], "attribution": note},
                "names": [{**name, "attribution": note}],
                **({"facts": facts} if facts else {}),
            }
        ]
    }


def _couple(entry):
    return {"relationships": [entry]}


def _trio(entry):
    return {"childAndParentsRelationships": [entry]}


def link_step(proposal):
    """(method, path, body) of the one request that changes the link"""
    new, action, change = proposal["new"], proposal["action"], proposal["change"]
    fid, reason = proposal["person"]["id"], proposal["reason"]
    if action == "delete":
        return "DELETE", "%s/%s" % (PERSONS, fid), None
    base = proposal["states"][fid].get(change.get("link"))
    after = expected(proposal)
    path = "%s/%s" % (COUPLES if base and base["kind"] == "couple" else TRIOS, change.get("link"))
    if action in ("add", "link"):
        if base:
            slot = next(s for s in SLOTS if not base[s])
            return "POST", path, _slot_body(after[change["link"]], slot, reason)
        made = after[NEW]
        keys = ("person1", "person2") if made["kind"] == "couple" else ("child",) + SLOTS
        entry = {k: _resource(made[k]) for k in keys if made[k]}
        for key, value in made.items():
            if isinstance(value, list) and value:
                entry[key] = _signed(value, reason)
        if made["kind"] == "couple":
            entry["type"] = GEDCOMX + "Couple"
            return "POST", "/platform/tree/relationships", _couple(entry)
        return "POST", "/platform/tree/relationships", _trio(entry)
    if action == "event":
        fact = event_fact(new, find_fact(base, change.get("fact")))
        return "POST", path, _couple({"facts": _signed([fact], reason)})
    if action == "lineage":
        slot = slot_of(base, change["parent"])
        return "POST", path, _trio({slot + "Facts": _typed(base, slot, new, reason)})
    if action == "replace":
        slot = slot_of(base, change["old"])
        if base["kind"] == "couple":
            return "POST", path, _pair_body(change, {**base, slot: change["relative"]}, reason)
        entry = {slot: _resource(change["relative"])}
        if new["lineage"]:
            entry[slot + "Facts"] = _typed(base, slot, new, reason)
        return "POST", path, _trio(entry)
    slot = slot_of(base, change["old"]) if change["old"] else None
    if slot and all(base[s] for s in SLOTS):
        path += "/" + slot
    return "DELETE", path, None


def _typed(link, slot, new, reason):
    """the type of a parent, as a change to the current one if there is one"""
    fact, old = lineage_fact(new["lineage"])[0], link[slot + "Facts"]
    if old and old[0].get("id"):
        fact["id"] = old[0]["id"]
    return _signed([fact], reason)


def _slot_body(link, slot, reason):
    """fill one parent's place in a link"""
    entry = {slot: _resource(link[slot])}
    if link[slot + "Facts"]:
        facts = [{k: v for k, v in f.items() if k != "id"} for f in link[slot + "Facts"]]
        entry[slot + "Facts"] = _signed(facts, reason)
    return _trio(entry)


def _pair_body(change, link, reason):
    return _couple(
        {
            "id": change["link"],
            "attribution": {"changeMessage": reason},
            **{k: _resource(link[k]) for k in ("person1", "person2")},
        }
    )


def inverse(proposal, now, reason):
    """[(method, path, body)] that take the edit back, in order

    :param now: the links of the main person as they are after the edit
    """
    action, change, fid = proposal["action"], proposal["change"], proposal["person"]["id"]
    if action == "delete":
        return [("POST", "%s/%s/restore" % (PERSONS, fid), None)]
    before = proposal["states"][fid]
    base = before.get(change.get("link"))
    root = COUPLES if (base or {}).get("kind") == "couple" else TRIOS
    path = "%s/%s" % (root, change.get("link"))
    if action in ("add", "link"):
        steps = []
        if base:
            slot = next(s for s in SLOTS if not base[s])
            steps.append(("DELETE", "%s/%s" % (path, slot), None))
        elif action == "link":
            made = [i for i in now if i not in before]
            if len(made) != 1:
                raise ProposalError("The link to remove could not be identified.")
            root = COUPLES if now[made[0]]["kind"] == "couple" else TRIOS
            steps.append(("DELETE", "%s/%s" % (root, made[0]), None))
        if action == "add":  # takes the link to the new person with it
            created = quote(proposal["created_person"], safe="")
            steps.append(("DELETE", "%s/%s" % (PERSONS, created), None))
        return steps
    if action == "event":
        old = find_fact(base, change.get("fact"))
        if old:
            return [("POST", path, _couple({"facts": _signed([old], reason)}))]
        known = {f.get("id") for f in base["facts"]}
        return [
            ("DELETE", "%s/conclusions/%s" % (path, quote(f["id"], safe="")), None)
            for f in now[change["link"]]["facts"]
            if f.get("id") not in known
        ]
    if action == "lineage":
        slot = slot_of(base, change["parent"])
        if base[slot + "Facts"]:
            return [("POST", path, _trio({slot + "Facts": _signed(base[slot + "Facts"], reason)}))]
        return [
            ("DELETE", "%s/%s/conclusions/%s" % (path, slot, quote(f["id"], safe="")), None)
            for f in now[change["link"]][slot + "Facts"]
        ]
    if action == "replace":
        if base["kind"] == "couple":
            return [("POST", path, _pair_body(change, base, reason))]
        slot = slot_of(base, change["old"])
        steps = [("POST", path, _trio({slot: _resource(base[slot])}))]
        current = now.get(change["link"], {}).get(slot + "Facts", [])
        if base[slot + "Facts"]:
            fact = {k: v for k, v in base[slot + "Facts"][0].items() if k != "id"}
            if current:
                fact["id"] = current[0]["id"]
            steps.append(("POST", path, _trio({slot + "Facts": _signed([fact], reason)})))
        else:
            for fact in current:
                cid = quote(fact["id"], safe="")
                steps.append(("DELETE", "%s/%s/conclusions/%s" % (path, slot, cid), None))
        return steps
    slot = slot_of(base, change["old"]) if change["old"] else None
    if slot and all(base[s] for s in SLOTS):
        return [("POST", path, _slot_body(base, slot, reason))]
    return [("POST", path + "/restore", None)]
