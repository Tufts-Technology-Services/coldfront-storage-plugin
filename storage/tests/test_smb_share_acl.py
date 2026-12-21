"""provision_smb_share's Windows ACL: the entries a new RStore share gets, and when it gets them."""

import copy
from unittest.mock import call, patch

import pytest
from smbprotocol.exceptions import SMBOSError
from smbprotocol.security_descriptor import AceFlags

from storage.constants import ProvisionStatus
from storage.tests.helpers import state_of
from storage.vast import vast
from storage.vast.errors import VastShareAclError
from storage.vast.smb_acl import FULL_CONTROL, MODIFY, Ace

DOMAIN = "S-1-5-21-1000-2000-3000"
ADMINS = f"{DOMAIN}-1001"
SUPPORT = f"{DOMAIN}-1002"
PROJECT = f"{DOMAIN}-1003"
INHERIT = AceFlags.OBJECT_INHERIT_ACE | AceFlags.CONTAINER_INHERIT_ACE
ACCESS_DENIED = 0xC0000022

RSTORE = {
    "client_key": "rstore-test",
    "type": "vast",
    "host": "vast.example.edu",
    "user": "coldfront",
    "password": "vms-secret",
    "include_share": True,
    "view_policy_id": 5,
    "protection_policy_id": 6,
    "tenant_id": 1,
    "protocols": ["SMB"],
    "snapshot_name_template": "{0}_smb_snap",
    "smb_host": "smb.example.edu",
    "smb_user": "EXAMPLE\\svc",
    "smb_password": "smb-secret",
    "smb_share_owner": ADMINS,
    "smb_share_acl": [
        {"sid": ADMINS, "rights": "full"},
        {"sid": SUPPORT, "rights": "modify"},
    ],
}

SHARE_ACES = [
    Ace(ADMINS, FULL_CONTROL, INHERIT),
    Ace(SUPPORT, MODIFY, INHERIT),
    Ace(PROJECT, MODIFY, INHERIT),
]


@pytest.fixture
def rstore(settings):
    settings.STORAGE_PLUGIN_CLIENTS = [copy.deepcopy(RSTORE)]
    return settings.STORAGE_PLUGIN_CLIENTS[0]


@pytest.fixture
def ad(ad_search):
    """conftest's stand-in ADSearch, with an SMB-only project group."""
    ad_search.get_ad_group.return_value = {"objectSid": [PROJECT], "gidNumber": []}
    return ad_search


@pytest.fixture
def vms():
    """The VAST client, with nothing there yet."""
    with patch("storage.vast.vast.get_vast_client") as get_client:
        client = get_client.return_value
        client.get_views.return_value = []
        client.get_quotas.return_value = []
        client.get_protected_paths.return_value = []
        yield client


@pytest.fixture
def set_dacl():
    with patch("storage.vast.smb_acl.set_protected_dacl") as set_protected_dacl:
        set_protected_dacl.return_value = SHARE_ACES
        yield set_protected_dacl


def provision():
    vast.provision_smb_share("/smb/lab", 10**12, "rstore-lab", "rstore-test")


# --- the entries


def test_a_new_share_gets_the_standing_entries_and_the_project_group(rstore, ad, vms, set_dacl):
    provision()
    set_dacl.assert_called_once_with("smb.example.edu", "lab$", "EXAMPLE\\svc", "smb-secret", SHARE_ACES, owner=ADMINS)


def test_the_view_is_made_without_acls(rstore, ad, vms, set_dacl):
    # VAST ignores them: the folder keeps what it inherits until the DACL is set over SMB
    provision()
    vms.add_view.assert_called_once()
    assert vms.add_view.call_args.kwargs.get("acls") is None
    vms.create_acl_from_str.assert_not_called()


def test_the_acl_is_set_after_the_view_and_before_the_quota(rstore, ad, vms, set_dacl):
    vms.attach_mock(set_dacl, "set_protected_dacl")
    provision()
    names = [name for name, *_ in vms.mock_calls if name in ("add_view", "set_protected_dacl", "add_quota")]
    assert names == ["add_view", "set_protected_dacl", "add_quota"]


# --- the settings


