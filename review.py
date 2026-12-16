"""Review drafted edits to the FamilySearch tree, and submit the approved ones

    python review.py

opens a page on this computer that shows every draft next to what the tree says
now. This is the only program here that changes the tree, and it only does so
when the user presses a button on that page:

- one name, fact, source, memory, family link or relative at a time;
- the record is read again first, and a change since the draft stops the edit;
- every request is sent once, never retried, and then checked by reading back;
- the previous value is kept, so an edit can be undone.

The page is served to this computer only, and needs the one-time link that is
opened (and printed) at startup.
"""

import argparse
import hmac
import html
import json
import secrets
import sys
import threading
import time
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse

import requests

from classes import credentials, family, family_review, proposals
from classes import session as fs_session
from classes.family_review import FamilyActions, Refused
from classes.logs import WARNING, Log
from classes.proposals import ProposalError

HOST = "127.0.0.1"
DEFAULT_PORT = 8787
API = "https://api.familysearch.org"
JSON_TYPE = "application/x-fs-v1+json"
READ_BACK_DELAYS = (1, 3, 5)  # seconds before each look at the result
MAX_FORM = 1024 * 1024

# someone is waiting for the page, so reads give up sooner than in a download
fs_session.MAX_REQUEST_ATTEMPTS = 3


