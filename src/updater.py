"""
When running as .exe, update to the latest published build upon launch.

From v3.0.4 the updater asks the STUDY BACKEND what the newest build is,
instead of asking GitHub directly. Several study laptops cannot reach GitHub
(broken certificate stores, or networks/VPNs that block it), but every laptop
provably reaches the backend - all study uploads already go there. The
download itself still comes from GitHub, fetched with the `requests` library,
which carries its own certificate bundle (certifi) inside the exe - the same
trust store the uploads use, proven working on every deployed laptop.

Note: A running Windows .exe can't be overwritten, but it can be renamed. So on
startup the current .exe gets renamed and the fresh one is dropped in with the
proper name. We then relaunch from the new .exe

Note: Versioning is by file hash

There's 2 ways to update:
- self_update_if_needed() -> called when the app starts up
- is_stale()              -> called by /ensure_updated from pre-session checks
"""
# =============================================================================
# IMPORTANT!: THIS IS THE SELF-UPDATE MECHANISM. DO NOT CASUALLY EDIT.
# -----------------------------------------------------------------------------
# Every deployed local server relies on this file to pull new releases. If a
# change here breaks updating and that build gets published, those laptops can
# never auto-update again. Each one then has to be fixed by hand.
#
# If a broken version of the updater is shipped, and a student opens the app
# it will update. Once a rollback is created, the student will not be able to
# roll back. Figuring out which students were affected will not be too difficult
# because the pre-session checks on the frontend block the session from starting
# if the localserver is out of date.
#
# =============================================================================
# vvvvvvvvvvvvvvvvvvvvvvvvvvvv DO NOT EDIT: START vvvvvvvvvvvvvvvvvvvvvvvvvvvvvv
import hashlib
import logging
import os
import subprocess
import sys

import requests


def _release_info_url() -> str:
    """
    Where to ask what the newest build is. Normally this is the study backend's
    /app_releases/latest route, built from the same BACKEND_HOST/BACKEND_PORT
    values the uploads use. LSU_RELEASE_INFO_URL overrides it for development
    and testing.
    """
    override = os.getenv("LSU_RELEASE_INFO_URL")
    if override:
        return override
    host = os.getenv("BACKEND_HOST")
    port = os.getenv("BACKEND_PORT")
    path_prefix = os.getenv("PATH_PREFIX", "")
    try:
        use_https = int(port) == 443
    except (TypeError, ValueError):
        use_https = False
    scheme = "https" if use_https else "http"
    return f"{scheme}://{host}:{port}{path_prefix}/app_releases/latest"


def _self_path():
    if getattr(sys, "frozen", False): return sys.executable
    return None


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _latest_build():
    """
    Returns (sha256_digest, download_url) for the latest published build, or
    None if the backend can't be reached. The backend answers from GitHub on
    our behalf, so laptops that can't reach GitHub still learn about updates.
    """
    try:
        response = requests.get(_release_info_url(), timeout=15)
        response.raise_for_status()
        release = response.json()
        digest = release.get("sha256_digest", "")
        url = release.get("download_url", "")
    except Exception as e:
        logging.warning("[updater] Could not fetch release info from the backend (%s)", e)
        return None
    if not digest or not url:
        logging.warning("[updater] The backend's release info is missing the digest or url")
        return None
    return digest, url


def _download(url: str, dest: str) -> None:
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in response.iter_content(chunk_size=65536):
                f.write(chunk)


def is_stale() -> bool:
    exe = _self_path()
    if exe is None: return False
    latest = _latest_build()
    if latest is None: return False
    digest = latest[0]
    return _sha256(exe) != digest


def _environment_without_pyinstaller_vars() -> dict:
    """
    PyInstaller 6 passes _PYI_* variables to child processes. A relaunched exe
    that inherits them reuses the OLD extraction directory and dies, which is
    why updates used to need a second manual start. Stripping them makes the
    relaunch come up on the first start (proven in the 2026-11-30 rehearsal).
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("_PYI_") and key != "_MEIPASS2"
    }


def self_update_if_needed() -> bool:
    """
    Runs once at startup. If a newer build is published, replace this exe
    (using the rename trick) and relaunch it.

    Returns True if it relaunched a new copy; False to keep running the current exe.
    """
    exe = _self_path()
    if exe is None: return False  # running from source (likely for dev purposes), no update necessary
    if os.getenv("LSU_SKIP_UPDATE"):
        # The .env var above, when set =1, prevents updates from occuring
        # This is necessary for dev purposes when running a new version
        # of .exe without wanting an update.
        logging.info("[updater] LSU_SKIP_UPDATE set; skipping self-update")
        return False

    old = exe + ".old"

    logging.info("[updater] Checking for a newer build...")
    latest = _latest_build()
    if latest is None:
        logging.info("[updater] No update available; running current build")
        return False
    digest = latest[0]
    url = latest[1]
    if _sha256(exe) == digest:
        logging.info("[updater] Already up to date")
        return False

    logging.info("[updater] New version found; downloading")
    new = exe + ".new"
    try:
        _download(url, new)
    except Exception as e:
        logging.warning("[updater] Download failed (%s); running current", e)
        if os.path.exists(new):
            os.remove(new)
        return False

    if _sha256(new) != digest:
        logging.error("[updater] Checksum mismatch; running current")
        os.remove(new)
        return False

    # rename trick
    try:
        if os.path.exists(old):
            os.remove(old)
        os.rename(exe, old)
        try:
            os.rename(new, exe)
        except OSError:
            # Never leave the shortcut path without an exe: put the current
            # build back before giving up (antivirus can briefly hold the
            # fresh download).
            os.rename(old, exe)
            raise
    except OSError as e:
        logging.warning("[updater] Swap failed (%s); running current", e)
        return False

    logging.info("[updater] Updated; relaunching")
    subprocess.Popen([exe], env=_environment_without_pyinstaller_vars())
    return True


def current_build_id() -> str:
    exe = _self_path()
    if exe is None: return "source"
    return _sha256(exe)[:12]
# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^ DO NOT EDIT: END ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
