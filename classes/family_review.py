"""The part of review.py that deals with families: see family.py for the drafts

FamilyActions sends what the user approved, and body() shows it. This changes
the tree, so only review.py may import it, never the MCP server.
"""

import copy
import html
import re
import time

import requests

from classes import family, proposals
from classes.proposals import ProposalError

esc = html.escape


class Refused(Exception):
    """FamilySearch answered, and said no"""


class FamilyActions:
    """the buttons of a family proposal, for the Reviewer class to inherit"""

    # provided by Reviewer
    tree = None
    delays = ()

    def _reader(self):
        return family.Reader(self.tree.get)

    def _submit_family(self, proposal, form):
        fresh = copy.deepcopy(proposal)
        family.refresh(fresh, self._reader())
        changed = _states(fresh) != _states(proposal) or (
            proposal["action"] == "delete" and fresh["fingerprint"] != proposal["fingerprint"]
        )
        seen = set(proposal["warnings"]) | {c["id"] for c in proposal["candidates"]}
        shown = set(fresh["warnings"]) | {c["id"] for c in fresh["candidates"]}
        proposal.update(fresh)
        if changed:
            self._set(
                proposal,
                "draft",
                "Not sent: this family was changed on FamilySearch since the draft was "
                "made. What is shown below is now up to date, so compare it again.",
            )
            return
        try:
            family.check(proposal)
        except ProposalError as exc:
            self._set(proposal, "draft", "Not sent: %s" % exc)
            return
        if shown - seen:
            self._set(
                proposal,
                "draft",
                "Not sent: there are new warnings or possible matches below. Look at them first.",
            )
            return
        if proposal["candidates"] and form.get("no_match") != "yes":
            self._set(
                proposal, "draft", "Confirm that none of the possible matches is this person."
            )
            return
        if proposal["action"] in family.DANGEROUS and form.get("danger_ok") != "yes":
            self._set(proposal, "draft", "Tick the box to confirm this change.")
            return
        proposal.pop("created_person", None)
        # saved first: if this program dies now, the edit must not look unsent
        self._set(proposal, "unknown", "The outcome was not recorded. Check the result.")
        problem, refused = "", False
        try:
            self._transmit_family(proposal)
        except requests.RequestException as exc:
            problem = "no answer (%s)" % type(exc).__name__
        except Refused as exc:
            problem, refused = str(exc), True
        self._settle_family(proposal, problem, refused)

    def _transmit_family(self, proposal):
        """create the person, if there is one to add, and then change the link"""
        if proposal["action"] == "add":
            created = self.tree.send(
                "POST", family.PERSONS, proposal["reason"], family.person_body(proposal)
            )
            if not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{3,4}", created or ""):
                raise Refused("it did not say which person was created")
            proposal["created_person"] = created
            proposals.save(proposal)
        method, path, body = family.link_step(proposal)
        self.tree.send(method, path, proposal["reason"], body)

    def _links(self, proposal):
        return self._reader().family(proposal["person"]["id"])[1]

    def _wait_for_links(self, proposal, wanted):
        """read the family until it is as wanted, and return its last state"""
        links, wanted = None, family.canon(wanted)
        for delay in self.delays:
            time.sleep(delay)
            try:
                links = self._links(proposal)
            except ProposalError:
                continue
            if family.canon(links) == wanted:
                break
        return links

    def _wait_until_gone(self, fid):
        for delay in self.delays:
            time.sleep(delay)
            try:
                if self.tree.gone(fid):
                    return True
            except ProposalError:
                continue
        return False

    def _settle_family(self, proposal, problem, refused):
        """find out what the requests did, and record it"""
        because = ": " + problem if problem else ""
        if proposal["action"] == "delete":
            if self._wait_until_gone(proposal["person"]["id"]):
                self._done_family(proposal, {}, because)
            else:
                self._set(
                    proposal,
                    "failed" if refused else "unknown",
                    "The person was not deleted%s." % because,
                )
            return
        links = self._wait_for_links(proposal, family.expected(proposal))
        base = proposal["states"][proposal["person"]["id"]]
        if links is None:
            self._set(
                proposal, "unknown", "The result could not be read%s. Check it again." % because
            )
        elif family.canon(links) != family.canon(base):
            self._done_family(proposal, links, because)
        elif refused:
            note = self._discard_person(proposal)
            self._set(proposal, "failed", "FamilySearch refused the edit%s.%s" % (because, note))
        else:
            self._set(
                proposal,
                "unknown",
                "The change could not be found on FamilySearch%s. Check the result before "
                "trying again." % because,
            )

    def _done_family(self, proposal, links, because=""):
        """record a change that arrived, with whatever is not as approved"""
        proposal["after"], proposal["submitted"] = links, time.time()
        wrong = []
        if proposal["action"] != "delete":
            wrong = family.differences(proposal, links, family.expected(proposal))
        if proposal.get("created_person"):
            try:
                person, own, _ = self._reader().family(proposal["created_person"])
                wrong += family.person_differences(proposal, person)
                proposal["after_person"] = [proposals.fingerprint(person), family.canon(own)]
            except ProposalError as exc:
                wrong.append("the new person could not be read (%s)" % exc)
        note = "Saved, and confirmed by reading it back."
        if wrong:
            note = "Not saved as approved%s. What differs: %s." % (because, "; ".join(wrong))
        self._set(proposal, "done", note)

    def _discard_person(self, proposal):
        """remove a person who was created but could not be linked"""
        created = proposal.get("created_person")
        if not created:
            return ""
        path = "%s/%s" % (family.PERSONS, created)
        if self._try_send("DELETE", path, "Could not be linked to the family"):
            return (
                " The new person (%s) was created but has no family links, and could not "
                "be removed again. Delete or link them on FamilySearch." % created
            )
        proposal.pop("created_person")
        return " The new person was removed again."

    def _check_family(self, proposal):
        if proposal["action"] == "delete":
            if self.tree.gone(proposal["person"]["id"]):
                self._done_family(proposal, {})
            else:
                self._set(proposal, "failed", "This person is still on FamilySearch.")
            return
        links = self._links(proposal)
        if family.canon(links) != family.canon(proposal["states"][proposal["person"]["id"]]):
            self._done_family(proposal, links)
            return
        note = self._discard_person(proposal)
        if proposal["action"] == "add" and not note:
            note = (
                " If the answer to the first request was lost, a person without family links "
                "may have been created: look at your recent people on FamilySearch before "
                "you try again."
            )
        self._set(proposal, "failed", "This edit is not on FamilySearch." + note)

    def _undo_family(self, proposal):
        fid, created = proposal["person"]["id"], proposal.get("created_person")
        base, now = proposal["states"][fid], {}
        if proposal["action"] != "delete":
            now = self._links(proposal)
            same = family.canon(now) == family.canon(proposal["after"])
            if same and created:
                person, own, _ = self._reader().family(created)
                found = [proposals.fingerprint(person), family.canon(own)]
                same = found == proposal.get("after_person")
            if not same:
                self._set(
                    proposal, "done", "Not undone: this family was changed again after your edit."
                )
                return
        reason, problem = "Undoing my earlier edit", ""
        for method, path, body in family.inverse(proposal, now, reason):
            problem = self._try_send(method, path, reason, body)
            if problem:
                break
        links = self._wait_for_links(proposal, base)
        restored = links is not None and family.canon(links) == family.canon(base)
        if restored and created and not self._wait_until_gone(created):
            problem = problem or "the added person is still there"
            restored = False
        if restored:
            self._set(proposal, "undone", "Undone, and confirmed by reading it back.")
            return
        left = "could not be read"
        if links is not None:
            left = "; ".join(family.differences(proposal, links, base)) or "nothing in the links"
            if proposal["action"] != "delete":
                proposal["after"] = links
        self._set(
            proposal,
            "done",
            "The undo could not be confirmed%s. Still different from before: %s. Check the "
            "person's page." % (": " + problem if problem else "", left),
        )


