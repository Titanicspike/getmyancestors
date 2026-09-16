# global imports
import getpass
import os
import random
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
from classes.translation import translations

DEFAULT_CLIENT_ID = "a02j000000KTRjpAAH"
DEFAULT_REDIRECT_URI = "https://misbach.github.io/fs-auth/index_raw.html"

# how many times an authentication step may fail before giving up
MAX_LOGIN_ATTEMPTS = 3

# FamilySearch throttles per user account on *server processing time* per
# window (their documented example: 18 s of processing per 1 minute), and
# reports each request's cost in the X-PROCESSING-TIME header (milliseconds).
# See https://developers.familysearch.org/main/docs/throttling
DEFAULT_BUDGET_MS = 15000  # processing time we allow ourselves per window
BUDGET_WINDOW = 60  # seconds
MIN_BUDGET_MS = 3000  # floor when 429s keep shrinking the budget
DEFAULT_RATE_LIMIT = 20  # hard ceiling on requests per second, all threads
DEFAULT_MAX_THREADS = 8  # concurrent requests
INITIAL_BACKOFF = 5  # seconds to pause after a 429 without Retry-After
MAX_BACKOFF = 120
INITIAL_COST_ESTIMATE = 200.0  # ms charged for an in-flight request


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

    def _evict(self, now):
        while self._history and self._history[0][0] < now - self.window:
            self._spent_ms -= self._history.popleft()[1]
        if self._spent_ms < 0:
            self._spent_ms = 0.0

    def acquire(self):
        """block until there is budget for one more request"""
        while True:
            with self._lock:
                now = time.time()
                self._evict(now)
                projected = self._spent_ms + self._inflight * self._avg_cost
                if projected + self._avg_cost <= self.budget_ms or (
                    self._inflight == 0 and not self._history
                ):
                    self._inflight += 1
                    return
                if self._history:
                    wait = self._history[0][0] + self.window - now
                else:
                    wait = 0.1
            time.sleep(min(max(wait, 0.05), 1.0))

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


class LoginError(Exception):
    """raised when FamilySearch refuses the login or no password is available"""


