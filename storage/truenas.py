import logging
from pathlib import PurePosixPath

from coldfront_utils import validate_posix_path
from coldfront_utils.tasks import reschedulable

from coldfront.core.allocation.models import Allocation
from coldfront.core.resource.models import Resource

from .utils import (
    ActiveDirectoryNotReadyError,
    BatchTally,
    get_client_config,
    lookup_ad_entries,
    record_reported_quota,
    records_quota_update_state,
    records_share_creation_state,
    require_path_attribute_type,
)

logger = logging.getLogger(__name__)


@records_quota_update_state
def set_quota(native_path: str, quota_bytes: int, client_config_id: str, allocation_pk: int) -> None:
    """Task entry point: resize a quota. The decorator records the outcome on the allocation."""
    tc = get_truenas_client(client_config_id)
    truenas_path = native_path.strip()  # remove any leading or trailing whitespace
    validate_posix_path(truenas_path)  # validate the path before using it to set the quota
    share_details = tc.get_dataset_info(truenas_path, details=True)
    if not share_details:
        raise ValueError(f"Dataset {truenas_path} does not exist. Please create it first.")
    # truenas path looks like f"/mnt/{conf['parent_dataset']}/{project_name}"
    if share_details["refquota"]["parsed"] == quota_bytes:
        # update_quota raises for a quota that's already set; a re-run must not fail for a quota in place
        logger.info(f"Quota for path {truenas_path} is already {quota_bytes / 10**12} TB")
    else:
        logger.info(f"Setting quota for path {truenas_path} to {quota_bytes / 10**12} TB")
        tc.update_quota(truenas_path, quota_bytes)
    write_back_quota(truenas_path, client_config_id, allocation_pk)


def write_back_quota(native_path: str, client_config_id: str, allocation_pk: int) -> None:
    """Record the quota TrueNAS now reports for the dataset on the allocation, as the nightly batch does.

    Called once a quota update or share creation has done its work on TrueNAS. A failure here is logged,
    not raised: the work is done, and the next batch run records the quota.
    """
    truenas_path = native_path.strip()
    try:
        dataset = get_truenas_client(client_config_id).get_dataset_info(truenas_path)
        if not dataset:
            raise ValueError(f"no dataset at {truenas_path}")
        record_reported_quota(Allocation.objects.get(pk=allocation_pk), dataset["quota"])
    except Exception as error:
        logger.warning(f"Couldn't record the quota TrueNAS reports for allocation {allocation_pk}: {error}")


def get_quotas_batch(resource_id, client_config_id):
    require_path_attribute_type("truenas_path")
    tc = get_truenas_client(client_config_id)
    all_quotas = tc.get_all_datasets()

    resource = Resource.objects.get(id=resource_id)
    allocations = resource.allocation_set.distinct()
    # get allocation info from TrueNAS API and update allocation attributes in coldfront
    tally = BatchTally()
    for allocation in allocations:
        storage_path_attr = allocation.allocationattribute_set.filter(
            allocation_attribute_type__name="truenas_path"
        ).first()
        if storage_path_attr:
            storage_path = storage_path_attr.value.strip()  # remove any leading or trailing whitespace
            try:
                r = [q for q in all_quotas if q["mountpoint"] == storage_path]
                if not r:
                    # TrueNAS answered and has no dataset there: a wrong path or a share not made yet, not a fault
                    logger.warning(f"No TrueNAS dataset for allocation {allocation} with path {storage_path}")
                    tally.unmatched += 1
                    continue
                record_reported_quota(allocation, r[0]["quota"])
                tally.updated += 1

            except Exception as e:
                logger.error(
                    f"Error getting quota info from TrueNAS for allocation {allocation} with path {storage_path}: {e}"
                )
                tally.failed += 1
        else:
            logger.warning(f"Allocation {allocation} does not have a Storage Path attribute")
            tally.skipped += 1
    return tally.task_result()


@records_share_creation_state
def create_share(
    native_path: str, quota_bytes: int, owner: str, group: str, client_config_id: str, allocation_pk: int
) -> None:
    """Task entry point: provision a share. The decorator records the outcome on the allocation."""
    provision_share(native_path, quota_bytes, owner, group, client_config_id)
    write_back_quota(native_path, client_config_id, allocation_pk)


def provision_share(native_path: str, quota_bytes: int, owner: str, group: str, client_config_id: str) -> None:
    """Create the TrueNAS dataset, quota and shares for a path.

    Raises on failure and records no allocation state, so that callers which retry or do more work
    can own the share creation state for the whole of their own task.
    """
    truenas_path = native_path.strip()  # remove any leading or trailing whitespace
    validate_posix_path(truenas_path)  # validate the path before using it to set the quota

    tc = get_truenas_client(client_config_id)
    # check if share exists
    logger.debug("checking share details...")
    share_details = tc.check_share_details(truenas_path, quota_bytes, 0, 0)
    # based on share details, request share creation
    if (
        share_details["dataset_exists"]
        and share_details["quota_matches"]
        and share_details["starfish_share_exists"]
        and share_details["globus_share_exists"]
    ):
        logger.info(f"Share {truenas_path} already exists with quota {quota_bytes / 10**12} TB. No action needed.")
        return

    logger.info(f"creating/updating share on tier2 for path {truenas_path} with quota {quota_bytes / 10**12} TB...")
    # the owner's uid and the group's gid for the dataset
    user_entry, group_entry = lookup_ad_entries(owner, group)
    tc.create_project_share(
        truenas_path,
        quota_bytes,
        user_entry["uidNumber"][0],
        group_entry["gidNumber"][0],
        create_dataset=(not share_details["dataset_exists"]),
        create_globus_share=(not share_details["globus_share_exists"]),
        create_starfish_share=(not share_details["starfish_share_exists"]),
        create_gateway_share=(not share_details["gateway_share_exists"]),
    )
    logger.info(f"Share {truenas_path} created with quota {quota_bytes}")


