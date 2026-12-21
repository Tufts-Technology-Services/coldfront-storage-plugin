import pytest
from smbprotocol.exceptions import SMBOSError
from smbprotocol.security_descriptor import AceFlags, SDControl, SIDPacket, SMB2CreateSDBuffer

from storage.vast import smb_acl
from storage.vast.errors import VastShareAclError
from storage.vast.smb_acl import (
    FULL_CONTROL,
    MODIFY,
    READ_CONTROL,
    SYNCHRONIZE,
    WRITE_DAC,
    Ace,
    allowed_aces,
    build_protected_dacl,
    missing_aces,
    set_protected_dacl,
)

DOMAIN = "S-1-5-21-1000-2000-3000"
ADMINS = f"{DOMAIN}-1001"
SUPPORT = f"{DOMAIN}-1002"
PROJECT = f"{DOMAIN}-1003"
INHERIT = AceFlags.OBJECT_INHERIT_ACE | AceFlags.CONTAINER_INHERIT_ACE

SHARE_ACES = [
    Ace(ADMINS, FULL_CONTROL, INHERIT),
    Ace(SUPPORT, MODIFY, INHERIT),
    Ace(PROJECT, MODIFY, INHERIT),
]


def test_masks_match_windows():
    assert (FULL_CONTROL, MODIFY, READ_CONTROL | WRITE_DAC, SYNCHRONIZE) == (0x1F01FF, 0x1301BF, 0x60000, 0x100000)


# --- building and reading descriptors


def round_trip(descriptor):
    parsed = SMB2CreateSDBuffer()
    parsed.unpack(descriptor.pack())
    return parsed


def test_build_protected_dacl_round_trips():
    descriptor = round_trip(build_protected_dacl(SHARE_ACES))
    assert allowed_aces(descriptor) == SHARE_ACES
    assert descriptor["control"].has_flag(SDControl.DACL_PROTECTED)


def test_build_protected_dacl_leaves_owner_and_group_out():
    # only the DACL is sent: the owner VAST set (the admin group) must stay
    descriptor = round_trip(build_protected_dacl(SHARE_ACES))
    assert descriptor.get_owner() is None
    assert descriptor.get_group() is None


def test_build_protected_dacl_refuses_an_empty_list():
    # an empty protected DACL locks everyone out, admins included
    with pytest.raises(ValueError, match="empty"):
        build_protected_dacl([])


def test_allowed_aces_skips_deny_entries():
    from smbprotocol.security_descriptor import AccessDeniedAce, AclPacket

    deny = AccessDeniedAce()
    deny["mask"] = MODIFY
    deny["ace_flags"] = INHERIT
    deny["sid"] = SIDPacket()
    deny["sid"].get_value().from_string(PROJECT)
    acl = AclPacket()
    acl["aces"] = [deny, *build_protected_dacl(SHARE_ACES).get_dacl()["aces"].get_value()]
    descriptor = SMB2CreateSDBuffer()
    descriptor["control"].set_flag(SDControl.SELF_RELATIVE)
    descriptor.set_dacl(acl)
    assert allowed_aces(round_trip(descriptor)) == SHARE_ACES


def test_allowed_aces_with_no_dacl():
    descriptor = SMB2CreateSDBuffer()
    descriptor["control"].set_flag(SDControl.SELF_RELATIVE)
    assert allowed_aces(round_trip(descriptor)) == []


# --- checking the result


def test_missing_aces_none_missing():
    assert missing_aces(SHARE_ACES, SHARE_ACES) == []


def test_missing_aces_ignores_extra_entries():
    # VAST shows its own "this folder only" entry for the owner
    assert missing_aces(SHARE_ACES, [Ace(ADMINS, FULL_CONTROL), *SHARE_ACES]) == []


def test_missing_aces_ignores_synchronize():
    # VAST adds SYNCHRONIZE to what it stores
    expected = [Ace(PROJECT, READ_CONTROL | WRITE_DAC)]
    assert missing_aces(expected, [Ace(PROJECT, READ_CONTROL | WRITE_DAC | SYNCHRONIZE)]) == []


@pytest.mark.parametrize(
    "stored",
    [
        Ace(PROJECT, FULL_CONTROL, INHERIT),  # other rights
        Ace(PROJECT, MODIFY),  # not passed down to the share's contents
        Ace(PROJECT, MODIFY, INHERIT | AceFlags.INHERITED_ACE),  # inherited, not set here
    ],
)
def test_missing_aces_reports_an_entry_that_differs(stored):
    assert missing_aces(SHARE_ACES, [*SHARE_ACES[:2], stored]) == [SHARE_ACES[2]]


# --- setting a share's DACL, with the SMB I/O faked


class FakeDirectory:
    """Stands in for the handle smbclient.open_file returns: a context manager with an smbprotocol Open as .fd."""

    def __init__(self, calls):
        self.calls = calls
        self.fd = object()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.calls.append(("close", self.fd))


