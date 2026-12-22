import logging
import math
from pathlib import PurePosixPath

from coldfront_utils import units_to_bytes, update_allocation_attribute_value
from django.conf import settings
from django_q.tasks import async_task

from coldfront.core.allocation.models import Allocation, AllocationAttribute, AllocationAttributeType, AttributeType

from storage.constants import (
    QUOTA_ATTRIBUTE_NAME,
    QUOTA_UPDATE_TASK_ID_ATTRIBUTE_NAME,
    SHARE_CREATION_TASK_ID_ATTRIBUTE_NAME,
    STORAGE_LOG_ONLY,
    STORAGE_PLUGIN_STORAGE_UNITS,
    STORAGE_RESOURCE_TYPE_NAME,
    ProvisionStatus,
)
from storage.directory_structure.tasks import (
    create_folders,
    create_member_folder,
    folder_task_options,
    member_folder_task_options,
)
from storage.models import StorageHandler
from storage.utils import (
    build_task_result,
    get_allocation_group,
    get_attribute_value,
    get_client_config,
    set_quota_update_state,
    set_share_creation_state,
)

logger = logging.getLogger(__name__)


def lowercase_share_names_required() -> bool:
    """Whether a new share's name must be lowercase: the STORAGE_REQUIRE_LOWERCASE_SHARE_NAMES setting, on by
    default. Only creating a share is checked; existing shares keep their case."""
    return getattr(settings, "STORAGE_REQUIRE_LOWERCASE_SHARE_NAMES", True)


def get_storage_usage_batch():
    """
    Task to get storage usage from storage systems for all storage resources in Coldfront with StorageHandlers
    attribute names: usage_in_bytes, usage_report_date, vast_path, Storage Path
    """
    if STORAGE_LOG_ONLY:
        logger.info(
            "STORAGE_LOG_ONLY is set to True. Skipping actual retrieval of storage usage and just logging info."
        )

    handlers = StorageHandler.objects.all()
    queued, unconfigured = [], []

    for storage_type in handlers:
        get_usage_task = storage_type.get_usage_batch_task if storage_type else None
        if get_usage_task is None:
            logger.warning(f"No usage retrieval task configured for storage system type '{storage_type.resource.name}'")
            unconfigured.append(storage_type.resource.name)
            continue
        queued.append(storage_type.resource.name)
        logger.info(f"Getting usage for resource {storage_type.resource.name}")

        if STORAGE_LOG_ONLY:
            logger.info("--STORAGE_LOG_ONLY")
            logger.info(
                f"Would call task '{get_usage_task}' for resource {storage_type.resource.name} with client id: {storage_type.usage_client_id}"
            )
            continue
        async_task(get_usage_task, storage_type.resource.id, storage_type.usage_client_id)
    return _dispatch_result(queued, unconfigured)


def get_storage_quotas_batch():
    """
    Task to get storage quotas from storage systems for all storage resources in Coldfront with StorageHandlers
    attribute names: quota_report_date, vast_path, Storage Path, Storage Quota (TB)
    """
    if STORAGE_LOG_ONLY:
        logger.info(
            "STORAGE_LOG_ONLY is set to True. Skipping actual retrieval of storage quotas and just logging info."
        )

    handlers = StorageHandler.objects.all()
    queued, unconfigured = [], []

    for storage_type in handlers:
        get_quotas_task = storage_type.get_quotas_batch_task if storage_type else None
        if get_quotas_task is None:
            logger.warning(f"No quota task configured for storage system type '{storage_type.resource.name}'")
            unconfigured.append(storage_type.resource.name)
            continue
        queued.append(storage_type.resource.name)
        logger.info(f"Getting quotas for resource {storage_type.resource.name}")

        if STORAGE_LOG_ONLY:
            logger.info("--STORAGE_LOG_ONLY")
            logger.info(
                f"Would call task '{get_quotas_task}' for resource {storage_type.resource.name} with client id: {storage_type.quota_client_id}"
            )
            continue
        async_task(get_quotas_task, storage_type.resource.id, storage_type.quota_client_id)
    return _dispatch_result(queued, unconfigured)


def _dispatch_result(queued: list, unconfigured: list) -> dict:
    """The task report message for a batch task that queues one task per storage resource."""
    verb = "would have queued (STORAGE_LOG_ONLY)" if STORAGE_LOG_ONLY else "queued"
    message = f"{verb} {len(queued)}: {', '.join(queued) or 'none'}"
    if unconfigured:
        message += f"; no task configured for {', '.join(unconfigured)}"
    return build_task_result(ProvisionStatus.SUCCESSFUL, message)


