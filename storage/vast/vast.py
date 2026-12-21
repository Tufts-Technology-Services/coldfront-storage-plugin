import logging
import re
import time
from pathlib import Path

import urllib3
from coldfront_utils import validate_posix_path
from coldfront_utils.tasks import reschedulable
from django.core.cache import cache

from coldfront.core.allocation.models import Allocation
from coldfront.core.resource.models import Resource

from storage.utils import (
    ActiveDirectoryNotReadyError,
    BatchTally,
    get_client_config,
    lookup_ad_entries,
    record_reported_quota,
    records_quota_update_state,
    records_share_creation_state,
    require_path_attribute_type,
)
from storage.vast.errors import VastQuotaListingError, VastQuotaNotFoundError, VastViewNotFoundError

logger = logging.getLogger(__name__)

# an SMB share's ACL entries pass down to everything in it (object and container inherit)
SMB_SHARE_ACE_FLAGS = 0x1 | 0x2
SID_PATTERN = re.compile(r"S-1-\d+(-\d+)+")

# The whole quota listing took 20-31s on RStore (2026-12), and django-q stops a task at 120s, so this
# leaves room to update the allocations afterwards
QUOTA_LISTING_TIMEOUT = urllib3.Timeout(connect=10, read=75)
# how long a listing is kept, for every task using the same client config
QUOTA_LISTING_CACHE_SECONDS = 60 * 60
# How long one task may hold the listing to itself: longer than the listing can take (connect, read
# and a second connect), shorter than django-q's 120s. A task stopped while listing frees it this way
QUOTA_LISTING_LOCK_SECONDS = 100
# How long a failed listing is kept, so the tasks that were waiting on it fail with its error rather
# than each sending the same slow listing again; about a task's lifetime
QUOTA_LISTING_FAILURE_SECONDS = 120
# how often a waiting task checks for the listing
QUOTA_LISTING_POLL_SECONDS = 2


def get_quotas_batch(resource_id, client_config_id):
    # get allocation info from vast api and update allocation attributes in coldfront
    resource = Resource.objects.get(id=resource_id)
    client_config = get_client_config(client_config_id)
    require_path_attribute_type(client_config["native_path_attribute_name"])
    allocations = resource.allocation_set.distinct()
    # one VAST call for the whole run, so VAST being down fails it once with VAST's own error,
    # rather than every allocation waiting out the client's timeout and retries in turn
    all_quotas = get_all_quotas(client_config_id)
    tally = BatchTally()
    for allocation in allocations:
        native_path_attr = allocation.allocationattribute_set.filter(
            allocation_attribute_type__name=client_config["native_path_attribute_name"]
        ).first()
        if native_path_attr:
            vast_path = native_path_attr.value.strip()  # remove any leading or trailing whitespace
            logger.info(f"Getting quota for allocation {allocation.pk} with path {vast_path}")
            try:
                # validates the path, inside the try so that one bad path fails only its own allocation
                record_reported_quota(allocation, quota_limit_bytes(find_quota(all_quotas, vast_path)))
                tally.updated += 1

            except VastQuotaNotFoundError as e:
                # VAST answered and has no quota there: a wrong path or a share not made yet, not a fault
                logger.warning(f"No VAST quota for allocation {allocation} with path {vast_path}: {e}")
                tally.unmatched += 1
            except Exception as e:
                logger.error(f"Error getting quota info for allocation {allocation} with path {vast_path}: {e}")
                tally.failed += 1
        else:
            logger.warning(
                f"Allocation {allocation} does not have a vast_path attribute and will be skipped in quota retrieval task"
            )
            tally.skipped += 1
    return tally.task_result()


def quota_limit_bytes(quota: dict) -> int:
    """The size of a VAST quota, as ColdFront records it: the soft limit, else the hard limit, else 0."""
    if quota.get("soft_limit") is not None:
        return quota["soft_limit"]
    if quota.get("hard_limit") is not None:
        return quota["hard_limit"]
    return 0


