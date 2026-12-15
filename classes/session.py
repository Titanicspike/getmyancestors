# global imports
import getpass
import os
import random
import re
import sys
import threading
import time
from collections import deque
from urllib.parse import urlparse, parse_qs
import webbrowser

import requests
from fake_useragent import UserAgent

from requests_ratelimiter import LimiterAdapter

# local imports
from classes import credentials
from classes.logs import Log, DEBUG, INFO
from classes.translation import translations

DEFAULT_CLIENT_ID = "a02j000000KTRjpAAH"
DEFAULT_REDIRECT_URI = "https://misbach.github.io/fs-auth/index_raw.html"

# how many times an authentication step may fail before giving up
MAX_LOGIN_ATTEMPTS = 3

# how many times a single request may ask for a new access token before
# giving up: an expired token needs one, a token FamilySearch keeps refusing
# needs none, and looping on it forever would hang a download
MAX_RELOGIN_ATTEMPTS = 3

# how many times a request may time out, lose its connection or get a server
# error before it is skipped. The wait between tries doubles up to
# MAX_RETRY_DELAY, and so does the read timeout, so that a session with a very
# short timeout (the GUI uses 1 s) does not give up on a merely slow answer
MAX_REQUEST_ATTEMPTS = 8
MAX_RETRY_DELAY = 60  # seconds

# FamilySearch throttles per user account on *server processing time* per
# window (their documented example: 18 s of processing per 1 minute), and
# reports each request's cost in the X-PROCESSING-TIME header (milliseconds).
# See https://developers.familysearch.org/main/docs/throttling
DEFAULT_BUDGET_MS = 25000  # processing time we allow ourselves per window
BUDGET_WINDOW = 60  # seconds
MIN_BUDGET_MS = 3000  # floor when 429s keep shrinking the budget
DEFAULT_RATE_LIMIT = 20  # hard ceiling on requests per second, all threads
DEFAULT_MAX_THREADS = 8  # concurrent requests
INITIAL_BACKOFF = 5  # seconds to pause after a 429 without Retry-After
MAX_BACKOFF = 120
INITIAL_COST_ESTIMATE = 200.0  # ms charged for an in-flight request

# path segments that name a sub-resource of a FamilySearch object: these are
# the calls worth telling apart, because each one is made per person. The
# collection names ("persons", "couples") are deliberately absent: they say
# which object is being fetched, not what is being asked of it.
SUB_RESOURCES = frozenset(
    {
        "notes",
        "changes",  # the change history, which the contributors come from
        "sources",
        "memories",
        "facts",
        "relationships",
        "portraits",
        "ordinances",
        "places",
        "links",
    }
)