def allocation_quota(allocation):
    """The allocation's quota (QUOTA_ATTRIBUTE_NAME) as a number, or None if it has none: no attribute, or
    a blank one. An allocation can reach activation without one, e.g. on a resource set not to ask for
    a quota on the request form. Raises ValueError for one that isn't a finite number ("1 TB", "nan"):
    a hand-made quota type may be Text. Converted here rather than with get_attribute(typed=True), which
    returns the string when the conversion fails."""
    quota = (allocation.get_attribute(QUOTA_ATTRIBUTE_NAME, expand=False, typed=False) or "").strip()
    if not quota:
        return None
    number = float(quota)
    if not math.isfinite(number):
        raise ValueError(f"quota {quota!r} isn't a finite number")
    return number


#: the quota update message on a usage-only resource, where a quota change changes nothing on storage
USAGE_ONLY_MESSAGE = "usage-only: nothing changed on storage"


def set_storage_quota(allocation_pk: int, allocation_change_id=None, allocation_attribute_change_id=None):
    """
    Task to update storage quota for an allocation. This is intended to be called when an allocation is created or updated for a resource, in order to ensure that the storage quota for the allocation is updated in the storage system accordingly.
    """
    if STORAGE_LOG_ONLY:
        logger.info("STORAGE_LOG_ONLY is set to True. Skipping actual update of storage quota and just logging info.")

    allocation = Allocation.objects.get(id=allocation_pk)
    storage_handler = get_storage_handler(allocation)
    if storage_handler and storage_handler.usage_only:
        # no quota on the storage system to change. Recorded as successful, not left unrecorded: ticketing
        # holds an approved change request's ticket until an outcome comes, and this isn't a fault to file
        logger.info(f"Allocation {allocation_pk}'s resource is usage-only: its quota isn't changed on storage.")
        set_quota_update_state(allocation, ProvisionStatus.SUCCESSFUL, USAGE_ONLY_MESSAGE, sender=set_storage_quota)
        return
    # Whether the share exists isn't decided from share_creation_state, which goes stale when a share is
    # made by hand: the backend's set_quota task looks it up and records a failure if it isn't there.
    set_quota_update_state(allocation, ProvisionStatus.STARTED, sender=set_storage_quota)
    if storage_handler and storage_handler.set_quota_task and storage_handler.quota_client_id:
        client_config = get_client_config(storage_handler.quota_client_id)
        try:
            new_quota = allocation_quota(allocation)  # todo: make sure this contains the new value.
        except ValueError as error:
            # recorded, not raised: this runs inside the admin's request; the exception goes with the signal
            logger.error(f"Allocation {allocation_pk} has an invalid {QUOTA_ATTRIBUTE_NAME}: {error}")
            set_quota_update_state(
                allocation, ProvisionStatus.FAILED, "invalid quota", sender=set_storage_quota, exception=error
            )
            return
        if new_quota is None:
            # recorded, not raised: this runs inside the admin's request. Nothing re-runs it once the quota is
            # set (see the README's "The quota on the request form")
            logger.warning(f"Allocation {allocation_pk} has no {QUOTA_ATTRIBUTE_NAME}. Cannot update storage quota.")
            set_quota_update_state(allocation, ProvisionStatus.FAILED, "no quota", sender=set_storage_quota)
            return
        new_quota_bytes = units_to_bytes(new_quota, units=STORAGE_PLUGIN_STORAGE_UNITS)
        native_path = (
            allocation.get_attribute(client_config["native_path_attribute_name"], expand=False, typed=False) or ""
        ).strip()
        if native_path and new_quota_bytes:
            if STORAGE_LOG_ONLY:
                set_quota_update_state(allocation, ProvisionStatus.SUCCESSFUL, sender=set_storage_quota)
                logger.info("--STORAGE_LOG_ONLY")
                logger.info(
                    f"Would call task '{storage_handler.set_quota_task}' for allocation {allocation_pk} with native path: {native_path} and new quota (bytes): {new_quota_bytes}"
                )
                return
            task_id = async_task(
                storage_handler.set_quota_task,
                native_path,
                new_quota_bytes,
                storage_handler.quota_client_id,
                allocation_pk,
            )
            update_allocation_attribute_value(allocation, QUOTA_UPDATE_TASK_ID_ATTRIBUTE_NAME, task_id)
            logger.debug(f"Started async task {task_id} to update storage quota for allocation {allocation_pk}.")
        else:
            # recorded, not raised: this runs inside the admin's request (a quota edit); the exception goes
            # with the failure signal
            logger.error(f"Missing required information to update quota for allocation {allocation_pk}.")
            error = ValueError(f"Missing required information to update quota for allocation {allocation_pk}.")
            set_quota_update_state(
                allocation, ProvisionStatus.FAILED, "missing information", sender=set_storage_quota, exception=error
            )
    else:
        # storage_handler may be None here, so the message can't name its resource
        logger.warning(
            f"No quota update task or client configured for the storage resource of allocation {allocation_pk}. Cannot update storage quota."
        )
        set_quota_update_state(
            allocation, ProvisionStatus.FAILED, "no quota update task or client configured", sender=set_storage_quota
        )