def get_quota(native_path: str, client_config_id: str) -> dict:
    # get_all_quotas keeps the listing for an hour
    return find_quota(get_all_quotas(client_config_id), native_path)


def find_quota(all_quotas: list, native_path: str) -> dict:
    """Find the quota for `native_path` in a list from get_all_quotas, without calling VAST."""
    vast_path = native_path.strip()  # remove any leading or trailing whitespace
    validate_posix_path(vast_path)
    logger.info(f"Looking for quota with id {vast_path} in VAST quotas data")
    res = [q for q in all_quotas if q["path"] == vast_path]
    if len(res) > 0:
        return res[0]
    else:
        raise VastQuotaNotFoundError(f"No matching quota found in cached VAST quotas for path {vast_path}")


def get_all_quotas(client_config_id: str) -> list:
    """
    Every quota on the client config's VAST, kept for an hour. The batch tasks for one client config
    start together, so only one of them asks VAST; the rest wait for its listing.
    :raises VastQuotaListingError: the listing another task sent, which this one waited on, failed
    """
    # Django's cache is Redis on the hosts, so every django-q worker sees the same keys
    key_prefix = f"storage:vast:quota_listing:{client_config_id}"
    listing_key, failure_key, lock_key = f"{key_prefix}:quotas", f"{key_prefix}:failure", f"{key_prefix}:lock"
    while True:
        all_quotas = cache.get(listing_key)
        if all_quotas is not None:
            return all_quotas
        failure = cache.get(failure_key)
        if failure is not None:
            raise VastQuotaListingError(f"Listing the quotas for client config {client_config_id} failed: {failure}")
        # add() sets the key only if it's missing, so one task gets to list
        if cache.add(lock_key, True, timeout=QUOTA_LISTING_LOCK_SECONDS):
            try:
                all_quotas = fetch_all_quotas(client_config_id)
            except Exception as error:
                cache.set(failure_key, f"{type(error).__name__}: {error}", timeout=QUOTA_LISTING_FAILURE_SECONDS)
                raise
            else:
                cache.set(listing_key, all_quotas, timeout=QUOTA_LISTING_CACHE_SECONDS)
                return all_quotas
            finally:
                cache.delete(lock_key)
        time.sleep(QUOTA_LISTING_POLL_SECONDS)


def fetch_all_quotas(client_config_id: str) -> list:
    """Every quota on the client config's VAST, asked for now, with only the fields the plugin uses."""
    vc = get_vast_client(client_config_id)
    all_quotas = vc.get_quotas(timeout=QUOTA_LISTING_TIMEOUT)
    retained_fields = ["path", "soft_limit", "hard_limit", "pretty_state"]
    return [{field: i[field] for field in retained_fields} for i in all_quotas]


@records_quota_update_state
def set_quota(native_path: str, quota_bytes: int, client_config_id: str, allocation_pk: int) -> None:
    """Task entry point: resize a quota. The decorator records the outcome on the allocation."""
    if not native_path or quota_bytes is None:
        raise ValueError("Missing a VAST Path attribute or quota attribute. Cannot set quota without these attributes.")

    vc = get_vast_client(client_config_id)
    vast_path = native_path.strip()  # remove any leading or trailing whitespace
    validate_posix_path(vast_path)  # validate the path before using it to set the quota
    quota_match = vc.get_quotas(path=Path(vast_path))
    if len(quota_match) == 0:
        raise ValueError(f"No existing quota found for path {vast_path}. Cannot set quota for this path.")
    logger.info(f"Updating quota for path {vast_path} to {quota_bytes / 10**12} TB")
    logger.debug(f"Quota match details: {quota_match[0]}")
    vc.update_quota_size(quota_match[0]["id"], quota_bytes)
    write_back_quota(vast_path, client_config_id, allocation_pk)