@records_share_creation_state
@reschedulable(retry_on=(ActiveDirectoryNotReadyError,), retries=5, wait=5)
def create_share_wait_for_group(
    native_path: str,
    quota_bytes: int,
    owner: str,
    group: str,
    client_config_id: str,
    allocation_pk: int,
):
    """Task entry point: create_share, but waiting for the group to reach AD (@reschedulable)."""
    # the action, not the create_share task: nesting the tasks would nest their state handling
    provision_share(native_path, quota_bytes, owner, group, client_config_id)
    write_back_quota(native_path, client_config_id, allocation_pk)


#: the client config settings create_folder_share gives a new folder
FOLDER_SETTINGS = ("folder_uid", "folder_gid", "folder_mode")


@records_share_creation_state
def create_folder_share(
    native_path: str, quota_bytes: int | None, owner: str, group: str, client_config_id: str, allocation_pk: int
) -> None:
    """Task entry point: storage that's a plain folder directly under the client's parent dataset (Tier 3,
    in cold), not a dataset: no quota and no shares. The folder gets the client config's folder_uid,
    folder_gid and folder_mode; quota_bytes, owner and group are taken as create_share passes them, and
    not used. An existing folder is never changed: it counts as made, unless it's 700 and root's as a
    failed run leaves it. The decorator records the outcome on the allocation."""
    uid, gid, mode = folder_settings(client_config_id)

    truenas_path = PurePosixPath(native_path.strip())
    validate_posix_path(str(truenas_path))
    tc = get_truenas_client(client_config_id)
    parent = PurePosixPath(f"/mnt/{tc.parent_dataset}")
    if truenas_path.parent != parent:
        raise ValueError(f"{truenas_path} isn't a folder directly under {parent}")

    folder_name = truenas_path.name
    existing = tc.get_folder_info(folder_name)
    if existing:
        if existing.get("type") != "DIRECTORY":
            raise ValueError(f"{truenas_path} exists and isn't a folder (it's a {existing.get('type')})")
        found = (existing["uid"], existing["gid"], existing["mode"] & 0o7777)
        if found != (uid, gid, int(mode, 8)) and found[0] == 0 and found[2] == 0o700:
            # what a failed run leaves: create_folder makes the folder 700 and root's before setperm. Not
            # taken as made, and not changed: an admin looks at why that run failed
            raise ValueError(
                f"{truenas_path} already exists with owner {found[0]}, group {found[1]}, mode {found[2]:o}, as a "
                "failed run leaves it; it's left as it is"
            )
        # made by hand, or under an earlier config: in use, so it counts as made and isn't changed
        logger.info(f"Folder {truenas_path} already exists (owner {found[0]}, group {found[1]}, mode {found[2]:o})")
        return
    logger.info(f"Creating folder {truenas_path}")
    tc.create_folder(folder_name, uid=uid, gid=gid, mode=mode)


def folder_settings(client_config_id: str) -> tuple[int, int, str]:
    """The client config's folder_uid, folder_gid and folder_mode, checked before anything is made: ids
    are ints, and the mode a string of three octal digits."""
    client_config = get_client_config(client_config_id)
    missing = [setting for setting in FOLDER_SETTINGS if setting not in client_config]
    if missing:
        raise ValueError(f"TrueNAS client {client_config_id!r} has no {', '.join(missing)} for new folders")
    uid, gid, mode = (client_config[setting] for setting in FOLDER_SETTINGS)
    for setting, value in (("folder_uid", uid), ("folder_gid", gid)):
        # bool is an int subclass, and True isn't an id
        if type(value) is not int:
            raise ValueError(f"TrueNAS client {client_config_id!r} has {setting} {value!r}: it must be an int")
    # TrueNAS takes only 000 to 777 (no setgid), and would refuse anything else after making the folder
    if not isinstance(mode, str) or len(mode) != 3 or any(c not in "01234567" for c in mode):
        raise ValueError(
            f"TrueNAS client {client_config_id!r} has folder_mode {mode!r}: it must be a string of three octal "
            'digits, e.g. "770"'
        )
    return uid, gid, mode


def get_truenas_client(client_config_id):
    client_config = get_client_config(client_config_id)
    from truenas_utils import TrueNASClient

    cl = TrueNASClient(
        client_config["api_key"],
        client_config["host"],
        client_config["parent_dataset"],
        verify_ssl=client_config["verify_certs"],
    )
    cl.starfish_hosts = client_config.get("starfish_hosts", [])
    cl.globus_hosts = client_config.get("globus_hosts", [])
    cl.gateway_hosts = client_config.get("gateway_hosts", [])
    # the kinds of share (starfish, globus, gateway) whose NFS export includes the snapshots; TrueNAS Enterprise only
    cl.expose_snapshots_on = client_config.get("expose_snapshots_on", [])
    return cl
