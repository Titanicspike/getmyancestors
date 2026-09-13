# global imports
import getpass
import sys
import time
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


class Session(requests.Session):
    """Create a FamilySearch session
    :param username and password: valid FamilySearch credentials
        (password may be None: it is then only asked for interactively
        if the cached access token cannot be used)
    :param verbose: True to active verbose mode
    :param logfile: a file object or similar
    :param timeout: time before retry a request
    :param use_token_cache: reuse/store the access token in the OS credential
        store so that the password login can be skipped between runs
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
    ):
        super().__init__()
        self.username = username
        self.password = password
        self.use_token_cache = use_token_cache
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

        # Apply a rate-limit (max # requests per second) to all endpoints
        if rate_limit:
            adapter = LimiterAdapter(per_second=rate_limit)
            self.mount('http://', adapter)
            self.mount('https://', adapter)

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
            self.password = getpass.getpass(
                "Enter FamilySearch password for %s: " % self.username
            )
        while True:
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
                except Exception as e:
                    webbrowser.open(response.url)
                    print(
                        "Please log in to the web page that just opened and try again."
                    )
                    sys.exit(2)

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
            except requests.exceptions.HTTPError:
                self.write_log("HTTPError")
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
            try:
                self.write_log("Downloading: " + url)
                r = self.get(base + url, timeout=self.timeout, headers=headers)
            except requests.exceptions.ReadTimeout:
                self.write_log("Read timed out")
                continue
            except requests.exceptions.ConnectionError:
                self.write_log("Connection aborted")
                time.sleep(self.timeout)
                continue
            self.write_log("Status code: %s" % r.status_code)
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