class ProcessingBudget:
    """Sliding-window budget of FamilySearch server processing time.

    Every finished request is charged its X-PROCESSING-TIME. In-flight
    requests are charged a running average so eight threads cannot all start
    when only one request's worth of budget is left. ``acquire`` blocks until
    the spend over the last ``window`` seconds is below ``budget_ms``.
    """

    def __init__(self, budget_ms, window=BUDGET_WINDOW, log=None):
        self.max_budget_ms = float(budget_ms)
        self.budget_ms = float(budget_ms)
        self.window = window
        self.log = log or (lambda text: None)
        self._lock = threading.Lock()
        self._history = deque()  # (finish_time, cost_ms)
        self._spent_ms = 0.0
        self._inflight = 0
        self._avg_cost = INITIAL_COST_ESTIMATE
        # how many requests are parked in acquire() right now, and for how
        # long: this is what "nothing is happening" looks like from outside
        self._waiting = 0
        self._waited_ms = 0.0
        self._max_wait_ms = 0.0

    def _evict(self, now):
        while self._history and self._history[0][0] < now - self.window:
            self._spent_ms -= self._history.popleft()[1]
        if self._spent_ms < 0:
            self._spent_ms = 0.0

    def acquire(self):
        """block until there is budget for one more request"""
        # counted once per call, not once per loop iteration, so that a thread
        # polling every 50 ms is still one waiting request and not hundreds
        counted = False
        while True:
            with self._lock:
                now = time.time()
                self._evict(now)
                projected = self._spent_ms + self._inflight * self._avg_cost
                if projected + self._avg_cost <= self.budget_ms or (
                    self._inflight == 0 and not self._history
                ):
                    self._inflight += 1
                    if counted:
                        self._waiting -= 1
                    return
                if self._history:
                    wait = self._history[0][0] + self.window - now
                else:
                    wait = 0.1
                wait = min(max(wait, 0.05), 1.0)
                # record that this thread had to sit and wait, so the GUI can
                # say why no request went out
                if not counted:
                    counted = True
                    self._waiting += 1
                self._waited_ms += wait * 1000
                self._max_wait_ms = max(self._max_wait_ms, wait * 1000)
            time.sleep(wait)

    def release(self, cost_ms=None):
        """record the cost of a finished request (None: use the estimate)"""
        with self._lock:
            self._inflight = max(0, self._inflight - 1)
            if cost_ms is None:
                cost_ms = self._avg_cost
            else:
                self._avg_cost = 0.9 * self._avg_cost + 0.1 * cost_ms
            now = time.time()
            self._history.append((now, cost_ms))
            self._spent_ms += cost_ms
            self._evict(now)

    def spent(self):
        with self._lock:
            self._evict(time.time())
            return self._spent_ms

    def snapshot(self):
        """everything a display needs to explain what the budget is doing

        :return: a dict of plain numbers, safe to read from another thread
        """
        with self._lock:
            self._evict(time.time())
            budget = self.budget_ms
            # the spend that has to come off the top for the window to roll
            freed = min(self._spent_ms, budget)
            return {
                "spent_ms": self._spent_ms,
                "budget_ms": budget,
                "max_budget_ms": self.max_budget_ms,
                "window": self.window,
                "percent": 0.0 if budget <= 0 else min(100.0, self._spent_ms * 100 / budget),
                "inflight": self._inflight,
                "waiting": self._waiting,
                "waited_ms": self._waited_ms,
                "max_wait_ms": self._max_wait_ms,
                "avg_cost_ms": self._avg_cost,
                # seconds until the oldest charge leaves the window, which is
                # when the threads start moving again
                "unblocks_in": max(
                    0.0, self._history[0][0] + self.window - time.time()
                ) if self._history else 0.0,
                "shrunk": budget < self.max_budget_ms,
                "headroom_ms": max(0.0, budget - freed),
            }

    def shrink(self):
        """a 429 got through: FamilySearch's real limit is below our budget"""
        with self._lock:
            new = max(MIN_BUDGET_MS, self.budget_ms * 0.75)
            if new < self.budget_ms:
                self.budget_ms = new
                self.log("Processing budget lowered to %d ms per %ds" % (new, self.window))

    def grow(self):
        """things have been quiet: creep back toward the configured budget"""
        with self._lock:
            new = min(self.max_budget_ms, self.budget_ms * 1.1)
            if new > self.budget_ms:
                self.budget_ms = new
                self.log("Processing budget raised to %d ms per %ds" % (new, self.window))


def request_kind(url):
    """label a FamilySearch URL by what it does, for the per-kind statistics

    The raw URLs carry IDs, so they cannot be grouped as they are. Reducing
    them to the shape of the path gives a handful of stable buckets ("notes",
    "persons", "media"...) instead of thousands of distinct keys.
    """
    path = urlparse(url).path
    if not path:
        return "unknown"
    parts = [p for p in path.split("/") if p]
    # drop a leading platform/service
    if parts and parts[0] in ("platform", "service"):
        parts = parts[1:]
    # an ID looks like ABCD-EF9; a trailing one is not a kind. These sit in the
    # middle of a path too, so strip them wherever they appear
    parts = [p for p in parts if not re.match(r"^[A-Z0-9]{4}-[A-Z0-9]{3}$", p)]
    if not parts:
        return "other"
    kind = parts[0]
    # a sub-resource is what actually costs: notes and changes are one
    # call each per person, on top of the person record itself. Take the
    # last one, so a deep path still lands on its most specific segment.
    for part in reversed(parts[1:]):
        if part in SUB_RESOURCES:
            return "%s/%s" % (kind, part)
    return kind