def write_back_quota(native_path: str, client_config_id: str, allocation_pk: int) -> None:
    """Record the quota VAST now reports for the path on the allocation, as the nightly batch does. Asks
    VAST directly: the cached listing (get_all_quotas) may predate the change.

    Called once a quota update or share creation has done its work on VAST. A failure here is logged,
    not raised: the work is done, and the next batch run records the quota.
    """
    vast_path = native_path.strip()
    try:
        quotas = get_vast_client(client_config_id).get_quotas(path=Path(vast_path))
        if not quotas:
            raise ValueError(f"no quota at {vast_path}")
        record_reported_quota(Allocation.objects.get(pk=allocation_pk), quota_limit_bytes(quotas[0]))
    except Exception as error:
        logger.warning(f"Couldn't record the quota VAST reports for allocation {allocation_pk}: {error}")


@records_share_creation_state
def create_share(
    native_path: str, quota_bytes: int, owner: str, group: str, client_config_id: str, allocation_pk: int
) -> None:
    """Task entry point: provision a share. The decorator records the outcome on the allocation."""
    provision_share(native_path, quota_bytes, client_config_id)
    write_back_quota(native_path, client_config_id, allocation_pk)


def provision_share(native_path: str, quota_bytes: int, client_config_id: str) -> None:
    """Create the VAST view, quota and protected path for a path.

    Raises on failure and records no allocation state, so that callers which do more work after
    provisioning can own the share creation state for the whole of their own task.
    """
    vc = get_vast_client(client_config_id)
    params = get_vast_params(client_config_id)

    if not native_path or not quota_bytes:
        raise ValueError(
            "Missing a VAST Path attribute or quota attribute. Cannot create share without these attributes."
        )

    validate_posix_path(native_path.strip())  # validate the path before using it to set the quota
    vast_path = Path(
        native_path.strip()
    )  # convert to Path object for easier manipulation and to ensure consistent formatting
    # view create will create the directory
    view = vc.get_views(path=vast_path)
    if len(view) > 0:
        logger.warning(f"{vast_path} View already exists")
    else:
        share_name = None if not params.get("include_share") else f"{vast_path.name}$"
        logger.info(f"Creating view {vast_path}")
        vc.add_view(
            path=vast_path,
            protocols=params.get("protocols"),
            policy_id=params.get("view_policy_id"),
            share_name=share_name,
        )
    add_quota_and_protected_path(vc, params, vast_path, quota_bytes)


def add_quota_and_protected_path(vc, params: dict, vast_path: Path, quota_bytes: int) -> None:
    """Give a view its quota and protected path, if it does not already have them."""
    quota_obj = vc.get_quotas(path=vast_path)
    if len(quota_obj) > 0:
        logger.warning(f"{vast_path} Quota already exists")
    else:
        soft_limit = quota_bytes
        margin_percent = params.get("quota_margin_percent", 0)
        if margin_percent > 0:
            soft_limit = int(quota_bytes * (100 - margin_percent) / 100)
        logger.info(
            f"Creating quota for {vast_path} with hard limit {quota_bytes / 10**12} TB and soft limit {soft_limit / 10**12} TB"
        )
        vc.add_quota(name=vast_path.name, path=vast_path, hard_limit=quota_bytes, soft_limit=soft_limit)
    protected_path = vc.get_protected_paths(source_dir=vast_path)
    if len(protected_path) > 0:
        logger.warning(f"{vast_path} Protected path already exists")
    else:
        logger.info(
            f"Creating protected path for {vast_path} with snapshot name {params.get('snapshot_name_template').format(vast_path.name)}"
        )
        vc.add_protected_path(
            name=params.get("snapshot_name_template").format(vast_path.name),
            source_dir=vast_path,
            tenant_id=params.get("tenant_id"),
            protection_policy_id=params.get("protection_policy_id"),
        )


