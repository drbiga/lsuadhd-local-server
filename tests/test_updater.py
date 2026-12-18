import hashlib

import updater

# ---------------- _release_info_url ----------------

def test_release_info_url_is_built_from_the_backend_env(monkeypatch):
    monkeypatch.delenv("LSU_RELEASE_INFO_URL", raising=False)
    monkeypatch.setenv("BACKEND_HOST", "lsuadhd.centralus.cloudapp.azure.com")
    monkeypatch.setenv("BACKEND_PORT", "443")
    monkeypatch.setenv("PATH_PREFIX", "/api")
    assert updater._release_info_url() == (
        "https://lsuadhd.centralus.cloudapp.azure.com:443/api/app_releases/latest"
    )


def test_release_info_url_uses_plain_http_off_port_443(monkeypatch):
    monkeypatch.delenv("LSU_RELEASE_INFO_URL", raising=False)
    monkeypatch.setenv("BACKEND_HOST", "127.0.0.1")
    monkeypatch.setenv("BACKEND_PORT", "8000")
    monkeypatch.setenv("PATH_PREFIX", "")
    assert updater._release_info_url() == "http://127.0.0.1:8000/app_releases/latest"


def test_release_info_url_override_wins(monkeypatch):
    monkeypatch.setenv("LSU_RELEASE_INFO_URL", "http://127.0.0.1:9999/fake")
    assert updater._release_info_url() == "http://127.0.0.1:9999/fake"


# ---------------- _latest_build ----------------

class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_latest_build_reads_the_backend_answer(monkeypatch):
    def fake_get(url, timeout):
        return FakeResponse(
            {
                "version_name": "v3.0.4",
                "sha256_digest": "ab" * 32,
                "download_url": "https://github.com/x/main.exe",
                "minimum_required_version": None,
            }
        )

    monkeypatch.setattr(updater.requests, "get", fake_get)
    assert updater._latest_build() == ("ab" * 32, "https://github.com/x/main.exe")


def test_latest_build_is_none_when_the_backend_is_unreachable(monkeypatch):
    def fake_get(url, timeout):
        raise ConnectionError("backend down")

    monkeypatch.setattr(updater.requests, "get", fake_get)
    assert updater._latest_build() is None


def test_latest_build_is_none_on_an_incomplete_answer(monkeypatch):
    def fake_get(url, timeout):
        return FakeResponse({"version_name": "v3.0.4"})

    monkeypatch.setattr(updater.requests, "get", fake_get)
    assert updater._latest_build() is None


# ---------------- is_stale ----------------

def test_is_stale_source_run(monkeypatch):
    def fake_self_path():
        return None

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    assert updater.is_stale() is False
    assert updater.current_build_id() == "source"


def test_is_stale_offline(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"abc")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return None

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    assert updater.is_stale() is False


def test_is_stale_current(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"abc")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return (updater._sha256(str(exe)), "http://x")

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    assert updater.is_stale() is False


def test_is_stale_true(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"abc")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return ("0" * 64, "http://x")

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    assert updater.is_stale() is True


# ---------------- self_update_if_needed ----------------

def _no_relaunch(monkeypatch):
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    return calls


def test_self_update_source_run(monkeypatch):
    def fake_self_path():
        return None

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    assert updater.self_update_if_needed() is False


def test_self_update_skipped_by_env(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"X")

    hits = []

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        hits.append(1)

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setenv("LSU_SKIP_UPDATE", "1")
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    assert updater.self_update_if_needed() is False
    assert hits == []


def test_self_update_current_does_nothing(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"CURRENT")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return (updater._sha256(str(exe)), "http://x")

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    calls = _no_relaunch(monkeypatch)
    assert updater.self_update_if_needed() is False
    assert calls == []
    assert exe.read_bytes() == b"CURRENT"


def test_self_update_offline_fail_open(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"OLD")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return None

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    _no_relaunch(monkeypatch)
    assert updater.self_update_if_needed() is False
    assert exe.read_bytes() == b"OLD"