class Tree:
    """the FamilySearch side: reads a person, sends one change at a time"""

    def __init__(self):
        self._session = None

    @property
    def session(self):
        if self._session is None:
            username = credentials.get_username()
            if not username:
                raise ProposalError("Run 'python mcp_server.py --login' first.")
            try:
                self._session = fs_session.Session(
                    username,
                    credentials.get_password(username),
                    timeout=30,
                    password_prompt=lambda: None,
                    log=Log(stream=sys.stderr, level=WARNING),
                )
            except fs_session.LoginError as exc:
                raise ProposalError("FamilySearch login failed: %s" % exc) from exc
        return self._session

    def get(self, url, headers=None):
        """the answer to a read, or None if there is nothing there"""
        data = self.session.get_url(url, headers)
        if data is None and url in self.session.failed_urls:
            raise ProposalError("FamilySearch did not answer; try again later.")
        return data

    def gone(self, fid):
        """whether the person was deleted"""
        fs = self.session
        try:
            answer = fs.request(
                "GET",
                "%s/platform/tree/persons/%s" % (API, fid),
                headers={**fs.headers, "Accept": JSON_TYPE},
                timeout=60,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise ProposalError("FamilySearch did not answer; try again later.") from exc
        if answer.status_code in (404, 410):
            return True
        if answer.status_code in (200, 204, 301):
            return False
        raise ProposalError("FamilySearch did not answer; try again later.")

    def read(self, fid):
        """the person's current record"""
        data = self.session.get_url("/platform/tree/persons/%s" % fid)
        persons = (data or {}).get("persons")
        if not persons:
            raise ProposalError("FamilySearch did not return %s." % fid)
        if persons[0].get("id") != fid:
            raise ProposalError(
                "%s has been merged into %s: make this edit on FamilySearch."
                % (fid, persons[0].get("id"))
            )
        return persons[0]

    def _list(self, url):
        """an answer that may be empty, as opposed to one that never came"""
        return self.get(url) or {}

    def sources(self, fid):
        """{reference ID: source, with its tags} for what is attached to the person"""
        data = self._list("/platform/tree/persons/%s/sources" % fid)
        return proposals.attached_sources(data)

    def memories(self, fid):
        """{memory ID: memory} for what is attached to the person"""
        found, size = {}, 100
        for start in range(0, 50 * size, size):
            query = urlencode({"start": start, "count": size})
            data = self._list("/platform/tree/persons/%s/memories?%s" % (fid, query))
            batch = {m["id"]: m for m in data.get("sourceDescriptions", []) if m.get("id")}
            if not batch.keys() - found.keys():
                break
            found.update(batch)
            if "next" not in data.get("links", {}):
                break
        return found

    def send(self, method, path, reason, body=None, media=None):
        """send one change, once

        Session.get_url retries, which is harmless for a read but could apply a
        change twice, so this goes straight to the underlying request.
        :param media: (bytes, MIME type) to upload instead of a JSON body
        :return: the ID of what was created, if FamilySearch gave one
        :raises Refused: FamilySearch did not accept it
        :raises requests.RequestException: no answer, so the outcome is unknown
        """
        fs = self.session
        headers = {**fs.headers, "Accept": JSON_TYPE, "X-Reason": quote_header(reason)}
        data = None
        if body is not None:
            headers["Content-Type"] = JSON_TYPE
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif media is not None:
            data, headers["Content-Type"] = media
        answer = fs.request(
            method,
            API + path,
            data=data,
            headers=headers,
            timeout=300 if media else 60,
            allow_redirects=False,
        )
        if 200 <= answer.status_code < 300:
            location = urlparse(answer.headers.get("Location", "")).path
            return answer.headers.get("X-Entity-Id") or location.rsplit("/", 1)[-1]
        detail = " ".join(answer.text.split())[:300]
        raise Refused(("HTTP %s %s" % (answer.status_code, detail)).strip())


def quote_header(text):
    """headers only carry ASCII; the body holds the reason as it was typed"""
    return " ".join(text.encode("ascii", "replace").decode("ascii").split())[:250]


# --------------------------------------------------------------------------- #
# what the buttons do
# --------------------------------------------------------------------------- #


class Reviewer(FamilyActions):
    """applies the user's decisions, one at a time"""

    def __init__(self, tree, delays=READ_BACK_DELAYS):
        self.tree = tree
        self.delays = delays
        self._lock = threading.Lock()

    def act(self, action, pid, shown, form):
        """carry out one button press and return the proposal

        :param shown: revision of the proposal the user was looking at
        """
        handler = {
            "submit": self._submit,
            "reject": self._reject,
            "undo": self._undo,
            "check": self._check,
            "redraft": self._redraft,
        }.get(action)
        if handler is None:
            raise ProposalError("Unknown action.")
        with self._lock:
            proposal = proposals.load(pid)
            # covers a second click, a second tab and an out of date page
            if not hmac.compare_digest(
                proposals.revision(proposal).encode(), shown.encode()
            ):
                raise ProposalError("This page was out of date. Look again, then decide.")
            proposal["message"] = ""
            handler(proposal, form)
            return proposal

    @staticmethod
    def _need(proposal, *statuses):
        if proposal["status"] not in statuses:
            raise ProposalError("That is not possible for this edit any more.")

    @staticmethod
    def _set(proposal, status, message=""):
        proposal["status"], proposal["message"] = status, message
        proposals.save(proposal)

    def _path(self, proposal):
        return "/platform/tree/persons/%s" % proposal["person"]["id"]

    def _submit(self, proposal, form):
        self._need(proposal, "draft")
        # what is on the screen is what gets sent, including the user's changes
        for key in proposals.field_names(proposal):
            proposal["new"][key] = proposals.tidy_field(proposal, form.get(key))
        if proposal["what"] == "source":
            proposal["tags"] = [
                t["key"]
                for t in proposal.get("taggable", [])
                if form.get("tag-" + t["key"]) == "yes"
            ]
        proposal["reason"] = proposals.tidy(form.get("reason"))
        proposals.save(proposal)  # keep what was typed if a lookup fails below
        others = proposal.get("editors", {}).get("others")
        if others and form.get("others_ok") != "yes":
            self._set(proposal, "draft", "Confirm that you looked at the other people's edits.")
            return
        if proposal["what"] == "family":
            self._submit_family(proposal, form)
            return

        person = self.tree.read(proposal["person"]["id"])
        entry = self._entry(proposal)
        if proposals.fingerprint(person) != proposal["fingerprint"] or (
            entry and proposals.entry_state(proposal["what"], entry) != proposal["base"]
        ):
            proposals.snapshot(proposal, person, entry)
            self._set(
                proposal,
                "draft",
                "Not sent: this person was changed on FamilySearch since the draft "
                "was made. The current values below are now up to date, so compare "
                "them again.",
            )
            return
        try:
            proposals.check(proposal, person)
        except ProposalError as exc:
            self._set(proposal, "draft", "Not sent: %s" % exc)
            return

        if proposals.is_entry_edit(proposal):
            self._submit_entry(proposal)
            return
        if proposal["what"] == "source":
            before = self.tree.sources(person["id"])
            url = proposals.source_url(proposal)
            if url and any(s.get("about") == url for s in before.values()):
                self._set(proposal, "draft", "Not sent: that source is already attached.")
                return
            if proposal.get("file"):
                proposals.read_file(proposal)  # stops here if the copy was altered
                memories = self.tree.memories(person["id"])
                proposal["memories_before"] = sorted(memories)
                if proposal.get("memory_id") not in memories:  # deleted since
                    proposal.pop("memory_id", None)
        elif proposal["what"] == "memory":
            proposals.read_file(proposal)  # stops here if the copy was altered
            before = self.tree.memories(person["id"])
        else:
            before = proposals.conclusion_ids(person)
        if proposal.get("file") and not proposal.get("memory_id"):
            other = proposals.same_upload(proposal)
            if other and other["status"] != "draft":  # one of two drafts may go first
                self._set(
                    proposal,
                    "draft",
                    "Not sent: %s. FamilySearch refuses a second copy. Reject this draft and "
                    "ask Claude to draft it again without the file."
                    % proposals.describe_upload(other),
                )
                return
        proposal["ids_before"] = sorted(i for i in before if i)
        proposal.pop("created_id", None)
        # saved first: if this program dies now, the edit must not look unsent
        self._set(proposal, "unknown", "The outcome was not recorded. Check the result.")
        try:
            self._transmit(proposal)
        except requests.RequestException as exc:
            self._confirm(proposal, "no answer (%s)" % type(exc).__name__)
        except Refused as exc:
            note = self._discard_source(proposal) + self._image_note(proposal)
            self._set(proposal, "failed", "FamilySearch refused the edit: %s%s" % (exc, note))
        else:
            self._confirm(proposal, None)

    def _entry(self, proposal):
        """the source or memory that the proposal changes, as it is now"""
        if not proposals.is_entry_edit(proposal):
            return None
        fid, target = proposal["person"]["id"], proposal["target"]
        if proposal["what"] == "memory":
            entry = self.tree.memories(fid).get(target)
        else:
            attached = self.tree.sources(fid).values()
            entry = next((s for s in attached if s["id"] == target), None)
        if entry is None:
            raise ProposalError("It is no longer attached to this person.")
        return entry

    def _submit_entry(self, proposal):
        """change the text of a source or memory, and the tags of a source"""
        self._set(proposal, "unknown", "The outcome was not recorded. Check the result.")
        wanted = proposals.wanted_state(proposal)
        problem = self._send_entry(proposal, proposal["base"], wanted, proposal["reason"])
        self._judge_entry(proposal, self._wait_for_entry(proposal, wanted), problem)

    def _send_entry(self, proposal, now, wanted, reason):
        """send what differs between two states, and return what went wrong"""
        target = quote(proposal["target"], safe="")
        if wanted["fields"] != now["fields"]:
            memory = proposal["what"] == "memory"
            kind = "memories/memories" if memory else "sources/descriptions"
            problem = self._try_send(
                "POST",
                "/platform/%s/%s" % (kind, target),
                reason,
                proposals.entry_body(proposal, wanted["fields"], reason),
            )
            if problem:
                return problem
        if wanted.get("tags") != now.get("tags"):
            address = "%s/platform/sources/descriptions/%s" % (API, target)
            body = proposals.source_reference_body(proposal, address, wanted["tags"], reason)
            return self._try_send("POST", self._path(proposal), reason, body)
        return ""

    def _wait_for_entry(self, proposal, wanted):
        """read the entry until it is as wanted, and return its last state"""
        state = None
        for delay in self.delays:
            time.sleep(delay)
            try:
                state = proposals.entry_state(proposal["what"], self._entry(proposal))
            except ProposalError:
                continue
            if state == wanted:
                break
        return state

    def _judge_entry(self, proposal, state, problem):
        """compare what is on FamilySearch now with what was approved"""
        wanted = proposals.wanted_state(proposal)
        because = ": " + problem if problem else ""
        if state is None:
            message = "The result could not be read%s. Check it again." % because
            self._set(proposal, "unknown", message)
        elif state == proposal["base"]:
            # a lost request may still arrive, but a refusal is final
            self._set(
                proposal,
                "failed" if problem.startswith("HTTP ") else "unknown",
                "Nothing was changed on FamilySearch%s." % because,
            )
        else:
            proposal["saved_as"], proposal["after"] = proposal["target"], state
            proposal["submitted"] = time.time()
            message = "Saved, and confirmed by reading it back."
            if state != wanted:
                message = "Not saved as approved%s. What differs: %s." % (
                    because,
                    ", ".join(differences(state, wanted)),
                )
            self._set(proposal, "done", message)

    def _undo_entry(self, proposal):
        """put the previous text and tags back"""
        before = proposal["base"]
        now = proposals.entry_state(proposal["what"], self._entry(proposal))
        if now != proposal["after"]:
            self._set(proposal, "done", "Not undone: it was changed again after your edit.")
            return
        problem = self._send_entry(proposal, now, before, "Undoing my earlier edit")
        state = self._wait_for_entry(proposal, before)
        if state == before:
            self._set(proposal, "undone", "Undone, and confirmed by reading it back.")
            return
        left = "unknown, as it could not be read"
        if state:
            left = ", ".join(differences(state, before))
            proposal["after"] = state  # so that the undo can be tried again
        self._set(
            proposal,
            "done",
            "Not fully undone%s. What still differs: %s."
            % (": " + problem if problem else "", left),
        )

    def _transmit(self, proposal):
        """send what the user approved"""
        path, reason = self._path(proposal), proposal["reason"]
        if proposal["what"] == "source":
            if proposal.get("file") and not proposal.get("memory_id"):
                proposal["memory_id"] = self._upload(proposal)
                proposals.save(proposal)
                self._await_image(proposal)
            # a source exists by itself first, and is then attached
            created = self.tree.send(
                "POST",
                "/platform/sources/descriptions",
                reason,
                proposals.source_body(proposal),
            )
            if not created:
                raise Refused("it did not say where the new source is")
            proposal["created_id"] = created
            proposals.save(proposal)
            address = "%s/platform/sources/descriptions/%s" % (API, quote(created, safe=""))
            self.tree.send(
                "POST",
                path,
                reason,
                proposals.source_reference_body(
                    proposal, address, proposal.get("tags", []), reason
                ),
            )
        elif proposal["what"] == "memory":
            proposal["created_id"] = self._upload(proposal)
            proposals.save(proposal)
        else:
            body = proposals.body(proposal, proposals.edited(proposal), reason)
            self.tree.send("POST", path, reason, body)

    def _upload(self, proposal):
        """send the file as a memory of the person, and return its number"""
        query = urlencode(proposals.upload_details(proposal))
        return self.tree.send(
            "POST",
            "%s/memories?%s" % (self._path(proposal), query),
            proposal["reason"],
            media=(proposals.read_file(proposal), proposal["file"]["mime"]),
        )

    def _find_image(self, proposal):
        """look the uploaded file of a source up among the person's memories"""
        found = self.tree.memories(proposal["person"]["id"])
        if proposal.get("memory_id") not in found:
            proposal["memory_id"] = self._new_memory(
                found, proposal["memories_before"], proposal["new"]["title"]
            )
        return proposal["memory_id"]

    def _await_image(self, proposal):
        """read the number back: the source must not link to a missing page"""
        sent = proposal["memory_id"]
        for delay in self.delays:
            time.sleep(delay)
            try:
                if self._find_image(proposal) and proposals.artifact_url(proposal):
                    proposals.save(proposal)
                    return
            except ProposalError:
                continue
        proposal["memory_id"] = sent
        raise Refused("the uploaded file did not show up among the person's memories")

    @staticmethod
    def _new_memory(found, before, title):
        """ID of a memory with this title that was not there before, or None"""
        for mid, memory in found.items():
            titles = [t.get("value") for t in memory.get("titles", [])]
            if mid not in before and title in titles:
                return mid
        return None

    @staticmethod
    def _image_note(proposal):
        """what to add to a message if the file was uploaded without its source"""
        if proposal["what"] != "source" or not proposals.artifact_url(proposal):
            return ""
        return (
            " The file was uploaded, and is among this person's memories (link below). "
            "Submitting this again uses it instead of uploading a second copy."
        )

    def _discard_source(self, proposal):
        """remove a source that was created but could not be attached"""
        created = proposal.get("created_id")
        if proposal["what"] != "source" or not created:
            return ""
        path = "/platform/sources/descriptions/%s" % quote(created, safe="")
        if self._try_send("DELETE", path, "Could not be attached"):
            return " The unattached source may still be in your Source Box."
        proposal.pop("created_id")
        return ""

    def _find(self, proposal):
        """(ID of the saved edit, its entry), or (None, None) if it is not there"""
        fid, before = proposal["person"]["id"], proposal["ids_before"]
        created = proposal.get("created_id")
        if proposal["what"] == "source":
            for ref, source in self.tree.sources(fid).items():
                if created and source.get("id") == created:
                    proposal["untagged"] = [
                        k for k in proposal.get("tags", []) if k not in source["tags"]
                    ]
                    return ref, None
            return None, None
        if proposal["what"] == "memory":
            found = self.tree.memories(fid)
            if created in found:
                return created, None
            # no usable ID came back: look for a new one with our title
            return self._new_memory(found, before, proposal["new"]["title"]), None
        person = self.tree.read(fid)
        saved = proposals.find_saved(proposal, person, before)
        return saved, proposals.conclusion(person, saved)

    @staticmethod
    def _record(proposal, saved, entry):
        """remember the saved entry, so an undo can tell if it changed since"""
        proposal["saved_as"] = saved
        proposal["submitted"] = time.time()
        proposal["after"] = proposals.comparable(entry) if entry else None

    @staticmethod
    def _tag_note(proposal):
        """what to add to the message if FamilySearch dropped some tags"""
        lost = proposals.tag_labels(proposal, proposal.get("untagged", []))
        if not lost:
            return ""
        return " But it is not tagged with: %s. Add that on FamilySearch." % "; ".join(lost)

    def _confirm(self, proposal, problem):
        """look at the record until the edit shows up"""
        for delay in self.delays:
            time.sleep(delay)
            try:
                saved, entry = self._find(proposal)
            except ProposalError:
                continue
            if saved:
                self._record(proposal, saved, entry)
                note = self._tag_note(proposal)
                self._set(proposal, "done", "Saved, and confirmed by reading it back." + note)
                return
        self._set(
            proposal,
            "unknown",
            "The new values could not be found on FamilySearch%s. Check the person's "
            "page before trying again." % (": " + problem if problem else ""),
        )

    def _check(self, proposal, _form):
        self._need(proposal, "unknown")
        if proposal["what"] == "family":
            self._check_family(proposal)
            return
        if proposals.is_entry_edit(proposal):
            state = proposals.entry_state(proposal["what"], self._entry(proposal))
            if state == proposal["base"]:
                self._set(proposal, "failed", "This edit is not on FamilySearch.")
            else:
                self._judge_entry(proposal, state, "")
            return
        saved, entry = self._find(proposal)
        if saved:
            self._record(proposal, saved, entry)
            note = self._tag_note(proposal)
            self._set(proposal, "done", "Found on FamilySearch: the edit was saved." + note)
        else:
            if proposal["what"] == "source" and proposal.get("file"):
                self._find_image(proposal)  # the answer to the upload may be lost
            note = self._discard_source(proposal) + self._image_note(proposal)
            self._set(proposal, "failed", "This edit is not on FamilySearch." + note)

    def _redraft(self, proposal, _form):
        self._need(proposal, "failed")
        if proposal["what"] == "family":
            family.refresh(proposal, self._reader())
            self._set(proposal, "draft", "Compared with FamilySearch again.")
            return
        person = self.tree.read(proposal["person"]["id"])
        proposals.snapshot(proposal, person, self._entry(proposal))
        self._set(proposal, "draft", "Compared with FamilySearch again.")

    def _reject(self, proposal, _form):
        self._need(proposal, "draft", "failed")
        left = proposal["what"] == "source" and proposals.artifact_url(proposal)
        note = "The uploaded file is still among this person's memories (link below)."
        self._set(proposal, "rejected", note if left else "")

    def _undo(self, proposal, _form):
        self._need(proposal, "done")
        if not can_undo(proposal):
            raise ProposalError("This edit has to be undone on FamilySearch.")
        if proposal["what"] == "family":
            self._undo_family(proposal)
            return
        if proposals.is_entry_edit(proposal):
            self._undo_entry(proposal)
            return
        if proposals.is_attachment(proposal):
            self._undo_attachment(proposal)
            return
        person = self.tree.read(proposal["person"]["id"])
        saved = proposals.conclusion(person, proposal["saved_as"])
        if saved is None or proposals.comparable(saved) != proposal["after"]:
            self._set(
                proposal,
                "done",
                "Not undone: this entry was changed again after your edit.",
            )
            return
        reason = "Undoing my earlier edit"
        path, body, method = self._path(proposal), None, "DELETE"
        if proposal["base"]:
            item = proposals.original(proposal)
            item["id"] = proposal["saved_as"]
            method, body = "POST", proposals.body(proposal, item, reason)
        else:
            path += "/conclusions/%s" % proposal["saved_as"]
        problem = self._try_send(method, path, reason, body)
        for delay in self.delays:
            time.sleep(delay)
            try:
                person = self.tree.read(proposal["person"]["id"])
            except ProposalError:
                continue
            now = proposals.conclusion(person, proposal["saved_as"])
            fields = proposals.fields_of(now, proposal["form"] or 0) if now else None
            if fields == proposal["old"]:
                self._set(proposal, "undone", "Undone, and confirmed by reading it back.")
                return
        self._set(
            proposal,
            "done",
            "The undo could not be confirmed%s. Check the person's page."
            % (": " + problem if problem else ""),
        )

    def _try_send(self, method, path, reason, body=None):
        """send once and return what went wrong, if anything"""
        try:
            self.tree.send(method, path, reason, body)
        except Refused as exc:
            return str(exc)
        except requests.RequestException as exc:
            return "no answer (%s)" % type(exc).__name__
        return ""

    def _undo_attachment(self, proposal):
        """detach a source, or delete an uploaded memory"""
        fid, saved = proposal["person"]["id"], quote(proposal["saved_as"], safe="")
        if proposal["what"] == "source":
            listing, message = self.tree.sources, "Detached. It stays in your Source Box."
            if proposals.artifact_url(proposal):
                message += " The uploaded file stays among the person's memories."
            path = "%s/source-references/%s" % (self._path(proposal), saved)
        else:
            listing, message = self.tree.memories, "The memory was deleted."
            path = "/platform/memories/memories/%s" % saved
        problem = self._try_send("DELETE", path, "Undoing my earlier edit")
        for delay in self.delays:
            time.sleep(delay)
            try:
                if proposal["saved_as"] not in listing(fid):
                    self._set(proposal, "undone", message)
                    return
            except ProposalError:
                continue
        self._set(
            proposal,
            "done",
            "The undo could not be confirmed%s. Check the person's page."
            % (": " + problem if problem else ""),
        )


def differences(state, wanted):
    """the parts of two entry states that are not the same"""
    found = [k for k, v in wanted["fields"].items() if state["fields"][k] != v]
    if state.get("tags") != wanted.get("tags"):
        found.append("what it is tagged with")
    if state["coverage"] != wanted["coverage"]:
        found.append("its date or place")
    return found


def can_undo(proposal):
    """removing a death could turn a deceased person back into a living one"""
    added = not proposal["base"]
    label = proposals.type_label(proposal["type"])
    return not (added and label in proposals.DEATH_FACTS)


# --------------------------------------------------------------------------- #
# the page
# --------------------------------------------------------------------------- #

STYLE = """
:root{color-scheme:light dark;--bg:#f6f7f5;--card:#fff;--ink:#1d2320;--dim:#5d6862;
--line:#d6dcd8;--go:#1f6b45;--warn:#8a4b00;--warnbg:#fff3df;--new:#e9f5ee}
@media(prefers-color-scheme:dark){:root{--bg:#151917;--card:#1e2421;--ink:#e8edea;
--dim:#a0aca5;--line:#38413c;--go:#2f8a5b;--warn:#ffc67a;--warnbg:#3a2a12;--new:#1d3327}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 system-ui,"Segoe UI",sans-serif}main{max-width:860px;margin:auto;padding:24px 16px 64px}
h1{font-size:1.5rem;margin:0 0 4px}h2{font-size:1.1rem;margin:32px 0 8px}h3{font-size:1.1rem;margin:0}
p{margin:8px 0}.dim{color:var(--dim)}a{color:inherit}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin:14px 0}
table{width:100%;border-collapse:collapse;margin:12px 0;table-layout:fixed}
th,td{text-align:left;padding:8px;border-top:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th:first-child{width:120px}th{font-weight:600;color:var(--dim);font-size:.9rem}
.changed{background:var(--new)}
select{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);
border-radius:6px;padding:6px 8px}ul{margin:6px 0;padding-left:20px}li{margin:4px 0}
ins{text-decoration:none;font-weight:600}.family th:first-child{width:50%}
.family td{font-size:.95rem}summary{cursor:pointer;margin:6px 0}
input[type=text],textarea{width:100%;font:inherit;color:inherit;background:var(--bg);
border:1px solid var(--line);border-radius:6px;padding:6px 8px}
textarea{min-height:60px;resize:vertical}label.block{display:block;margin:12px 0 4px;font-weight:600}
fieldset{border:1px solid var(--line);border-radius:6px;margin:12px 0;padding:8px 12px}
legend{font-weight:600;padding:0 4px}fieldset label{display:block;margin:4px 0;overflow-wrap:anywhere}
.warn{background:var(--warnbg);color:var(--warn);border-radius:6px;padding:8px 12px;margin:10px 0}
.quote{white-space:pre-wrap;overflow-wrap:anywhere;border-left:3px solid var(--line);padding-left:12px}
button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid var(--line);
background:var(--card);color:inherit;cursor:pointer;margin:10px 8px 0 0}
button.go{background:var(--go);border-color:var(--go);color:#fff;font-weight:600}
.preview{max-width:100%;max-height:420px;display:block;border-radius:6px;margin:10px 0}
.story{max-height:420px;overflow:auto}
:focus-visible{outline:2px solid var(--go);outline-offset:2px}
"""

SCRIPT = """
document.addEventListener('submit',function(e){
  var b=e.submitter;
  if(b&&b.dataset.confirm&&!confirm(b.dataset.confirm)){e.preventDefault();return;}
  setTimeout(function(){document.querySelectorAll('button').forEach(function(x){x.disabled=true;});
    if(b)b.textContent='Working, please wait...';},0);
});
"""

STATUS = {
    "draft": "Waiting for you",
    "unknown": "Outcome unknown",
    "failed": "Not saved",
    "done": "Saved on FamilySearch",
    "undone": "Undone",
    "rejected": "Rejected",
}

LABELS = {"url": "Web address"}

esc = html.escape


def button(action, label, confirm="", primary=False):
    return '<button name="action" value="%s"%s%s>%s</button>' % (
        action,
        ' class="go"' if primary else "",
        ' data-confirm="%s"' % esc(confirm) if confirm else "",
        esc(label),
    )


def card(proposal, csrf):
    person, status = proposal["person"], proposal["status"]
    draft = status == "draft"
    label = proposals.type_label(proposal["type"])
    if proposals.is_name(proposal):
        label += " (%s)" % proposal.get("language", "")
    heading = "%s %s" % ("Change" if proposal["target"] else "Add", label)
    if proposal["what"] == "family":
        heading = proposal["type"]
    out = ['<form class="card" method="post" action="/act">']
    out.append('<input type="hidden" name="csrf" value="%s">' % esc(csrf))
    out.append('<input type="hidden" name="id" value="%s">' % esc(proposal["id"]))
    shown = proposals.revision(proposal)
    out.append('<input type="hidden" name="shown" value="%s">' % shown)
    out.append("<h3>%s</h3>" % esc(heading))
    url = "https://www.familysearch.org/tree/person/details/" + person["id"]
    out.append(
        '<p><a href="%s" target="_blank" rel="noopener noreferrer">%s (%s)</a> '
        '<span class="dim">%s &middot; %s</span></p>'
        % (
            esc(url),
            esc(person["name"]),
            esc(person["id"]),
            "living, private" if person.get("living") else "deceased, public",
            esc(STATUS.get(status, status)),
        )
    )
    if proposal["message"]:
        out.append('<p class="warn" role="status">%s</p>' % esc(proposal["message"]))

    if proposal.get("file"):
        out.append(preview(proposal))
    address = proposals.artifact_url(proposal)
    if address:
        out.append(
            '<p><a href="%s" target="_blank" rel="noopener noreferrer">The uploaded file '
            "on FamilySearch</a></p>" % esc(address)
        )
    attachment = proposals.is_attachment(proposal) and not proposal["target"]
    if proposals.is_entry_edit(proposal):
        out.append(sharing(proposal))
    if proposal["what"] == "family":
        out.append(family_review.body(proposal))
    else:
        out.append(table(proposal, attachment))
    if proposal["what"] == "source":
        out.append(tags(proposal))

    out.append(supporting(proposal))

    if draft:
        field = "reason-" + proposal["id"]
        out.append('<label class="block" for="%s">Reason (shown on FamilySearch)</label>' % field)
        out.append(
            '<textarea id="%s" name="reason">%s</textarea>' % (field, esc(proposal["reason"]))
        )
    else:
        out.append("<p><strong>Reason:</strong> %s</p>" % esc(proposal["reason"]))
    out.append("<p><strong>Evidence given with the draft</strong> (not verified)</p>")
    out.append('<p class="quote">%s</p>' % (esc(proposal["evidence"]) or "None given."))

    if draft:
        out.append(editors(proposal))
        question = "Change %s (%s) on FamilySearch now?" % (person["name"], person["id"])
        if proposal["what"] == "source" and proposal.get("file"):
            question = "Upload this file to %s (%s) and attach the source now?" % (
                person["name"],
                person["id"],
            )
        if proposal["what"] == "family":
            question = family_review.question(proposal)
        out.append(
            button(
                "submit",
                "Submit to FamilySearch",
                question,
                primary=True,
            )
        )
        out.append(button("reject", "Reject"))
    elif status == "unknown":
        out.append(button("check", "Check the result"))
    elif status == "failed":
        out.append(button("redraft", "Back to review"))
        out.append(button("reject", "Reject"))
    elif status == "done" and can_undo(proposal):
        family_undo = {
            "add": "Delete the added person again, and put the family back as it was?",
            "delete": "Restore this person and their family links?",
        }
        question = family_undo.get(proposal.get("action")) or {
            "source": "Detach this source from the person?",
            "memory": "Delete this memory from FamilySearch? Its comments go too.",
        }.get(proposal["what"] if attachment else "", "Put the previous value back?")
        out.append(button("undo", "Undo this edit", question))
    out.append("</form>")
    return "".join(out)


def table(proposal, attachment):
    """the values that can be edited, next to the current ones if there are any"""
    draft, out = proposal["status"] == "draft", []
    before = "Current" if draft else "Before"
    editable = draft and not proposal.get("read_only")
    after = "New (you can edit this)" if editable else "New"
    if attachment:
        out.append("<table>")
    else:
        out.append("<table><tr><th></th><th>%s</th><th>%s</th></tr>" % (before, after))
    for key in proposals.field_names(proposal):
        old, new = (proposal["old"] or {}).get(key, ""), proposal["new"][key]
        cell = esc(new) or '<span class="dim">empty</span>'
        if draft and proposal.get("read_only"):
            # sent along unchanged, because the form always holds every field
            cell += '<input type="hidden" name="%s" value="%s">' % (key, esc(new))
        elif draft and key in ("citation", "notes", "description"):
            cell = '<textarea name="%s" aria-label="New %s">%s</textarea>' % (
                key,
                key,
                esc(new),
            )
        elif draft:
            cell = '<input type="text" name="%s" value="%s" aria-label="New %s">' % (
                key,
                esc(new),
                key,
            )
        if attachment:
            heading = LABELS.get(key, key.capitalize())
            out.append("<tr><th>%s</th><td>%s</td></tr>" % (heading, cell))
            continue
        out.append(
            "<tr%s><th>%s</th><td>%s</td><td>%s</td></tr>"
            % (
                ' class="changed"' if old != new else "",
                LABELS.get(key, key.capitalize()),
                esc(old) or '<span class="dim">empty</span>',
                cell,
            )
        )
    out.append("</table>")
    return "".join(out)


def tags(proposal):
    """the details of the person that the source is said to support"""
    chosen = proposal.get("tags", [])
    if proposal["status"] != "draft":
        text = "; ".join(proposals.tag_labels(proposal, chosen)) or "nothing in particular"
        return "<p><strong>Tagged as supporting:</strong> %s</p>" % esc(text)
    tagged = (proposal["base"] or {}).get("tags", [])
    out = ["<fieldset><legend>Tick what this source supports</legend>"]
    for tag in proposal.get("taggable", []):
        out.append(
            '<label><input type="checkbox" name="tag-%s" value="yes"%s> %s%s</label>'
            % (
                esc(tag["key"]),
                " checked" if tag["key"] in chosen else "",
                esc(tag["label"]),
                ' <span class="dim">(tagged now)</span>' if tag["key"] in tagged else "",
            )
        )
    out.append("</fieldset>")
    return "".join(out)


def sharing(proposal):
    """who else is affected by a change to an existing source or memory"""
    out, others = [], proposal.get("shared", 0)
    if proposal["what"] == "memory":
        out.append("This changes the memory for everyone it is attached to.")
    elif others and not proposal.get("read_only"):
        out.append(
            "This source is also attached to %d other %s. A change to its title, address, "
            "citation or notes shows on all of them. The tags below are only for this "
            "person." % (others, "person or couple" if others == 1 else "people or couples")
        )
    if proposal.get("foreign"):
        out.append("Somebody else added it.")
    if proposal.get("read_only") and proposal["what"] == "source":
        out.append("FamilySearch does not let its text be edited, only the tags.")
    if not out or proposal["status"] != "draft":
        return ""
    return '<p class="warn">%s</p>' % esc(" ".join(out))


def supporting(proposal):
    """warn that sources keep their tags when the entry they support changes"""
    titles = proposal.get("supporting")
    if not titles or proposal["status"] not in ("draft", "done"):
        return ""
    address = "https://www.familysearch.org/tree/person/sources/" + proposal["person"]["id"]
    return (
        '<div class="warn">When this was drafted, these sources were tagged as supporting '
        "this entry. They stay tagged after the change. Untag any that do not state the new "
        "value: ask Claude to draft that, or use the "
        '<a href="%s" target="_blank" rel="noopener noreferrer">person\'s Sources page</a>.'
        "<ul>%s</ul></div>"
        % (esc(address), "".join("<li>%s</li>" % esc(t) for t in titles))
    )


def preview(proposal):
    """the stored copy, which is exactly what would be uploaded"""
    info = proposal["file"]
    address = "/file?id=" + proposal["id"]
    size = "%d KB" % max(1, info["size"] // 1024)
    try:
        data = proposals.read_file(proposal)
    except ProposalError as exc:
        return '<p class="warn">%s</p>' % esc(str(exc))
    out = []
    if info["mime"].startswith("image/"):
        out.append('<img class="preview" src="%s" alt="The file to upload">' % address)
    elif info["mime"] == "text/plain":
        text = data.decode("utf-8")
        out.append('<p class="quote story" tabindex="0">%s</p>' % esc(text))
    else:
        out.append(
            '<p><a href="%s" target="_blank" rel="noopener">Open the file</a></p>' % address
        )
    origin = info["origin"] or "text written with the draft"
    out.append('<p class="dim">%s, %s, from %s</p>' % (esc(info["mime"]), size, esc(origin)))
    if proposal["status"] == "draft":
        if proposal["what"] == "source":
            out.append(
                "<p>This file is added to the person's memories first, with the title and "
                "citation below, and the source then links to it.</p>"
            )
        out.append(
            '<p class="warn">Check that you may share this and that nobody living in it '
            "would mind: other people may be able to see it. The file is sent as it is, "
            "including any location stored in a photo.</p>"
        )
    return "".join(out)


def editors(proposal):
    info = proposal.get("editors") or {}
    last, others = info.get("last_change") or {}, info.get("others") or []
    out = []
    if last:
        out.append(
            '<p class="dim">When drafted, the last change was: %s, %s, by %s.</p>'
            % tuple(esc(last.get(k, "unknown")) for k in ("change", "date", "by"))
        )
    if others:
        names = ", ".join(others[:8]) + (" and others" if len(others) > 8 else "")
        out.append(
            '<p class="warn">Other people have edited this person: %s.<br><label>'
            '<input type="checkbox" name="others_ok" value="yes"> I have looked at '
            "their edits and still want to make this change</label></p>" % esc(names)
        )
    elif info.get("partial"):
        out.append('<p class="dim">Only the most recent history was checked.</p>')
    return "".join(out)


def page(items, csrf, nonce, error=""):
    groups = (
        ("To review", [p for p in items if p["status"] in ("draft", "unknown", "failed")]),
        ("Finished", [p for p in items if p["status"] in ("done", "undone", "rejected")]),
    )
    out = [
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Review tree edits</title><style nonce="%s">%s</style></head><body><main>'
        "<h1>Review tree edits</h1>"
        '<p class="dim">Nothing reaches FamilySearch until you press Submit. Reload '
        "this page to see new drafts.</p>" % (nonce, STYLE)
    ]
    if error:
        out.append('<p class="warn" role="alert">%s</p>' % esc(error))
    for title, group in groups:
        out.append("<h2>%s (%d)</h2>" % (title, len(group)))
        if not group:
            out.append('<p class="dim">Nothing here.</p>')
        out.extend(card(p, csrf) for p in group)
    out.append('</main><script nonce="%s">%s</script></body></html>' % (nonce, SCRIPT))
    return "".join(out)


# --------------------------------------------------------------------------- #
# the local web server
# --------------------------------------------------------------------------- #


class Server(ThreadingHTTPServer):
    # on Windows this would let a second copy share the port
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port, reviewer):
        super().__init__((HOST, port), Handler)
        self.reviewer = reviewer
        self.origin = "http://%s:%d" % (HOST, self.server_address[1])
        self.key = secrets.token_urlsafe(32)  # in the link that is opened
        self.cookie = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.error = ""

    @property
    def link(self):
        return "%s/?key=%s" % (self.origin, self.key)


class Handler(BaseHTTPRequestHandler):
    server_version = "review"

    def log_message(self, *args):
        """stay quiet: the request lines would show the key"""

    def _reply(self, status, text="", headers=(), mime="text/html; charset=utf-8"):
        nonce = secrets.token_urlsafe(16)
        data = text(nonce) if callable(text) else text
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'nonce-%s'; script-src 'nonce-%s'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'" % (nonce, nonce),
        )
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _cookie_name(self):
        return "review_%d" % self.server.server_address[1]

    def _allowed(self):
        """the request is for this address and comes from the opened link"""
        if "http://" + self.headers.get("Host", "") != self.server.origin:
            return False
        found = SimpleCookie(self.headers.get("Cookie", "")).get(self._cookie_name())
        return bool(found) and hmac.compare_digest(
            found.value.encode(), self.server.cookie.encode()
        )

    def do_GET(self):  # pylint: disable=invalid-name
        url = urlparse(self.path)
        key = parse_qs(url.query).get("key", [""])[0]
        if "http://" + self.headers.get("Host", "") == self.server.origin and (
            key and hmac.compare_digest(key.encode(), self.server.key.encode())
        ):
            cookie = "%s=%s; HttpOnly; SameSite=Strict; Path=/" % (
                self._cookie_name(),
                self.server.cookie,
            )
            self._reply(303, headers=[("Set-Cookie", cookie), ("Location", "/")])
        elif not self._allowed():
            self._reply(403, "Open the link that review.py printed in the terminal.")
        elif url.path == "/file":
            try:
                proposal = proposals.load(parse_qs(url.query).get("id", [""])[0])
                self._reply(200, proposals.read_file(proposal), mime=proposal["file"]["mime"])
            except ProposalError as exc:
                self._reply(404, esc(str(exc)))
        elif url.path != "/":
            self._reply(404, "Not found.")
        else:
            error, self.server.error = self.server.error, ""
            items = proposals.load_all()
            self._reply(200, lambda nonce: page(items, self.server.csrf, nonce, error))

    def do_POST(self):  # pylint: disable=invalid-name
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_FORM:
            self.close_connection = True
            self._reply(400, "Bad request.")
            return
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        if (
            not self._allowed()
            or self.headers.get("Origin") != self.server.origin
            or not hmac.compare_digest(form.get("csrf", "").encode(), self.server.csrf.encode())
        ):
            self._reply(403, "Open the link that review.py printed in the terminal.")
            return
        try:
            self.server.reviewer.act(
                form.get("action"), form.get("id"), form.get("shown", ""), form
            )
        except ProposalError as exc:
            self.server.error = str(exc)
        self._reply(303, headers=[("Location", "/")])


def main():
    parser = argparse.ArgumentParser(description="Review and submit drafted tree edits")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="only print the link")
    args = parser.parse_args()
    try:
        server = Server(args.port, Reviewer(Tree()))
    except OSError as exc:
        return "Cannot use port %d (%s). Is review.py already running?" % (args.port, exc)
    print("Review page: %s\nKeep that link to yourself. Press Ctrl+C to stop." % server.link)
    sys.stdout.flush()
    if not args.no_browser:
        webbrowser.open(server.link)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