class Session(requests.Session):
    """Create a FamilySearch session
    :param username and password: valid FamilySearch credentials
        (password may be None: it is then only asked for interactively
        if the cached access token cannot be used)
    :param verbose: True to active verbose mode
    :param logfile: a file object or similar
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
        self.timeout = timeout
        self.fid = self.lang = self.display_name = None
        self.counter = 0
        self.headers = {"User-Agent": UserAgent().firefox}
        self.max_threads = max_threads or DEFAULT_MAX_THREADS

        # Hard ceiling on requests per second, shared by every thread.
        self.rate_limit = rate_limit or DEFAULT_RATE_LIMIT
        adapter = LimiterAdapter(per_second=self.rate_limit)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

        # The real limit: server processing time per window, per account.
        self.budget = ProcessingBudget(budget_ms or DEFAULT_BUDGET_MS, log=self.write_log)

        # Shared backoff: when any thread gets a 429, every thread pauses.
        self._backoff_lock = threading.Lock()
        self._pause_until = 0.0
        self._backoff = 0

        self.login()

    @property
    def logged(self):
        return bool(self.cookies.get("fssessionid"))

    def write_log(self, text):
        """write text in the log file"""
        log = "[%s]: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text)
        if self.verbose:
            sys.stderr.write(log)
        if self.logfile:
            self.logfile.write(log)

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
        self.write_log("Trying cached access token")
        self.access_token = data["access_token"]
        self.headers.update({"Authorization": f"Bearer {self.access_token}"})
        for name, value in data.get("cookies", {}).items():
            self.cookies.set(name, value)
        headers = {"Accept": "application/x-gedcomx-v1+json"}
        headers.update(self.headers)
        try:
            r = self.get(
                "https://api.familysearch.org/platform/users/current",
                headers=headers,
                timeout=self.timeout,
            )
            r.raise_for_status()
            user = r.json()["users"][0]
        except (requests.exceptions.RequestException, ValueError, KeyError, IndexError):
            self.write_log("Cached access token rejected")
            self._clear_auth()
            credentials.delete_token(self.username)
            return False
        self.fid = user["personId"]
        self.lang = user["preferredLanguage"]
        self.display_name = user["displayName"]
        self._cache_used = True
        self.write_log("Logged in with cached access token")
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
                self.write_log("Downloading: " + url)
                self.get(url, headers=self.headers)
                xsrf = self.cookies["XSRF-TOKEN"]
                url = "https://ident.familysearch.org/login"
                self.write_log("Logging in: " + url)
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
                self.write_log("Getting an authorization code: " + url)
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
                self.write_log("Exchanging for an access token: " + url)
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
                    self.write_log("Invalid auth request")
                    continue

                if "access_token" not in data:
                    self.write_log(res.text)
                    continue
                self.access_token = data["access_token"]
                self.headers.update({"Authorization": f"Bearer {self.access_token}"})

            except requests.exceptions.ReadTimeout:
                self.write_log("Read timed out")
                continue
            except requests.exceptions.ConnectionError:
                self.write_log("Connection aborted")
                time.sleep(self.timeout)
                continue
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                self.write_log("HTTPError %s" % status)
                if 400 <= status < 500 and status != 429:
                    raise LoginError(
                        "FamilySearch refused the login (HTTP %s). Check the "
                        "username and password." % status
                    )
                time.sleep(self.timeout)
                continue
            except KeyError:
                self.write_log("KeyError")
                time.sleep(self.timeout)
                continue
            except ValueError:
                self.write_log("ValueError")
                time.sleep(self.timeout)
                continue
            if self.logged:
                if self.use_token_cache:
                    credentials.save_token(
                        self.username, self.access_token, self.cookies.get_dict()
                    )
                self.set_current()
                break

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
            self.write_log(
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

    def get_url(self, url, headers=None, no_api=False):
        """retrieve JSON structure from a FamilySearch URL"""
        self.counter += 1
        if headers is None:
            headers = {"Accept": "application/x-gedcomx-v1+json"}
        headers.update(self.headers)
        base = "https://api.familysearch.org"
        if no_api:
            base = "https://familysearch.org"
        while True:
            self._wait_if_throttled()
            self.budget.acquire()
            cost = None
            try:
                self.write_log("Downloading: " + url)
                r = self.get(base + url, timeout=self.timeout, headers=headers)
                cost = self._processing_time(r)
            except requests.exceptions.ReadTimeout:
                self.write_log("Read timed out")
                continue
            except requests.exceptions.ConnectionError:
                self.write_log("Connection aborted")
                time.sleep(self.timeout)
                continue
            finally:
                self.budget.release(cost)
            self.write_log(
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
                self.write_log("WARNING: " + url)
                return None
            if r.status_code == 401:
                self.login()
                continue
            try:
                r.raise_for_status()
            except requests.exceptions.HTTPError:
                self.write_log("HTTPError")
                if r.status_code == 403:
                    if (
                        "message" in r.json()["errors"][0]
                        and r.json()["errors"][0]["message"]
                        == "Unable to get ordinances."
                    ):
                        self.write_log(
                            "Unable to get ordinances. "
                            "Try with an LDS account or without option -c."
                        )
                        return "error"
                    self.write_log(
                        "WARNING: code 403 from %s %s"
                        % (url, r.json()["errors"][0]["message"] or "")
                    )
                    return None
                time.sleep(self.timeout)
                continue
            try:
                return r.json()
            except Exception as e:
                self.write_log("WARNING: corrupted file from %s, error: %s" % (url, e))
                return None

    def download_file(self, url, path, attempts=3):
        """stream a file (photo, document...) from FamilySearch to path
        :return: True on success
        """
        self.counter += 1
        failures = 0
        while failures < attempts:
            self._wait_if_throttled()
            self.budget.acquire()
            cost = None
            try:
                self.write_log("Downloading file: " + url)
                r = self.get(url, timeout=self.timeout, headers=self.headers, stream=True)
                cost = self._processing_time(r)
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                self.write_log("Connection problem downloading " + url)
                failures += 1
                time.sleep(self.timeout)
                continue
            finally:
                self.budget.release(cost)
            if r.status_code == 429 or (
                r.status_code == 503 and "Retry-After" in r.headers
            ):
                self._throttle(r)
                continue
            self._request_ok()
            if r.status_code != 200:
                self.write_log("WARNING: status %s for file %s" % (r.status_code, url))
                return False
            tmp = path + ".part"
            try:
                with open(tmp, "wb") as out:
                    for chunk in r.iter_content(chunk_size=1 << 16):
                        out.write(chunk)
                os.replace(tmp, path)
            except (OSError, requests.exceptions.RequestException) as exc:
                self.write_log("WARNING: could not save %s: %r" % (path, exc))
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

    def _(self, string):
        """translate a string into user's language
        TODO replace translation file for gettext format
        """
        if string in translations and self.lang in translations[string]:
            return translations[string][self.lang]
        return string