class CallStats:
    """Per-kind tally of what each sort of API call costs

    Answers "which calls eat the budget": for each kind of request, how many
    were made, how much server processing time they took in total and on
    average, and how long they took to come back.
    """

    def __init__(self, log=None, keep=200):
        self.log = log
        self.keep = keep
        self._lock = threading.Lock()
        self._kinds = {}  # kind -> [count, processing_ms, wall_ms, max_wall_ms]

    def record(self, kind, cost_ms, wall_ms):
        """add one finished request to its kind"""
        with self._lock:
            row = self._kinds.get(kind)
            if row is None:
                row = [0, 0.0, 0.0, 0.0]
                self._kinds[kind] = row
            row[0] += 1
            # a request with no X-PROCESSING-TIME still counts as time spent
            row[1] += cost_ms or 0.0
            row[2] += wall_ms
            row[3] = max(row[3], wall_ms)

    def snapshot(self, limit=8):
        """the costliest kinds, for a display

        :param limit: how many rows to return
        :return: a list of dicts, most expensive first
        """
        with self._lock:
            rows = [
                {
                    "kind": kind,
                    "count": row[0],
                    "processing_ms": row[1],
                    "avg_processing_ms": row[1] / row[0] if row[0] else 0.0,
                    "total_wall_ms": row[2],
                    "avg_wall_ms": row[2] / row[0] if row[0] else 0.0,
                    "max_wall_ms": row[3],
                }
                for kind, row in self._kinds.items()
            ]
        # by total processing time: that is what the budget is spent in
        rows.sort(key=lambda r: r["processing_ms"], reverse=True)
        return rows[:limit]

    def summary(self, limit=5):
        """a short multi-line report of the costliest kinds"""
        rows = self.snapshot(limit)
        if not rows:
            return ""
        lines = []
        for row in rows:
            lines.append(
                "%-22s %5d call%s  %8s ms total  %6s ms avg"
                % (
                    row["kind"],
                    row["count"],
                    "" if row["count"] == 1 else "s",
                    "{:,}".format(int(row["processing_ms"])),
                    "{:,}".format(int(row["avg_processing_ms"])),
                )
            )
        return "\n".join(lines)


class LoginError(Exception):
    """raised when FamilySearch refuses the login or no password is available"""


