import logging
import re
from pathlib import Path

from attendify_desk import __version__
from attendify_desk.activity import ActivitySample, FakeActivity, NullActivity
from attendify_desk.icon import COLOURS, make_icon
from attendify_desk.privacy import PRIVACY_TEXT
from attendify_desk.system import setup_logging

ROOT = Path(__file__).resolve().parents[1]


def test_fake_activity():
    a = FakeActivity()
    assert a.sample() == ActivitySample(False, 0)
    a.locked, a.idle_seconds = True, 700
    assert a.sample() == ActivitySample(True, 700)
    assert NullActivity().sample() == ActivitySample(False, 0)


def test_icons_render():
    for c in COLOURS:
        assert make_icon(c).size == (64, 64)


def test_privacy_text_matches_contract():
    contract = (ROOT.parent / "docs" / "api-contract-v4-desk-agent.md").read_text()
    flat = " ".join(contract.split())
    assert " ".join(PRIVACY_TEXT.split()).replace("The desk app", "The desk app") in flat


def test_version_info_matches():
    info = (ROOT / "version_info.txt").read_text()
    assert f"{__version__}.0".replace(".", ", ") in info


def test_token_and_secret_redacted_in_logs(tmp_path):
    setup_logging(tmp_path)
    secret = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
    logging.getLogger("x").warning("token adt_AbC-123_x leaked")
    logging.getLogger("x").warning('pair reply {"secret": "%s"}', secret)
    logging.getLogger("x").warning("config secret=%s", secret)
    for h in logging.getLogger().handlers:
        h.flush()
    text = (tmp_path / "attendify-desk.log").read_text()
    assert "adt_***" in text and not re.search(r"adt_AbC", text)
    assert secret not in text and "***" in text


def test_wtsinfoex_head_layout_matches_the_header():
    # Rebuild WTSINFOEXW the way wtsapi32.h declares it: Data is a union whose members
    # contain LARGE_INTEGERs, which forces 8-byte alignment and padding after Level.
    import ctypes

    from attendify_desk.activity import WTSINFOEX_HEAD

    class Level1(ctypes.Structure):
        _fields_ = [
            ("SessionId", ctypes.c_uint32),
            ("SessionState", ctypes.c_int32),
            ("SessionFlags", ctypes.c_int32),
            ("WinStationName", ctypes.c_wchar * 33),
            ("UserName", ctypes.c_wchar * 21),
            ("DomainName", ctypes.c_wchar * 18),
            ("LogonTime", ctypes.c_int64),
        ]

    class Level(ctypes.Union):
        _fields_ = [("WTSInfoExLevel1", Level1)]

    class Info(ctypes.Structure):
        _fields_ = [("Level", ctypes.c_uint32), ("Data", Level)]

    data = Info.Data.offset
    assert data == 8
    for name in ("SessionId", "SessionState", "SessionFlags"):
        assert getattr(WTSINFOEX_HEAD, name).offset == data + getattr(Level1, name).offset
    names = ("SessionId", "SessionState", "SessionFlags")
    assert [getattr(WTSINFOEX_HEAD, n).offset for n in names] == [8, 12, 16]


def test_wts_lock_flag_values():
    # Windows 8+ (the app targets 10/11): LOCK = 0, UNLOCK = 1. Windows 7 / Server 2008 R2
    # report them reversed; not supported, so the code does not special-case them.
    from attendify_desk.activity import WindowsActivity

    w = WindowsActivity
    assert (w.WTS_SESSIONSTATE_LOCK, w.WTS_SESSIONSTATE_UNLOCK) == (0, 1)