@pytest.fixture
def smb_calls(monkeypatch):
    """Records the SMB calls set_protected_dacl makes; the share stores whatever DACL is written to it."""
    calls = []
    stored = {"owner": ADMINS, "dacl": None}  # VAST makes the folder owned by the admin group

    def open_file(path, **kwargs):
        calls.append(("open", path, kwargs))
        return FakeDirectory(calls)

    def write_dacl(fd, descriptor):
        calls.append(("write", fd))
        stored["dacl"] = round_trip(descriptor).get_dacl()

    def read_security(fd):
        calls.append(("read", fd))
        descriptor = SMB2CreateSDBuffer()
        descriptor["control"].set_flag(SDControl.SELF_RELATIVE)
        owner = SIDPacket()
        owner.from_string(stored["owner"])
        descriptor.set_owner(owner)
        if stored["dacl"] is not None:
            descriptor.set_dacl(stored["dacl"])
        return round_trip(descriptor)

    def reset_connection_cache(**kwargs):
        calls.append(("reset", kwargs))

    monkeypatch.setattr(smb_acl.smbclient, "open_file", open_file)
    monkeypatch.setattr(smb_acl.smbclient, "reset_connection_cache", reset_connection_cache)
    monkeypatch.setattr(smb_acl, "write_dacl", write_dacl)
    monkeypatch.setattr(smb_acl, "read_security", read_security)
    return calls


def set_share_dacl(aces=SHARE_ACES, **kwargs):
    # nothing is sent, so a user and password are safe here
    return set_protected_dacl("smb.example.edu", "lab$", "EXAMPLE\\svc", "secret", aces, **kwargs)


def test_opens_the_share_root_as_a_directory_for_exactly_read_control_and_write_dac(smb_calls):
    set_share_dacl()
    _, path, kwargs = smb_calls[0]
    assert path == r"\\smb.example.edu\lab$"
    assert kwargs["desired_access"] == READ_CONTROL | WRITE_DAC
    assert kwargs["file_type"] == "dir"
    assert (kwargs["username"], kwargs["password"]) == ("EXAMPLE\\svc", "secret")


def test_logs_in_with_ntlm(smb_calls):
    # Kerberos needs a cifs/ service principal for the SMB host, which VAST clusters often don't have
    set_share_dacl()
    assert smb_calls[0][2]["auth_protocol"] == "ntlm"


def test_writes_then_reads_back_on_the_same_handle(smb_calls):
    # the account may have just written away its own access: a new handle would be refused
    set_share_dacl()
    assert [call[0] for call in smb_calls] == ["open", "write", "read", "close", "reset"]
    handles = {call[1] for call in smb_calls if call[0] in ("write", "read", "close")}
    assert len(handles) == 1


def test_checks_the_owner_on_the_same_handle_before_writing(smb_calls):
    set_share_dacl(owner=ADMINS)
    assert [call[0] for call in smb_calls] == ["open", "read", "write", "read", "close", "reset"]
    assert len({call[1] for call in smb_calls if call[0] in ("read", "write", "close")}) == 1


def test_a_wrong_owner_raises_and_writes_nothing(smb_calls):
    # the owner keeps implicit rights, changing permissions among them, whatever the DACL says
    with pytest.raises(VastShareAclError, match=f"owned by {ADMINS}, not {SUPPORT}"):
        set_share_dacl(owner=SUPPORT)
    assert "write" not in [call[0] for call in smb_calls]
    assert smb_calls[-1][0] == "reset"


def test_returns_the_entries_read_back(smb_calls):
    assert set_share_dacl() == SHARE_ACES


def test_uses_its_own_connection_cache_and_closes_it(smb_calls):
    # smbclient's default cache is global: another task's session must not be reused or left open
    set_share_dacl()
    cache = smb_calls[0][2]["connection_cache"]
    assert cache == {}
    assert smb_calls[-1] == ("reset", {"fail_on_error": False, "connection_cache": cache})


def test_raises_if_an_entry_is_missing_when_read_back(smb_calls, monkeypatch):
    monkeypatch.setattr(smb_acl, "read_security", lambda fd: round_trip(build_protected_dacl(SHARE_ACES[:2])))
    with pytest.raises(VastShareAclError, match=PROJECT):
        set_share_dacl()
    assert smb_calls[-1][0] == "reset"


def test_a_refused_open_raises_and_writes_nothing(smb_calls, monkeypatch):
    # what a second run sees once the share is set up: the account has given up its access
    def refuse(path, **kwargs):
        raise SMBOSError(0xC0000022, path)

    monkeypatch.setattr(smb_acl.smbclient, "open_file", refuse)
    with pytest.raises(SMBOSError) as raised:
        set_share_dacl()
    assert raised.value.ntstatus == 0xC0000022
    assert [call[0] for call in smb_calls] == ["reset"]


def test_refuses_an_empty_list_before_connecting(smb_calls):
    with pytest.raises(ValueError):
        set_share_dacl([])
    assert smb_calls == []