class Session(requests.Session):
    """Create a FamilySearch session
    :param username and password: valid FamilySearch credentials
        (password may be None: it is then only asked for interactively
        if the cached access token cannot be used)
    :param verbose: True to send every request line to the console too
    :param logfile: a file object or similar
    :param log: an existing classes.logs.Log to write to; when given, the
        verbose and logfile arguments are ignored, because the caller has
        already decided where the lines should go
    :param timeout: time before retry a request
    :param rate_limit: hard ceiling on requests per second (default DEFAULT_RATE_LIMIT)
    :param max_threads: max concurrent requests (default DEFAULT_MAX_THREADS)
    :param budget_ms: server processing time allowed per minute (default
        DEFAULT_BUDGET_MS); this is what FamilySearch actually throttles on
    :param use_token_cache: reuse/store the access token in the OS credential
        store so that the password login can be skipped between runs
    :param password_prompt: callable returning the password, used when
        password is None and a real login is needed (default: getpass)
    """

    def __init__(
        self,
        username,
        password=None,
        client_id=None,
        redirect_uri=None,
        verbose=False,
        logfile=False,
        timeout=60,
        rate_limit=None,
        use_token_cache=True,
        password_prompt=None,
        max_threads=None,
        budget_ms=None,
        log=None,
    ):
        super().__init__()
        self.username = username
        self.password = password
        self.use_token_cache = use_token_cache
        self.password_prompt = password_prompt
        self.access_token = None
        self._cache_tried = False
        self._cache_used = False
        self.client_id = client_id or DEFAULT_CLIENT_ID
        self.redirect_uri = redirect_uri or DEFAULT_REDIRECT_URI
        self.verbose = verbose
        self.logfile = logfile
        self.log = log or Log(
            stream=sys.stderr if verbose else None,
            logfile=logfile or None,
            level=DEBUG if verbose else INFO,
        )
        self.timeout = timeout
        self.fid = self.lang = self.display_name = None
        self.counter = 0
        # URLs given up on although FamilySearch may well have an answer
        self.failed_urls = set()
        self.headers = {"User-Agent": UserAgent().firefox}
        self.max_threads = max_threads or DEFAULT_MAX_THREADS

        # Hard ceiling on requests per second, shared by every thread.
        self.rate_limit = rate_limit or DEFAULT_RATE_LIMIT
        adapter = LimiterAdapter(per_second=self.rate_limit)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

        # The real limit: server processing time per window, per account.
        self.budget = ProcessingBudget(
            budget_ms or DEFAULT_BUDGET_MS, log=self.log.debug
        )

        # what each sort of call costs, so the expensive ones can be named
        self.call_stats = CallStats(log=self.log.debug)

        # Shared backoff: when any thread gets a 429, every thread pauses.
        self._backoff_lock = threading.Lock()
        self._pause_until = 0.0
        self._backoff = 0

        # An expired token is seen by every in-flight thread at once. They all
        # call _relogin(); the lock makes them queue up, and _auth_generation
        # lets all but the first reuse the token the first one obtained.
        self._auth_lock = threading.RLock()
        self._auth_generation = 0
        self._thread = threading.local()

        self.login()

    def budget_state(self):
        """a snapshot of the request budget and the rate limiter, for a display
        that has to explain why requests are or are not going out
        """
        state = self.budget.snapshot()
        with self._backoff_lock:
            state["throttled"] = self._pause_until - time.time() > 0
            state["throttle_left"] = max(0.0, self._pause_until - time.time())
        return state

    @property
    def logged(self):
        """True when this session can authenticate FamilySearch requests.

        The Bearer token is what the API actually accepts. The fssessionid
        cookie is only set by the interactive login, so a session restored
        from the token cache may be logged in without it.
        """
        return bool(self.access_token) or bool(self.cookies.get("fssessionid"))

    def write_log(self, text):
        """write text in the log file"""
        self.log.info(text)

    def _clear_auth(self):
        """forget the current access token and cookies"""
        self.headers.pop("Authorization", None)
        self.cookies.clear()
        self.access_token = None

    def _login_from_cache(self):
        """try to reuse the access token cached by a previous run
        return True if FamilySearch still accepts it
        """
        data = credentials.load_token(self.username)
        if not data:
            return False
        self.log.info("Trying the cached access token")
        self.access_token = data["access_token"]
        self.headers.update({"Authorization": f"Bearer {self.access_token}"})
        for name, value in data.get("cookies", {}).items():
            self.cookies.set(name, value)
        headers = {"Accept": "application/x-gedcomx-v1+json"}
        headers.update(self.headers)
        self.budget.acquire()
        cost = None
        try:
            r = self.get(
                "https://api.familysearch.org/platform/users/current",
                headers=headers,
                timeout=self.timeout,
            )
            cost = self._processing_time(r)
            r.raise_for_status()
            user = r.json()["users"][0]
        except (requests.exceptions.RequestException, ValueError, KeyError, IndexError):
            self.log.warning("Cached access token rejected")
            self._clear_auth()
            credentials.delete_token(self.username)
            return False
        finally:
            self.budget.release(cost)
        self.fid = user["personId"]
        self.lang = user["preferredLanguage"]
        self.display_name = user["displayName"]
        self._cache_used = True
        self.log.info(
            "Logged in with the cached access token as %s (%s)"
            % (self.display_name, self.fid)
        )
        return True

    def login(self):
        """retrieve FamilySearch session ID
        (https://familysearch.org/developers/docs/guides/oauth2)
        """
        if self.use_token_cache and not self._cache_tried:
            self._cache_tried = True
            if self._login_from_cache():
                return
        if self._cache_used:
            # the cached token has just been rejected: drop it and log in for real
            self._cache_used = False
            self._clear_auth()
            credentials.delete_token(self.username)
        if self.password is None:
            if self.password_prompt is None:
                self.password_prompt = lambda: getpass.getpass(
                    "Enter FamilySearch password for %s: " % self.username
                )
            self.password = self.password_prompt()
            if not self.password:
                raise LoginError("A FamilySearch password is required")
        attempts = 0
        while True:
            attempts += 1
            if attempts > MAX_LOGIN_ATTEMPTS:
                raise LoginError(
                    "FamilySearch login failed after %s attempts" % MAX_LOGIN_ATTEMPTS
                )
            try:
                url = "https://www.familysearch.org/auth/familysearch/login"
                self.log.debug("Downloading: " + url)
                self.get(url, headers=self.headers)
                xsrf = self.cookies["XSRF-TOKEN"]
                url = "https://ident.familysearch.org/login"
                self.log.info("Logging in: " + url)
                res = self.post(
                    url,
                    data={
                        "_csrf": xsrf,
                        "username": self.username,
                        "password": self.password,
                    },
                    headers=self.headers,
                )
                res.raise_for_status()

                url = f"https://ident.familysearch.org/cis-web/oauth2/v3/authorization"
                params = {
                    "response_type": "code",
                    "scope": "openid profile email qualifies_for_affiliate_account country",
                    "client_id": self.client_id,
                    "redirect_uri": self.redirect_uri,
                    "username": self.username,
                }
                self.log.debug("Getting an authorization code: " + url)
                response = self.get(url, headers=self.headers, params=params)
                response.raise_for_status()
                try:
                    code = parse_qs(urlparse(response.url).query).get("code")[0]
                except Exception:
                    # no authorization code: wrong credentials, or FamilySearch
                    # wants something done in a browser (new device, consent...)
                    webbrowser.open(response.url)
                    raise LoginError(
                        "FamilySearch did not accept the login. Check the "
                        "username and password, then complete the login on "
                        "the web page that just opened and try again."
                    )

                url = "https://ident.familysearch.org/cis-web/oauth2/v3/token"
                self.log.info("Exchanging for an access token: " + url)
                res = self.post(
                    url,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": self.client_id,
                        "code": code,
                        "redirect_uri": self.redirect_uri,
                    },
                    headers=self.headers,
                )

                try:
                    data = res.json()
                except ValueError:
                    self.log.warning("Invalid auth request")
                    continue

                if "access_token" not in data:
                    self.log.warning("No access token in the answer: " + res.text)
                    continue
                self.access_token = data["access_token"]
                self.headers.update({"Authorization": f"Bearer {self.access_token}"})

            except requests.exceptions.ReadTimeout:
                self.log.warning("Read timed out while logging in")
                continue
            except requests.exceptions.ConnectionError:
                self.log.warning("Connection aborted while logging in")
                time.sleep(self.timeout)
                continue
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                self.log.warning("Login attempt %s failed with HTTP %s" % (attempts, status))
                if 400 <= status < 500 and status != 429:
                    raise LoginError(
                        "FamilySearch refused the login (HTTP %s). Check the "
                        "username and password." % status
                    )
                time.sleep(self.timeout)
                continue
            except KeyError:
                self.log.warning("No XSRF token in the login page")
                time.sleep(self.timeout)
                continue
            except ValueError:
                self.log.warning("Unexpected answer while logging in")
                time.sleep(self.timeout)
                continue
            # a real login is only complete once both the token and the session
            # cookie are in place: set_current() below needs the cookie
            if self.access_token and self.cookies.get("fssessionid"):
                if self.use_token_cache:
                    credentials.save_token(
                        self.username, self.access_token, self.cookies.get_dict()
                    )
                    self.log.debug("Access token cached for the next run")
                self.set_current()
                self.log.info(
                    "Logged in as %s (%s)"
                    % (self.display_name or self.username, self.fid)
                )
                break

    def _relogin(self, generation):
        """get a new access token after a 401 and report whether the request
        may be retried

        All in-flight threads hit the expiry at the same time, so they all end
        up here. The first one to take the lock performs the login and bumps
        _auth_generation; the others see the generation moved on and reuse the
        fresh token rather than each opening its own OAuth dance.
        """
        if getattr(self._thread, "relogging", False):
            # this thread is already inside login() (through set_current), and
            # a token issued a moment ago is already being refused
            self.log.error("A new access token was refused immediately")
            return False
        with self._auth_lock:
            if self._auth_generation != generation:
                self.log.debug("Another thread refreshed the access token")
                return True
            self._thread.relogging = True
            try:
                self.login()
            except LoginError as exc:
                self.log.error("Re-login failed: %s" % exc)
                return False
            finally:
                self._thread.relogging = False
            self._auth_generation += 1
            self.log.info("Logged in again: the access token was refreshed")
            return True

    def _wait_if_throttled(self):
        """sleep while a 429 backoff pause is in effect"""
        delay = self._pause_until - time.time()
        if delay > 0:
            time.sleep(delay)

    def _throttle(self, response):
        """FamilySearch answered 429: pause every thread for a while.
        Honors Retry-After when present, otherwise backs off exponentially.
        All 429s received during one pause count as a single event.
        """
        retry_after = response.headers.get("Retry-After", "").strip()
        with self._backoff_lock:
            now = time.time()
            if now < self._pause_until:
                # already pausing: only lengthen it if the server asks for more
                if retry_after.isdigit():
                    self._pause_until = max(self._pause_until, now + int(retry_after))
                return
            if retry_after.isdigit():
                self._backoff = max(self._backoff, int(retry_after))
                delay = int(retry_after)
            else:
                self._backoff = min(
                    MAX_BACKOFF, self._backoff * 2 if self._backoff else INITIAL_BACKOFF
                )
                delay = self._backoff
            delay += random.uniform(0, 1)
            self._pause_until = now + delay
            self.log.warning(
                "Rate limited (%s): pausing %.1f seconds (spent %d ms of processing "
                "time in the last %ds)"
                % (response.status_code, delay, self.budget.spent(), self.budget.window)
            )
        self.budget.shrink()

    def _request_ok(self):
        """a request succeeded and a full backoff period has passed since the
        last pause ended: forget the backoff
        """
        if self._backoff and time.time() > self._pause_until + self._backoff:
            with self._backoff_lock:
                self._backoff = 0
            self.budget.grow()

    @staticmethod
    def _processing_time(response):
        """server processing time of a response in ms, or None if not reported"""
        value = response.headers.get("X-PROCESSING-TIME")
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _give_up(self, url, reason):
        """log that a request is abandoned, and remember that its answer is
        unknown rather than empty
        """
        self.failed_urls.add(url)
        self.log.error("Giving up on %s: %s" % (url, reason))

    @staticmethod
    def _error_message(response):
        """the message in a FamilySearch error answer, or an empty string"""
        try:
            return response.json()["errors"][0].get("message") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return ""

    def get_url(self, url, headers=None, no_api=False):
        """retrieve JSON structure from a FamilySearch URL
        :return: the decoded answer, or None if there is nothing to return; the
            URL is in failed_urls when that is because the request kept failing
        """
        self.counter += 1
        self.failed_urls.discard(url)
        if headers is None:
            headers = {"Accept": "application/x-gedcomx-v1+json"}
        base = "https://api.familysearch.org"
        if no_api:
            base = "https://familysearch.org"
        # an expired token is renewed at most MAX_RELOGIN_ATTEMPTS times, so a
        # token FamilySearch keeps refusing fails the request instead of
        # spinning here forever
        relogins = 0
        generation = self._auth_generation
        kind = request_kind(url)
        failures = 0
        problem = None  # what went wrong with the previous try, if retryable
        while True:
            if problem:
                failures += 1
                if failures >= MAX_REQUEST_ATTEMPTS:
                    self._give_up(url, "%s (%s attempts)" % (problem, failures))
                    return None
                self.log.warning("%s on %s, trying again" % (problem, url))
                time.sleep(min(MAX_RETRY_DELAY, 2**failures))
                problem = None
            self._wait_if_throttled()
            self.budget.acquire()
            cost = None
            started = time.time()
            timeout = max(
                self.timeout, min(MAX_RETRY_DELAY, self.timeout * 2**failures)
            )
            try:
                self.log.debug("Downloading: " + url)
                # self.headers holds the access token: merge it in on every try,
                # so that a retry after a re-login sends the new one
                r = self.get(
                    base + url, timeout=timeout, headers={**headers, **self.headers}
                )
                cost = self._processing_time(r)
            except requests.exceptions.ReadTimeout:
                problem = "Read timed out"
                continue
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
            ):
                problem = "Connection aborted"
                continue
            finally:
                self.budget.release(cost)
                # the wall time includes the wait for budget, which is part of
                # why a download is slow
                self.call_stats.record(
                    kind, cost, (time.time() - started) * 1000
                )
            self.log.trace(
                "Status code: %s (%s ms)" % (r.status_code, "?" if cost is None else int(cost))
            )
            if r.status_code == 429 or (
                r.status_code == 503 and "Retry-After" in r.headers
            ):
                self._throttle(r)
                continue
            self._request_ok()
            if r.status_code == 204:
                return None
            if r.status_code in {404, 405, 410, 500}:
                self.log.warning("Nothing at %s (HTTP %s)" % (url, r.status_code))
                return None
            if r.status_code == 401:
                if relogins >= MAX_RELOGIN_ATTEMPTS:
                    self._give_up(
                        url, "still unauthorized after %s re-logins" % relogins
                    )
                    return None
                relogins += 1
                self.log.info("Access token expired, logging in again")
                if not self._relogin(generation):
                    self._give_up(url, "could not log in again")
                    return None
                generation = self._auth_generation
                continue
            if r.status_code == 408 or r.status_code > 500:
                problem = "HTTP %s" % r.status_code
                continue
            if r.status_code >= 400:
                # any other refusal would only be repeated
                message = self._error_message(r)
                if r.status_code == 403 and message == "Unable to get ordinances.":
                    self.log.warning(
                        "Unable to get ordinances. "
                        "Try with an LDS account or without option -c."
                    )
                elif r.status_code == 403:
                    self.log.warning("Code 403 from %s %s" % (url, message))
                else:
                    self._give_up(url, ("HTTP %s %s" % (r.status_code, message)).strip())
                return None
            try:
                return r.json()
            except Exception as e:
                self.log.error("Corrupted answer from %s: %s" % (url, e))
                return None

    def download_file(self, url, path, attempts=3):
        """stream a file (photo, document...) from FamilySearch to path
        :return: True on success
        """
        self.counter += 1
        failures = 0
        relogins = 0
        generation = self._auth_generation
        # a media download is its own kind, whatever the artefact URL looks like
        kind = "media"
        while failures < attempts:
            self._wait_if_throttled()
            self.budget.acquire()
            cost = None
            started = time.time()
            try:
                self.log.debug("Downloading file: " + url)
                r = self.get(url, timeout=self.timeout, headers=self.headers, stream=True)
                cost = self._processing_time(r)
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                self.log.warning("Connection problem downloading " + url)
                failures += 1
                time.sleep(self.timeout)
                continue
            finally:
                self.budget.release(cost)
                self.call_stats.record(
                    kind, cost, (time.time() - started) * 1000
                )
            if r.status_code == 429 or (
                r.status_code == 503 and "Retry-After" in r.headers
            ):
                self._throttle(r)
                continue
            self._request_ok()
            if r.status_code == 401:
                # the token can expire in the middle of a long download
                r.close()
                if relogins >= MAX_RELOGIN_ATTEMPTS:
                    self.log.error(
                        "Cannot download %s: still unauthorized after %s re-logins"
                        % (url, relogins)
                    )
                    return False
                relogins += 1
                self.log.info("Access token expired, logging in again")
                if not self._relogin(generation):
                    return False
                generation = self._auth_generation
                continue
            if r.status_code != 200:
                self.log.warning("Status %s for file %s" % (r.status_code, url))
                return False
            tmp = path + ".part"
            try:
                with open(tmp, "wb") as out:
                    for chunk in r.iter_content(chunk_size=1 << 16):
                        out.write(chunk)
                os.replace(tmp, path)
            except (OSError, requests.exceptions.RequestException) as exc:
                self.log.warning("Could not save %s: %r" % (path, exc))
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                failures += 1
                continue
            finally:
                r.close()
            return True
        return False

    def set_current(self):
        """retrieve FamilySearch current user ID, name and language"""
        url = "/platform/users/current"
        data = self.get_url(url)
        if data:
            self.fid = data["users"][0]["personId"]
            self.lang = data["users"][0]["preferredLanguage"]
            self.display_name = data["users"][0]["displayName"]
        elif not self.fid:
            # nothing works without knowing who is logged in
            raise LoginError("FamilySearch did not say who is logged in")

    def _(self, string):
        """translate a string into user's language
        TODO replace translation file for gettext format
        """
        if string in translations and self.lang in translations[string]:
            return translations[string][self.lang]
        return string
