r"""
The Windows ACL on a new SMB share, which VAST's API can't set.

VAST ignores the ACL asked for when a view is made: the new folder keeps what it inherits from its parent. So this
sets it afterwards over SMB, as a person would from Windows, replacing the share root's DACL with a protected one.

The account logging in needs only READ_CONTROL and WRITE_DAC on the new folder, which an entry on the parent folder
can give it (inherited by subfolders, one level down only). The DACL written here leaves that entry out, so the
account loses its access: a second run is refused (an SMBOSError with ``ntstatus`` STATUS_ACCESS_DENIED).
"""

from collections.abc import Iterable
from dataclasses import dataclass

import smbclient
from smbprotocol.open import (
    InfoAdditionalInformation,
    InfoType,
    SMB2QueryInfoRequest,
    SMB2QueryInfoResponse,
    SMB2SetInfoRequest,
    SMB2SetInfoResponse,
)
from smbprotocol.security_descriptor import AccessAllowedAce, AclPacket, SDControl, SIDPacket, SMB2CreateSDBuffer

from storage.vast.errors import VastShareAclError

# access masks, as Windows' permission dialog names them
READ_CONTROL = 0x20000
WRITE_DAC = 0x40000
SYNCHRONIZE = 0x100000
FULL_CONTROL = 0x1F01FF
MODIFY = 0x1301BF


@dataclass(frozen=True)
class Ace:
    """An access-allowed entry: a SID (S-1-5-21-...), its rights, and its smbprotocol AceFlags (0: this folder only)."""

    sid: str
    mask: int
    flags: int = 0


def build_protected_dacl(aces: Iterable[Ace]) -> SMB2CreateSDBuffer:
    """
    A security descriptor holding only a protected DACL of these entries, so the owner and group are left alone.
    :raises ValueError: if there are no entries, which would lock everyone out
    """
    entries = []
    for ace in aces:
        sid = SIDPacket()
        sid.from_string(ace.sid)
        entry = AccessAllowedAce()
        entry["mask"] = ace.mask
        entry["ace_flags"] = ace.flags
        entry["sid"] = sid
        entries.append(entry)
    if not entries:
        raise ValueError("refusing to write an empty DACL: it would lock everyone out")
    acl = AclPacket()
    acl["aces"] = entries
    descriptor = SMB2CreateSDBuffer()
    descriptor["control"].set_flag(SDControl.SELF_RELATIVE)
    descriptor["control"].set_flag(SDControl.DACL_PROTECTED)
    descriptor.set_dacl(acl)
    return descriptor


def allowed_aces(descriptor: SMB2CreateSDBuffer) -> list[Ace]:
    """The access-allowed entries of a descriptor's DACL, in order; deny entries are left out."""
    dacl = descriptor.get_dacl()
    if dacl is None:
        return []
    return [
        Ace(str(entry["sid"].get_value()), entry["mask"].get_value(), entry["ace_flags"].get_value())
        for entry in dacl["aces"].get_value()
        if isinstance(entry, AccessAllowedAce)
    ]


def missing_aces(expected: Iterable[Ace], actual: Iterable[Ace]) -> list[Ace]:
    """
    The expected entries ``actual`` lacks. Extra entries are allowed (VAST shows one for the owner), SYNCHRONIZE is
    ignored (VAST adds it), and an inherited entry doesn't count.
    """
    present = {(ace.sid, ace.mask | SYNCHRONIZE, ace.flags) for ace in actual}
    return [ace for ace in expected if (ace.sid, ace.mask | SYNCHRONIZE, ace.flags) not in present]


def read_security(fd) -> SMB2CreateSDBuffer:
    """The owner, group and DACL of an open smbprotocol handle."""
    request = SMB2QueryInfoRequest()
    request["info_type"] = InfoType.SMB2_0_INFO_SECURITY
    request["output_buffer_length"] = 65536
    request["additional_information"] = (
        InfoAdditionalInformation.OWNER_SECURTIY_INFORMATION  # sic, smbprotocol's spelling
        | InfoAdditionalInformation.GROUP_SECURITY_INFORMATION
        | InfoAdditionalInformation.DACL_SECURITY_INFORMATION
    )
    request["file_id"] = fd.file_id
    response = SMB2QueryInfoResponse()
    response.unpack(_send(fd, request))
    descriptor = SMB2CreateSDBuffer()
    descriptor.unpack(response["buffer"].get_value())
    return descriptor


def write_dacl(fd, descriptor: SMB2CreateSDBuffer) -> None:
    """Set the DACL of an open smbprotocol handle from a descriptor."""
    request = SMB2SetInfoRequest()
    request["info_type"] = InfoType.SMB2_0_INFO_SECURITY
    request["additional_information"] = InfoAdditionalInformation.DACL_SECURITY_INFORMATION
    request["file_id"] = fd.file_id
    request["buffer"] = descriptor
    SMB2SetInfoResponse().unpack(_send(fd, request))


def _send(fd, request) -> bytes:
    """Send a request on an open handle's session and tree; raises smbprotocol's error if the server refuses it."""
    sent = fd.connection.send(request, sid=fd.tree_connect.session.session_id, tid=fd.tree_connect.tree_connect_id)
    return fd.connection.receive(sent)["data"].get_value()


def set_protected_dacl(
    host: str, share: str, username: str, password: str, aces: Iterable[Ace], *, owner: str | None = None
) -> list[Ace]:
    """
    Replace a share root's DACL with a protected one holding ``aces``, leaving the owner alone. The root is opened
    for exactly READ_CONTROL and WRITE_DAC, and the DACL is read back on the same handle.
    :param username: DOMAIN\\user or user@domain, logged in with NTLM
    :param owner: if given, the SID the root must be owned by: checked first, and nothing is written if it isn't.
        The owner keeps implicit rights, changing permissions among them, whatever the DACL says.
    :return: the access-allowed entries read back
    :raises SMBOSError: if the root can't be opened, e.g. with STATUS_ACCESS_DENIED once this has been done
    :raises VastShareAclError: if the owner is wrong, or any of ``aces`` is missing when read back
    """
    aces = list(aces)
    descriptor = build_protected_dacl(aces)
    # a cache of its own: smbclient's default one is global, and would keep this session open for other callers
    connection_cache = {}
    try:
        with smbclient.open_file(
            rf"\\{host}\{share}",
            mode="rb",
            buffering=0,
            file_type="dir",
            desired_access=READ_CONTROL | WRITE_DAC,
            share_access="rwd",
            username=username,
            password=password,
            auth_protocol="ntlm",
            connection_cache=connection_cache,
        ) as directory:
            if owner is not None:
                found = read_security(directory.fd).get_owner()
                if found is None or str(found) != owner:
                    raise VastShareAclError(
                        rf"\\{host}\{share} is owned by {found}, not {owner}: leaving its ACL as it is"
                    )
            write_dacl(directory.fd, descriptor)
            # on the same handle: the account may have just written away its own access
            stored = allowed_aces(read_security(directory.fd))
    finally:
        smbclient.reset_connection_cache(fail_on_error=False, connection_cache=connection_cache)
    missing = missing_aces(aces, stored)
    if missing:
        listed = ", ".join(f"{ace.sid} {ace.mask:#x} flags {ace.flags:#x}" for ace in missing)
        raise VastShareAclError(rf"the DACL read back from \\{host}\{share} lacks {listed}")
    return stored