@records_share_creation_state
@reschedulable(retry_on=(ActiveDirectoryNotReadyError,), retries=5, wait=5)
def create_smb_share(
    native_path: str,
    quota_bytes: int,
    owner: str,
    group: str,
    client_config_id: str,
    allocation_pk: int,
) -> None:
    """Task entry point: provision an SMB share. The decorator records the outcome.

    Waits for the group to reach AD, as the NFS share tasks do: it runs again every 5 minutes, up to
    5 times, while the group isn't there yet or AD can't be reached (@reschedulable).
    """
    provision_smb_share(native_path, quota_bytes, group, client_config_id)
    write_back_quota(native_path, client_config_id, allocation_pk)


def provision_smb_share(native_path: str, quota_bytes: int, group: str, client_config_id: str) -> None:
    """Create the VAST SMB view, quota and protected path for a path.

    Raises on failure and records no allocation state, for the same reason as provision_share.
    """
    vc = get_vast_client(client_config_id)
    params = get_vast_params(client_config_id)
    # RStore's groups are SMB-only, with no POSIX gid: only the group itself must exist
    _, group_info = lookup_ad_entries(group=group, require_gid=False)
    if not native_path or not quota_bytes:
        raise ValueError(
            "Missing a VAST Path attribute or quota attribute. Cannot create share without these attributes."
        )

    validate_posix_path(native_path.strip())  # validate the path before using it to set the quota
    vast_path = Path(
        native_path.strip()
    )  # convert to Path object for easier manipulation and to ensure consistent formatting
    aces = smb_share_aces(params, group_info.get("objectSid")[0])  # before anything is made
    share_name = f"{vast_path.name}$"
    # view create will create the directory, which inherits its ACL until set_share_acl replaces it
    view_existed = len(vc.get_views(path=vast_path)) > 0
    if view_existed:
        logger.warning(f"{vast_path} View already exists")
    else:
        logger.info(f"Creating SMB view {vast_path}")
        vc.add_view(
            path=vast_path,
            protocols=params.get("protocols"),
            policy_id=params.get("view_policy_id"),
            share_name=share_name,
        )
    set_share_acl(params, share_name, aces, view_existed)
    add_quota_and_protected_path(vc, params, vast_path, quota_bytes)


def smb_share_aces(params: dict, group_sid: str) -> list:
    """The Windows ACL entries a new SMB share gets: the client config's standing ones, then the project group's.

    Each passes down to everything in the share. The group gets Modify, as on the shares staff made by hand.
    Raises ValueError, before anything is made, if the client config's SMB settings (smb_share_owner included,
    which set_share_acl checks) are missing or wrong.
    """
    from storage.vast import smb_acl

    rights_by_name = {"full": smb_acl.FULL_CONTROL, "modify": smb_acl.MODIFY}
    for key in ("smb_host", "smb_user", "smb_password"):
        if not params.get(key):
            raise ValueError(f"The VAST client config has no {key}, which SMB shares need")
    if not SID_PATTERN.fullmatch(str(params.get("smb_share_owner") or "")):
        raise ValueError(
            f"The VAST client config's smb_share_owner, which SMB shares need, isn't a SID: "
            f"{params.get('smb_share_owner')!r}"
        )
    if params.get("smb_share_acl") is None:
        raise ValueError("The VAST client config has no smb_share_acl, which SMB shares need (it may be empty)")
    aces = []
    for entry in [*params["smb_share_acl"], {"sid": group_sid, "rights": "modify"}]:
        if not entry.get("sid"):
            raise ValueError(f"An smb_share_acl entry in the VAST client config has no sid: {entry}")
        if not SID_PATTERN.fullmatch(entry["sid"]):
            raise ValueError(f"Not a SID (S-1-5-21-...) in smb_share_acl entry {entry}")
        rights = rights_by_name.get(str(entry.get("rights", "")).lower())
        if rights is None:
            raise ValueError(f"Unknown rights in smb_share_acl entry {entry}: expected one of {list(rights_by_name)}")
        aces.append(smb_acl.Ace(entry["sid"], rights, SMB_SHARE_ACE_FLAGS))
    return aces