@pytest.mark.parametrize("key", ["smb_host", "smb_user", "smb_password", "smb_share_owner", "smb_share_acl"])
def test_missing_smb_settings_fail_before_anything_is_made(rstore, ad, vms, set_dacl, key):
    del rstore[key]
    with pytest.raises(ValueError, match=key):
        provision()
    vms.add_view.assert_not_called()
    set_dacl.assert_not_called()


@pytest.mark.parametrize(
    "entry, match",
    [
        ({"sid": ADMINS, "rights": "everything"}, "rights"),
        ({"sid": "TUFTS\\admins", "rights": "full"}, "SID"),
        ({"rights": "full"}, "sid"),
    ],
)
def test_a_bad_standing_entry_fails_before_anything_is_made(rstore, ad, vms, set_dacl, entry, match):
    rstore["smb_share_acl"] = [entry]
    with pytest.raises(ValueError, match=match):
        provision()
    vms.add_view.assert_not_called()


def test_a_bad_owner_fails_before_anything_is_made(rstore, ad, vms, set_dacl):
    rstore["smb_share_owner"] = "TUFTS\\TTS_RSCH_SHARE_ADMIN"
    with pytest.raises(ValueError, match="smb_share_owner"):
        provision()
    vms.add_view.assert_not_called()


def test_rights_names_ignore_case(rstore, ad, vms, set_dacl):
    rstore["smb_share_acl"] = [{"sid": ADMINS, "rights": "Full"}]
    provision()
    assert set_dacl.call_args.args[4][0] == Ace(ADMINS, FULL_CONTROL, INHERIT)


# --- when the account can't open the share


def test_an_existing_share_the_account_cant_open_is_left_alone(rstore, ad, vms, set_dacl):
    # a re-run after the ACL was set (the account gave up its access then), or a share made by hand
    vms.get_views.return_value = [{"id": 1}]
    set_dacl.side_effect = SMBOSError(ACCESS_DENIED, r"\\smb.example.edu\lab$")
    provision()
    vms.add_view.assert_not_called()
    vms.add_quota.assert_called_once()


def test_a_new_share_the_account_cant_open_fails(rstore, ad, vms, set_dacl):
    # a folder VAST has just made should give the account access: something is wrong with /smb's entry
    set_dacl.side_effect = SMBOSError(ACCESS_DENIED, r"\\smb.example.edu\lab$")
    with pytest.raises(SMBOSError):
        provision()
    vms.add_quota.assert_not_called()


def test_an_existing_share_with_another_smb_error_fails(rstore, ad, vms, set_dacl):
    vms.get_views.return_value = [{"id": 1}]
    set_dacl.side_effect = SMBOSError(0xC00000CC, r"\\smb.example.edu\lab$")  # STATUS_BAD_NETWORK_NAME
    with pytest.raises(SMBOSError):
        provision()


def test_an_existing_share_the_account_can_open_gets_the_acl(rstore, ad, vms, set_dacl):
    # e.g. the task failed after making the view and before the ACL, and is run again
    vms.get_views.return_value = [{"id": 1}]
    provision()
    set_dacl.assert_called_once()


# --- the task records the outcome


@pytest.fixture
def allocation(storage_resource, make_allocation, project):
    return make_allocation(project, storage_resource)


@patch("storage.vast.vast.write_back_quota")
def test_a_failed_acl_fails_the_task(mock_write_back, rstore, ad, vms, set_dacl, allocation):
    set_dacl.side_effect = VastShareAclError("the DACL read back lacks ...")
    with pytest.raises(VastShareAclError):
        vast.create_smb_share("/smb/lab", 10**12, "o", "rstore-lab", "rstore-test", allocation.pk)
    assert state_of(allocation) == ProvisionStatus.FAILED
    assert mock_write_back.call_args_list == []


@patch("storage.vast.vast.write_back_quota")
def test_a_share_with_its_acl_succeeds(mock_write_back, rstore, ad, vms, set_dacl, allocation):
    vast.create_smb_share("/smb/lab", 10**12, "o", "rstore-lab", "rstore-test", allocation.pk)
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL
    assert mock_write_back.call_args_list == [call("/smb/lab", "rstore-test", allocation.pk)]