def _states(proposal):
    return {fid: family.canon(links) for fid, links in proposal["states"].items()}


# --------------------------------------------------------------------------- #
# the page
# --------------------------------------------------------------------------- #


def question(proposal):
    """what the browser asks when the Submit button is pressed"""
    name = "%s (%s)" % (proposal["person"]["name"], proposal["person"]["id"])
    return {
        "add": "Create this person on FamilySearch and link them to %s now?",
        "delete": "Delete %s and all their family links from FamilySearch now?",
        "remove": "Remove this family link of %s from FamilySearch now?",
    }.get(proposal["action"], "Change the family of %s on FamilySearch now?") % name


def _person_link(fid, name):
    return '<a href="%s" target="_blank" rel="noopener noreferrer">%s (%s)</a>' % (
        esc("https://www.familysearch.org/tree/person/details/" + fid),
        esc(name),
        esc(fid),
    )


def _field(proposal, key):
    value, choices = proposal["new"][key], family.CHOICES.get(key)
    if proposal["status"] != "draft":
        return esc(value) or '<span class="dim">empty</span>'
    label = esc(family.label(proposal, key))
    if not choices:
        return '<input type="text" name="%s" value="%s" aria-label="%s">' % (
            key,
            esc(value),
            label,
        )
    options = "".join(
        '<option value="%s"%s>%s</option>'
        % (c, " selected" if c == value else "", c.capitalize() if c in family.YES_NO else c or "not stated")
        for c in choices
    )
    note = ""
    if key == "living":
        note = (
            ' <span class="dim">"No" makes this person public to everyone, and FamilySearch '
            "does not let that be changed back here.</span>"
        )
    return '<select name="%s" aria-label="%s">%s</select>%s' % (key, label, options, note)