def create_share(allocation_pk: int):
    if STORAGE_LOG_ONLY:
        logger.info("STORAGE_LOG_ONLY is set to True. Skipping actual creation of storage share and just logging info.")
    allocation = Allocation.objects.get(id=allocation_pk)
    set_share_creation_state(allocation, ProvisionStatus.STARTED, sender=create_share)
    storage_handler = get_storage_handler(allocation)

    if storage_handler and storage_handler.create_share_task and storage_handler.create_client_id:
        client_config = get_client_config(storage_handler.create_client_id)
        native_path = (
            allocation.get_attribute(client_config["native_path_attribute_name"], expand=False, typed=False) or ""
        ).strip()
        if storage_handler.usage_only:
            # no quota to make: the quota attribute holds the usage the batch reports
            quota_bytes = None
        else:
            quota_bytes = quota_bytes_for_new_share(allocation)
            if quota_bytes is None:
                return
        owner = allocation.project.pi.username
        group = get_allocation_group(allocation)
        # a usage-only share's owner and group come from its client config, not the allocation's
        if owner and native_path and (storage_handler.usage_only or (group and quota_bytes)):
            share_name = PurePosixPath(native_path).name
            if lowercase_share_names_required() and share_name != share_name.lower():
                # recorded, not raised: this runs inside the admin's activate request. Checked before
                # STORAGE_LOG_ONLY, so a test deployment refuses what production would
                error = ValueError(
                    f"Allocation {allocation_pk}'s new share {native_path} isn't lowercase. Make its path lowercase, "
                    "or set STORAGE_REQUIRE_LOWERCASE_SHARE_NAMES = False to allow mixed case."
                )
                logger.error(str(error))
                set_share_creation_state(
                    allocation,
                    ProvisionStatus.FAILED,
                    "share name isn't lowercase",
                    sender=create_share,
                    exception=error,
                )
                return
            if STORAGE_LOG_ONLY:
                set_share_creation_state(allocation, ProvisionStatus.SUCCESSFUL, sender=create_share)
                logger.info("--STORAGE_LOG_ONLY")
                logger.info(
                    f"Would call task '{storage_handler.create_share_task}' for allocation {allocation_pk} with native path: {native_path}, quota (bytes): {quota_bytes}, owner: {owner}, and group: {group}"
                )
                return
            task_id = async_task(
                storage_handler.create_share_task,
                native_path,
                quota_bytes,
                owner,
                group,
                storage_handler.create_client_id,
                allocation_pk,
            )
            update_allocation_attribute_value(allocation, SHARE_CREATION_TASK_ID_ATTRIBUTE_NAME, task_id)
            logger.debug(f"Started async task {task_id} to create share for allocation {allocation_pk}.")
        else:
            # recorded, not raised: this runs inside the admin's activate request; the exception goes with the
            # failure signal
            logger.error(f"Missing required information to create share for allocation {allocation_pk}.")
            error = ValueError(f"Missing required information to create share for allocation {allocation_pk}.")
            set_share_creation_state(
                allocation, ProvisionStatus.FAILED, "missing information", sender=create_share, exception=error
            )
    else:
        set_share_creation_state(
            allocation, ProvisionStatus.FAILED, "no share creation task or client configured", sender=create_share
        )
        logger.warning(
            f"No share creation task or client configured for the storage resource of allocation {allocation_pk}. Cannot create share."
        )


