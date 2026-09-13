# Credential storage for getmyancestors
#
# - The FamilySearch username is not secret: it lives in a .env file
#   (FS_USERNAME=...) next to the scripts, or in the environment.
# - The password lives in the operating system credential store via the
#   ``keyring`` library (Windows Credential Manager, macOS Keychain, Secret
#   Service on Linux). It never touches a plaintext file.
# - The FamilySearch access token and session cookies from the last successful
#   login are cached in the same store so repeated runs can skip the password
#   login until FamilySearch rejects the token.

import json
import os
import time

from dotenv import dotenv_values, set_key, unset_key

try:
    import keyring
    from keyring.errors import KeyringError
except ImportError:  # pragma: no cover - keyring is a declared dependency
    keyring = None

    class KeyringError(Exception):
        pass


SERVICE = "getmyancestors"
TOKEN_SERVICE = "getmyancestors-token"
USERNAME_KEY = "FS_USERNAME"

# FamilySearch tokens are short-lived; don't bother trying anything older.
TOKEN_MAX_AGE = 24 * 60 * 60

# The .env file sits next to the top-level scripts (one level above classes/).
ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")


# --------------------------------------------------------------------------- #
# username (.env)
# --------------------------------------------------------------------------- #


def get_username():
    """Return the FamilySearch username from the environment or the .env file"""
    username = os.environ.get(USERNAME_KEY)
    if username:
        return username
    if os.path.isfile(ENV_FILE):
        return dotenv_values(ENV_FILE).get(USERNAME_KEY) or None
    return None


def save_username(username):
    """Write FS_USERNAME to the .env file, creating it if needed"""
    if not os.path.isfile(ENV_FILE):
        with open(ENV_FILE, "w", encoding="utf-8"):
            pass
    set_key(ENV_FILE, USERNAME_KEY, username, quote_mode="never")


def delete_username():
    """Remove FS_USERNAME from the .env file (and the file itself if empty)"""
    if not os.path.isfile(ENV_FILE):
        return
    if USERNAME_KEY in dotenv_values(ENV_FILE):
        unset_key(ENV_FILE, USERNAME_KEY)
    with open(ENV_FILE, encoding="utf-8") as env:
        empty = not env.read().strip()
    if empty:
        os.remove(ENV_FILE)


# --------------------------------------------------------------------------- #
# password (OS credential store)
# --------------------------------------------------------------------------- #


def keyring_available():
    return keyring is not None


def get_password(username):
    """Return the stored password for username, or None"""
    if not (keyring and username):
        return None
    try:
        return keyring.get_password(SERVICE, username)
    except KeyringError:
        return None


def save_password(username, password):
    """Store the password in the OS credential store"""
    if not keyring:
        raise RuntimeError("keyring is not installed")
    keyring.set_password(SERVICE, username, password)


def delete_password(username):
    """Remove the stored password, ignoring the case where none exists"""
    if not (keyring and username):
        return
    try:
        keyring.delete_password(SERVICE, username)
    except KeyringError:
        pass


# --------------------------------------------------------------------------- #
# access token + cookies cache (OS credential store)
# --------------------------------------------------------------------------- #


def load_token(username):
    """Return the cached {"access_token", "cookies", "saved_at"} dict, or None"""
    if not (keyring and username):
        return None
    try:
        raw = keyring.get_password(TOKEN_SERVICE, username)
    except KeyringError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        delete_token(username)
        return None
    if not isinstance(data, dict) or "access_token" not in data:
        delete_token(username)
        return None
    if time.time() - data.get("saved_at", 0) > TOKEN_MAX_AGE:
        delete_token(username)
        return None
    return data


def save_token(username, access_token, cookies):
    """Cache the access token and session cookies for username"""
    if not (keyring and username):
        return
    data = {
        "access_token": access_token,
        "cookies": dict(cookies),
        "saved_at": time.time(),
    }
    try:
        keyring.set_password(TOKEN_SERVICE, username, json.dumps(data))
    except KeyringError:
        pass


def delete_token(username):
    """Drop the cached token for username"""
    if not (keyring and username):
        return
    try:
        keyring.delete_password(TOKEN_SERVICE, username)
    except KeyringError:
        pass


def forget(username):
    """Remove everything stored for username: token, password and .env entry"""
    delete_token(username)
    delete_password(username)
    delete_username()