def _fields(proposal):
    """the values that can be edited, next to the current ones if there are any"""
    new, old = proposal["new"], proposal["old"]
    if not new:
        return ""
    out = ["<table>"]
    if old:
        out.append("<tr><th></th><th>Current</th><th>New</th></tr>")
    for key in new:
        changed = ' class="changed"' if old and old.get(key, "") != new[key] else ""
        out.append("<tr%s><th>%s</th>" % (changed, esc(family.label(proposal, key))))
        if old:
            current = esc(old.get(key, "")) or '<span class="dim">empty</span>'
            out.append("<td>%s</td>" % current)
        out.append("<td>%s</td></tr>" % _field(proposal, key))
    out.append("</table>")
    return "".join(out)


def _list(items, other, mark):
    """some family lines, marking those that the other side does not have"""
    if not items:
        return '<p class="dim">No family links.</p>'
    rows = []
    for text in items:
        shown = esc(text)
        if text not in other:
            shown = '<%s class="changed">%s</%s>' % (mark, shown, mark)
        rows.append("<li>%s</li>" % shown)
    return "<ul>%s</ul>" % "".join(rows)


def _families(proposal):
    """the links before and after, and those of the other people involved"""
    fid, people = proposal["person"]["id"], proposal["people"]
    before = family.lines(proposal, proposal["states"][fid])
    if proposal["status"] == "done":
        links = proposal["after"]
    else:
        links = family.expected(proposal)
    after = family.lines(proposal, links)
    later = "After" if proposal["status"] == "done" else "After this edit"
    out = [
        "<p><strong>Family of %s</strong></p>" % esc(proposal["person"]["name"]),
        '<table class="family"><tr><th>Before</th><th>%s</th></tr><tr><td>%s</td><td>%s</td></tr>'
        "</table>" % (later, _list(before, after, "del"), _list(after, before, "ins")),
    ]
    for other, links in proposal["states"].items():
        if other != fid:
            now = family.lines(proposal, links, other)
            out.append(
                "<details><summary>Family of %s before this edit</summary>%s</details>"
                % (esc(people[other]["name"]), _list(now, now, "ins"))
            )
    return "".join(out)


def _matches(proposal):
    """people who may be the one that is about to be added"""
    if proposal["status"] != "draft" or proposal["action"] != "add":
        return ""
    if proposal["new"]["living"] == "yes":
        return (
            '<p class="dim">Living people are private, so FamilySearch cannot tell whether '
            "another user already added this person.</p>"
        )
    if not proposal["candidates"]:
        return '<p class="dim">A search of the tree found nobody who looks like this person.</p>'
    rows = []
    for found in proposal["candidates"]:
        born, died = (found[k] or "unknown" for k in ("birth", "death"))
        rows.append(
            "<li>%s<br><span class='dim'>born: %s; died: %s</span></li>"
            % (_person_link(found["id"], found["name"]), esc(born), esc(died))
        )
    return (
        '<div class="warn"><strong>Is this person already in the tree?</strong> These people '
        "have a similar name. If one of them is right, reject this draft and ask Claude to "
        "link that person instead.<ul>%s</ul>"
        '<label><input type="checkbox" name="no_match" value="yes"> I looked at them, and none '
        "of them is this person</label></div>" % "".join(rows)
    )


def _danger(proposal):
    if proposal["status"] != "draft" or proposal["action"] not in family.DANGEROUS:
        return ""
    text = {
        "delete": "Delete this person and all their family links. Other users who have them in "
        "their tree lose them too. FamilySearch only allows this if you are the only one who "
        "contributed to the person.",
        "remove": "Remove this family link. It also disappears from the trees of other users.",
        "replace": "Replace the person in this family link, for every user of the tree.",
    }[proposal["action"]]
    return (
        '<div class="warn"><label><input type="checkbox" name="danger_ok" value="yes"> %s'
        "</label></div>" % esc(text)
    )


def body(proposal):
    """the middle of the card of a family proposal"""
    out = [_fields(proposal), _families(proposal)]
    if proposal.get("created_person") and proposal["status"] in ("done", "unknown", "failed"):
        created = _person_link(proposal["created_person"], family.new_info(proposal["new"])["name"])
        out.append("<p><strong>New person:</strong> %s</p>" % created)
    if proposal["status"] == "draft" and proposal["warnings"]:
        rows = "".join("<li>%s</li>" % esc(w) for w in proposal["warnings"])
        out.append('<div class="warn"><strong>Look twice:</strong><ul>%s</ul></div>' % rows)
    out.append(_matches(proposal))
    out.append(_danger(proposal))
    return "".join(out)