def test_self_update_stale_swaps_and_relaunches(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"OLD")
    new_bytes = b"NEW_VERSION_BYTES"
    digest = hashlib.sha256(new_bytes).hexdigest()

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return (digest, "http://x/app.exe")

    def fake_download(url, dest):
        with open(dest, "wb") as f:
            f.write(new_bytes)

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    monkeypatch.setattr(updater, "_download", fake_download)
    calls = _no_relaunch(monkeypatch)

    assert updater.self_update_if_needed() is True
    assert exe.read_bytes() == new_bytes
    assert (tmp_path / "app.exe.old").exists()
    assert not (tmp_path / "app.exe.new").exists()
    assert len(calls) == 1
    assert calls[0][0] == [str(exe)]


def test_relaunch_strips_the_pyinstaller_variables(monkeypatch, tmp_path):
    # PyInstaller 6 leaks _PYI_* vars to children; inheriting them made every
    # update need a second manual start. The relaunch must drop them.
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"OLD")
    new_bytes = b"NEW"
    digest = hashlib.sha256(new_bytes).hexdigest()

    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "leaked")
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", "leaked")
    monkeypatch.setenv("_MEIPASS2", "leaked")
    monkeypatch.setenv("BACKEND_HOST", "should-stay")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return (digest, "http://x/app.exe")

    def fake_download(url, dest):
        with open(dest, "wb") as f:
            f.write(new_bytes)

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    monkeypatch.setattr(updater, "_download", fake_download)
    calls = _no_relaunch(monkeypatch)

    assert updater.self_update_if_needed() is True
    relaunch_env = calls[0][1]["env"]
    assert "_PYI_ARCHIVE_FILE" not in relaunch_env
    assert "_PYI_APPLICATION_HOME_DIR" not in relaunch_env
    assert "_MEIPASS2" not in relaunch_env
    assert relaunch_env["BACKEND_HOST"] == "should-stay"


def test_self_update_checksum_mismatch_rejected(monkeypatch, tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"OLD")

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return ("0" * 64, "http://x/app.exe")

    def fake_download(url, dest):
        with open(dest, "wb") as f:
            f.write(b"CORRUPT")

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    monkeypatch.setattr(updater, "_download", fake_download)
    calls = _no_relaunch(monkeypatch)

    assert updater.self_update_if_needed() is False
    assert exe.read_bytes() == b"OLD"
    assert not (tmp_path / "app.exe.new").exists()
    assert calls == []


def test_release_info_url_treats_a_padded_port_as_https(monkeypatch):
    monkeypatch.delenv("LSU_RELEASE_INFO_URL", raising=False)
    monkeypatch.setenv("BACKEND_HOST", "example.com")
    monkeypatch.setenv("BACKEND_PORT", "0443")
    monkeypatch.setenv("PATH_PREFIX", "/api")
    assert updater._release_info_url().startswith("https://")


def test_latest_build_survives_a_non_dict_json_answer(monkeypatch):
    # A captive portal or proxy can answer 200 with JSON that is not an object.
    # That must mean "could not check", never a crash at startup.
    def fake_get(url, timeout):
        return FakeResponse(["not", "an", "object"])

    monkeypatch.setattr(updater.requests, "get", fake_get)
    assert updater._latest_build() is None


def test_a_failed_swap_puts_the_current_build_back(monkeypatch, tmp_path):
    # If antivirus holds the fresh download during the swap, the shortcut path
    # must never be left without an exe.
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"OLD")
    new_bytes = b"NEW"
    digest = hashlib.sha256(new_bytes).hexdigest()

    def fake_self_path():
        return str(exe)

    def fake_latest_build():
        return (digest, "http://x/app.exe")

    def fake_download(url, dest):
        with open(dest, "wb") as f:
            f.write(new_bytes)

    real_rename = updater.os.rename

    def rename_that_fails_on_the_new_file(src, dst):
        if str(src).endswith(".new"):
            raise OSError("antivirus holds the file")
        real_rename(src, dst)

    monkeypatch.setattr(updater, "_self_path", fake_self_path)
    monkeypatch.setattr(updater, "_latest_build", fake_latest_build)
    monkeypatch.setattr(updater, "_download", fake_download)
    monkeypatch.setattr(updater.os, "rename", rename_that_fails_on_the_new_file)
    calls = _no_relaunch(monkeypatch)

    assert updater.self_update_if_needed() is False
    assert exe.read_bytes() == b"OLD"          # the current build is back in place
    assert not (tmp_path / "app.exe.old").exists()
    assert calls == []