def set_share_acl(params: dict, share_name: str, aces: list, view_existed: bool) -> None:
    """Replace a new share's Windows ACL over SMB (storage.vast.smb_acl), as the client config's SMB account.

    That account can open a share only until its ACL is set, so for a view that already existed, being refused
    means there's nothing to do: an earlier run set it, or staff made the share by hand. For a view just made,
    it's an error.
    """
    from smbprotocol.exceptions import SMBOSError
    from smbprotocol.header import NtStatus

    from storage.vast import smb_acl

    logger.info(f"Setting the Windows ACL of SMB share {share_name}")
    try:
        smb_acl.set_protected_dacl(
            params["smb_host"],
            share_name,
            params["smb_user"],
            params["smb_password"],
            aces,
            owner=params["smb_share_owner"],
        )
    except SMBOSError as error:
        if not (view_existed and error.ntstatus == NtStatus.STATUS_ACCESS_DENIED):
            raise
        logger.warning(
            f"SMB share {share_name} already existed and {params['smb_user']} can't open it, so its ACL was set "
            "before (by an earlier run, or by hand): leaving it as it is"
        )


def check_folder(native_path: str, client_config_id: str):
    from vast_api_client import VastNotFoundError

    vast_path = native_path.strip()  # remove any leading or trailing whitespace
    validate_posix_path(vast_path)  # validate the path before using it to get the folder
    vc = get_vast_client(client_config_id)
    try:
        return vc.get_folder(vast_path)
    except VastNotFoundError as e:
        logger.error(f"Error checking folder for path {native_path} in VAST: {e}")
        raise VastViewNotFoundError(f"Folder not found for path {native_path} in VAST: {e}") from e


def get_vast_client(client_config_id: str):
    from vast_api_client import VASTClient

    client_config = get_client_config(client_config_id)
    return VASTClient(
        host=client_config.get("host"), user=client_config.get("user"), password=client_config.get("password")
    )


def get_vast_params(client_config_id: str):
    """Helper function to extract and validate parameters from the client config for a given client_id."""
    from vast_api_client import ProtocolEnum

    client_config = get_client_config(client_config_id)
    margin_percent = int(client_config.get("quota_margin_percent", 0))
    if margin_percent < 0 or margin_percent >= 100:
        logger.warning(
            f"Invalid quota margin percent {margin_percent} in VAST client config. It should be between 0 and 100. Defaulting to 0."
        )
        margin_percent = 0
    protocols = client_config.get("protocols", [])
    valid_protocols = []
    for protocol in protocols:
        try:
            valid_protocols.append(ProtocolEnum(protocol))
        except ValueError as e:
            logger.warning(f"Invalid protocol {protocol} in VAST client config.")
            raise e
    include_share = client_config.get("include_share", False)
    if not isinstance(include_share, bool):
        raise ValueError(f"Invalid include_share value {include_share} in VAST client config. It should be a boolean.")
    return {
        "include_share": include_share,
        "view_policy_id": int(client_config.get("view_policy_id")),
        "protection_policy_id": int(client_config.get("protection_policy_id")),
        "tenant_id": int(client_config.get("tenant_id")),
        "protocols": valid_protocols,
        "quota_margin_percent": margin_percent,
        "snapshot_name_template": str(client_config.get("snapshot_name_template")),
        "cluster_path_template": str(client_config.get("cluster_path_template", "/cluster/{directory_name}")),
        # SMB shares: the account that sets their Windows ACL, and the entries every share gets besides its group's
        "smb_host": client_config.get("smb_host"),
        "smb_user": client_config.get("smb_user"),
        "smb_password": client_config.get("smb_password"),
        "smb_share_owner": client_config.get("smb_share_owner"),
        "smb_share_acl": client_config.get("smb_share_acl"),
    }


def native_path_to_cluster_path(vast_path: str, client_config_id: str) -> str:
    vast_params = get_vast_params(client_config_id=client_config_id)
    cluster_path_template = vast_params.get("cluster_path_template")
    return cluster_path_template.format(directory_name=Path(vast_path).name.lstrip("/"))