def quota_bytes_for_new_share(allocation):
    """The quota to create allocation's share with, in bytes. None, with share creation recorded as failed,
    if it has none or it isn't a number. Recorded, not raised: this runs inside the admin's activate
    request (activate_storage_allocation); the exception goes with the signal."""
    try:
        quota = allocation_quota(allocation)
    except ValueError as error:
        logger.error(f"Allocation {allocation.pk} has an invalid {QUOTA_ATTRIBUTE_NAME}: {error}")
        set_share_creation_state(
            allocation, ProvisionStatus.FAILED, "invalid quota", sender=create_share, exception=error
        )
        return None
    if quota is None:
        logger.warning(f"Allocation {allocation.pk} has no {QUOTA_ATTRIBUTE_NAME}. Cannot create share.")
        set_share_creation_state(allocation, ProvisionStatus.FAILED, "no quota", sender=create_share)
        return None
    return units_to_bytes(quota, units=STORAGE_PLUGIN_STORAGE_UNITS)


def create_directory(allocation_pk: int, structure_type: str):
    """Queue the full folder tree for an allocation: for putting it right, such as after an outage."""
    if STORAGE_LOG_ONLY:
        logger.info(
            f"STORAGE_LOG_ONLY: Would call task '{create_folders.__name__}' for allocation {allocation_pk} "
            f"with structure type: {structure_type}"
        )
        return
    # named like its retries, so the first run is found with them on the task report
    task_id = async_task(
        create_folders, allocation_pk, structure_type, q_options=folder_task_options(allocation_pk, structure_type)
    )
    logger.debug(f"Started async task {task_id} to create directory for allocation {allocation_pk}.")


def create_member_directory(allocation_pk: int, structure_type: str, username: str):
    """Queue one member's folder in an allocation's directory, for a member just activated on it."""
    if STORAGE_LOG_ONLY:
        logger.info(
            f"STORAGE_LOG_ONLY: Would call task '{create_member_folder.__name__}' for allocation {allocation_pk} "
            f"with structure type: {structure_type} and username: {username}"
        )
        return
    task_id = async_task(
        create_member_folder,
        allocation_pk,
        structure_type,
        username,
        q_options=member_folder_task_options(allocation_pk, structure_type, username),
    )
    logger.debug(f"Started async task {task_id} to create {username}'s folder for allocation {allocation_pk}.")


def get_storage_handler(allocation):
    resources = allocation.resources.filter(resource_type__name=STORAGE_RESOURCE_TYPE_NAME)
    if resources.count() != 1:
        logger.warning(
            f"Allocation {allocation.pk} is associated with {resources.count()} storage resources. Expected exactly 1. Cannot determine which resource to use to get storage handler."
        )
        return None

    storage_handler = StorageHandler.objects.filter(resource=resources.first()).first()
    if not storage_handler:
        logger.warning(
            f"No StorageHandler configured for resource(s) associated with allocation {allocation.pk}. Cannot get storage handler."
        )
        return None
    return storage_handler


def add_attributes_to_new_storage_allocation(allocation_pk: int):
    allocation = Allocation.objects.get(id=allocation_pk)
    storage_handler = get_storage_handler(allocation)
    client_ids = set(
        [storage_handler.usage_client_id, storage_handler.quota_client_id, storage_handler.create_client_id]
    )
    for client_id in client_ids:
        client_config = get_client_config(client_id)
        try:
            attribute_type = AllocationAttributeType.objects.get(name=client_config["native_path_attribute_name"])
        except AllocationAttributeType.DoesNotExist:
            logger.warning(
                f"AllocationAttributeType '{client_config['native_path_attribute_name']}' does not exist. Creating a new one."
            )
            attribute_type = AllocationAttributeType.objects.create(
                name=client_config["native_path_attribute_name"],
                attribute_type=AttributeType.objects.get(name="Text"),
                is_required=True,
                is_unique=True,
                is_changeable=False,
                is_private=True,
            )  # create the attribute type if it does not exist

        attribute_template = client_config.get("native_path_attribute_template", None)
        if not AllocationAttribute.objects.filter(
            allocation=allocation, allocation_attribute_type=attribute_type
        ).exists():
            if attribute_template:
                AllocationAttribute.objects.create(
                    allocation_attribute_type=attribute_type,
                    value=get_attribute_value(allocation.id, attribute_template),
                    allocation=allocation,
                )
            else:
                AllocationAttribute.objects.create(
                    allocation_attribute_type=attribute_type, value="", allocation=allocation
                )
