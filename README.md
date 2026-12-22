# coldfront-storage-plugin
Coldfront plugin for managing storage

The Storage Plugin provides an interface for managing storage within the ColdFront system. It allows for the integration of external storage systems, such as VAST, to handle storage allocation and usage.

## Currently Supported Actions
* get_usage_batch_task: Get storage usage for a batch of allocations
* get_quotas_batch_task: Get storage quota for a batch of allocations
* set_quota_task: Set storage quota for an allocation. On success it reads the quota back from the storage
  system and records it as the quota batch does (`reported_quota_bytes`, `Storage Quota (TB)`,
  `quota_report_date`), so the allocation shows it straight away. A failed read-back is logged and left
  to the next batch run. On TrueNAS, a quota that's already in place counts as set, so a re-run succeeds.
* create_share_task: Create storage for an allocation. Once the share is made it reads the quota back and
  records it, as set_quota_task does.

## Implemented Clients
* VAST: https://vastdata.com/
* TrueNAS: https://www.truenas.com/
* Starfish: https://www.starfishstorage.com/ (only usage reporting)

## Installation
1. Install the plugin using uv:
   ```bash
   uv add coldfront-storage-plugin@git+https://github.com/Tufts-Technology-Services/coldfront-storage-plugin.git
   ```
2. Add the following to your `local_settings.py` file:
```python
from coldfront.config.env import ENV
from coldfront.config.base import INSTALLED_APPS, MIDDLEWARE

if ENV.bool("PLUGIN_USER_MANAGEMENT", default=False):
    INSTALLED_APPS += ["storage", "coldfront_utils.task_context", "coldfront_utils.allocation_request"]
    # after AuthenticationMiddleware, which ColdFront's base settings already include
    MIDDLEWARE += ["coldfront_utils.task_context.middleware.ActingUserMiddleware"]
```
`coldfront_utils.task_context` tells the plugin who is acting: it records them as the requester or
approver of a storage allocation or quota change, and carries them into the storage tasks, so the
history rows those tasks write name them. Without it, the requester and approver are recorded as
`unknown`. See the coldfront-utils README.

`coldfront_utils.allocation_request` is where a Storage request asks for its quota: see "The quota on
the request form", below. The plugin refuses to start without it (check `storage.E001`), and so does
`migrate`: when upgrading from a version without the request section, add the app to
`INSTALLED_APPS` in the same deploy as the new plugin, or before it. Other plugins that replace
ColdFront's `AllocationCreateView` must have moved to request sections by then too, or the app
refuses to start.

3. Update `local_urls.py` with the following:
```python
from django.urls import include, path
from coldfront.config.base import INSTALLED_APPS
from coldfront.config.env import ENV
from coldfront.config.urls import urlpatterns

if ENV.bool("PLUGIN_USER_MANAGEMENT", default=False) and "storage" in INSTALLED_APPS:
    urlpatterns.append(path("storage/", include("storage.urls")))
```
4. Add the following to your environment variables (e.g., in `/etc/coldfront/coldfront.env`, shown with default values):
```
# User Management Plugin Settings
PLUGIN_USER_MANAGEMENT=False  # set to True to enable the plugin
STORAGE_PLUGIN_STORAGE_UNITS=TB  # units for storage attributes (e.g., TB, GB)
QUOTA_ATTRIBUTE_NAME="Storage Quota (TB)"  # name of the allocation attribute that holds the storage quota value
QUOTA_ON_REQUEST_ATTRIBUTE_NAME=quota_on_request  # name of the Yes/No resource attribute that says whether a request for the resource asks for a quota
QUOTA_IN_BYTES_ATTRIBUTE_NAME=reported_quota_bytes  # name of the allocation attribute that holds the quota the storage system reports, in bytes
QUOTA_REPORT_DATE_ATTRIBUTE_NAME=quota_report_date  # name of the allocation attribute that holds the date when the quota was last updated
USAGE_IN_BYTES_ATTRIBUTE_NAME=reported_usage_bytes  # name of the allocation attribute that holds the current storage usage in bytes
USAGE_REPORT_DATE_ATTRIBUTE_NAME=usage_report_date  # name of the allocation attribute that holds the date when the usage was last updated
USAGE_MATCH_ATTRIBUTE_NAME=usage_source_matched  # name of the allocation attribute that records whether the usage task found the allocation's path in the storage system
QUOTA_MATCH_ATTRIBUTE_NAME=quota_source_matched  # name of the allocation attribute for whether the quota task found the allocation's path (not written yet)
CLUSTER_PATH_ATTRIBUTE_NAME="Storage Path"  # name of the allocation attribute that holds the allocation's path on the cluster, used by folder creation
GROUP_ATTRIBUTE_NAME=Group  # name of the group attribute that holds your unix group name
SHARE_CREATION_TASK_ID_ATTRIBUTE_NAME=share_creation_task_id  # name of the allocation attribute that holds the id of the share creation task
SHARE_CREATION_STATE_ATTRIBUTE_NAME=share_creation_state  # name of the allocation attribute that holds the share creation state (one of the ProvisionStatus values)
SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME=share_creation_message  # name of the allocation attribute that holds the reason for the current share creation state
QUOTA_UPDATE_TASK_ID_ATTRIBUTE_NAME=quota_update_task_id  # name of the allocation attribute that holds the id of the quota update task
QUOTA_UPDATE_STATE_ATTRIBUTE_NAME=quota_update_state  # name of the allocation attribute that holds the quota update state (one of the ProvisionStatus values)
QUOTA_UPDATE_MESSAGE_ATTRIBUTE_NAME=quota_update_message  # name of the allocation attribute that holds the reason for the current quota update state
STORAGE_LOG_ONLY=True  # if True, the plugin will only log actions instead of performing them (for testing purposes)
STORAGE_BATCH_FAILURE_THRESHOLD=0.5  # a batch task fails when more than this share of the allocations it looked up went wrong (see Batch tasks)
STORAGE_ENABLE_ATTRIBUTES_ON_NEW_ALLOCATION=False  # if True, the plugin will add the necessary storage attributes to new allocations based on the storage client configuration
POSIX_FILESYSTEM_HOST=localhost  # host that folder creation connects to, where the storage is mounted
POSIX_FILESYSTEM_USER=  # user to connect to that host as
POSIX_FILESYSTEM_SSH_KEY=  # path to the SSH private key for that connection

```
5. Run migrations to create the necessary database tables for the plugin:
```bash
uv run coldfront migrate
```

The plugin ships its own migrations, so there is no need to run `makemigrations` for it. If you are
upgrading a deployment that predates them, its `storage` tables already exist and were created from
a locally generated migration, so run the first one as already applied:

```bash
uv run coldfront migrate storage --fake-initial
```

`storage.0002_backfill_provision_status` then converts the share creation and quota update state
attributes from the free-form strings earlier versions wrote (`success`, `pending`,
`failed: missing information`) to a `ProvisionStatus` value plus a separate message attribute. It
prints what it converted, and reports any value it did not recognise rather than overwriting it.

`storage.0003_create_task_attribute_types` creates the allocation attribute types the tasks record
into, as private Text types: the task id, state and message, for share creation and for quota
updates. A type that already exists under the name is left as it is.

`storage.0004_create_quota_on_request_types` creates the `quota_on_request` resource attribute type
(Yes/No) and, if it's missing, the quota allocation attribute type (`QUOTA_ATTRIBUTE_NAME`, a public,
changeable Float). Types that already exist are left as they are.

Both migrations create the types under the names the settings give when `migrate` runs them, once.
They don't follow a setting renamed afterwards, and hosts with different settings get types with
different names. To rename one after migrating, rename the type itself (in the Django admin, say) in
the same deploy that changes the setting; changing only the setting leaves the plugin looking for a
type that doesn't exist. The database checks `storage.W001` and `storage.W002`, run by `migrate`,
warn when the quota types are missing; for 0003's task types, the plugin creates a missing type the
first time it writes one.

6. Create a Resource of type 'Storage' that corresponds to your storage system. Your resource should be a unique combination of storage system parameters.

7. Create a StorageHandler that corresponds to the Resource you just created and configure it with the appropriate client IDs for usage, quota, and creation. 
Tick `usage_only` for a resource with no quota of its own (see "Usage-only resources").
The client IDs should correspond to the keys in the `STORAGE_PLUGIN_CLIENTS` setting that you will add in the next step.


8. Add info for your storage client(s) to the `STORAGE_PLUGIN_CLIENTS` setting in `local_settings.py`. For example, for VAST:
```python
STORAGE_PLUGIN_CLIENTS = {
    "hpc": {
        "type": "vast",  # which kind of system: vast, truenas or starfish (storage.W003 if missing)
        "host": "vast_host",
        "user": "vast_user",
        "password": "vast_password",
        "include_share": False,
        "view_policy_id": 7,
        "protection_policy_id": 10,
        "tenant_id": 1,
        "protocols": ["NFS"],
        "quota_margin_percent": 10,  # percentage to add as a margin to the quota between soft and hard limits
        "snapshot_name_template": "{0}_proj_snap",
        "native_path_attribute_name": "vast_path",  # name of the allocation attribute that will hold the native path value for this client
    },
    "smb": {  # for SMB shares (StorageHandler create task storage.vast.create_smb_share)
        "type": "vast",
        # host, user, ... as above, with "include_share": True and "protocols": ["SMB"]
        # Each new share's Windows ACL is set over SMB after VAST makes its folder, since VAST's API can't set
        # it. The share gets a protected DACL: these entries, then the allocation's group with Modify, all
        # passing down to everything in the share. "rights" is "full" or "modify".
        # smb_user needs only READ_CONTROL and WRITE_DAC on each new folder: give it them in an entry on the
        # parent folder, inherited by subfolders one level down only (CI IO NP). The DACL written leaves that
        # entry out, so the account can't open the share again.
        "smb_host": "smb.example.edu",
        "smb_user": "EXAMPLE\\svc_account",
        "smb_password": "smb_password",
        # the SID each new share's folder must be owned by (VAST sets it): checked before the ACL is written,
        # and the share is left alone if it's wrong, since the owner can always change the permissions
        "smb_share_owner": "S-1-5-21-...",
        "smb_share_acl": [
            {"sid": "S-1-5-21-...", "rights": "full"},  # e.g. the storage admins
        ],
    },
    "truenas": {
        "type": "truenas",
        "host": "truenas_host",
        "api_key": "truenas_api_key",
        "native_path_attribute_name": "truenas_path",  # name of the allocation attribute that will hold the native path value for this client
        "parent_dataset": "pool/projects",  # project datasets are made under it
        "verify_certs": True,
        # the hosts each project's NFS shares export to; share creation refuses an empty list
        "starfish_hosts": ["10.0.0.10"],
        "globus_hosts": ["10.0.0.20"],
        "gateway_hosts": ["10.0.0.30", "10.0.0.31"],
        # optional: the kinds of share whose export includes the dataset's snapshots, so users can
        # restore from .zfs/snapshot (expose_snapshots, a TrueNAS Enterprise feature). Default none.
        "expose_snapshots_on": ["gateway", "globus"],
    },
    "truenas_cold": {  # for folders in a dataset (StorageHandler create task storage.truenas.create_folder_share)
        "type": "truenas",
        # host, api_key, native_path_attribute_name and verify_certs as above
        "parent_dataset": "pool/projects/cold",  # each allocation's folder is made directly in it
        # every new folder's owner, group and mode; folders that exist are never changed, so a change here
        # applies only to folders made after it. Numeric ids: nothing is looked up in AD.
        "folder_uid": 0,
        "folder_gid": 5000,
        "folder_mode": "770",  # three octal digits: TrueNAS's API takes 000 to 777, so no setgid
    },
}
```

`storage.truenas.create_folder_share` is for storage that's a plain folder in a dataset, not a dataset
of its own: no quota, and no NFS shares, since the dataset's own shares cover the folder. The
allocation's path must be directly under the client's `parent_dataset`. The folder gets the client's
`folder_uid`, `folder_gid` and `folder_mode`, not the PI and the allocation's group, and is read back
to check them. A folder that's already there is never changed, and counts as made (a re-run, a folder
made by hand, or one made under an earlier config), except one that's 700 and root's: that's how a
failed run leaves it, before its owner, group and mode are set, so share creation fails, saying so,
for an admin to look at. `folder_uid` and `folder_gid` must be ints, and `folder_mode` a string of
three octal digits.

9. Optionally, allow new shares with mixed-case names, in `local_settings.py`:
```python
STORAGE_REQUIRE_LOWERCASE_SHARE_NAMES = False  # default True
```
By default, creating a share whose name (the last part of its path) isn't lowercase fails with
`share name isn't lowercase`, and nothing is created. The check applies only when a share is created,
and to its name, not to the directories above it or to the group. Shares that already exist keep
whatever case they have: quota changes, usage and the cluster folders use the allocation's path
exactly as stored, and the plugin never lowercases a path itself.

## The quota on the request form

A request for a Storage resource asks for its quota on ColdFront's own allocation request form, as the
`storage_quota` section of `coldfront_utils.allocation_request` (see the coldfront-utils README). The
quota is saved with the allocation, so ColdFront's admin email, `allocation_new` and everything
listening to it see it.

Every Storage resource asks, as earlier versions did on a page of their own after the request, unless
its `quota_on_request` resource attribute (`QUOTA_ON_REQUEST_ATTRIBUTE_NAME`) is `No`. Set `No` on a
resource whose requests shouldn't ask; its allocations then get a quota when an admin sets one. The
attribute type exists once `migrate` has run migration 0004, so set `No` after upgrading; until then
those resources ask, as they did before.

An allocation that reaches activation without a usable quota (on a resource set to `No`, from a
request made before the quota was asked for here, or with a quota that isn't a number) doesn't fail
the activation. Share creation records `failed`, with the message `no quota` or `invalid quota`, in
the allocation's `share_creation_state` and `share_creation_message` attributes (see "Task state"),
and no share is made.

Nothing retries it. Setting the quota afterwards doesn't create the share, whichever way it's set:
adding the attribute sends no signal, and approving a change request starts a quota update, which
fails when the storage system has no share at the allocation's path (ticketing then files it against
the change request). So once the quota is set, an admin creates the share by hand, which uses the quota
as it is then:

```bash
uv run coldfront shell -c "from storage.tasks import create_share; create_share(<allocation pk>)"
```

With `STORAGE_LOG_ONLY`, that logs what it would do instead. Retrying share creation automatically
when the quota is saved is a possible future feature.

A quota changed while share creation is still `scheduled` (waiting for Active Directory, say) is a
gap: the share is created with the quota it was queued with, and the quota update finds no share yet.
Change the quota again once the share exists.

The quota is in tenths of the plugin's units, from 0.1 to 999999.9, and is saved in plain notation.
If no allocation attribute type is named `QUOTA_ATTRIBUTE_NAME`, a request that asks for a quota is
refused with a message to contact support (and an error in the log), rather than failing. Two
database checks, run by `migrate` and `check --database`, warn ahead of time: `storage.W001` when no
resource attribute type is named `QUOTA_ON_REQUEST_ATTRIBUTE_NAME` (after renaming the setting, say),
so no resource can be set not to ask, and `storage.W002` when no allocation attribute type, or more than
one, is named `QUOTA_ATTRIBUTE_NAME`.

The card's wording is in `storage/allocation_request/quota_intro.html`: override that template to
change it. The request page's template must render `{{ form.request_sections }}` (ColdFront's own
does); coldfront-utils' warning `W002` says when it doesn't.

## Usage-only resources

A resource whose storage has no quota of its own, and only reports usage (a folder in a shared
dataset, say), has `usage_only` set on its StorageHandler. Its allocations' quota attribute holds the
usage the batch reports, not a size to make:

- Share creation doesn't need a quota, or the allocation's group: it passes the share task `None` for
  the quota, and the task (e.g. `storage.truenas.create_folder_share`) takes the folder's owner and
  group from its client config. It still needs the allocation's path.
- The change request page leaves out the quota, with a note saying why, so a change request can't
  ask to change it. Other changeable attributes are still offered.
- `set_storage_quota` changes nothing on storage and records the quota update as `successful`, with
  the message `usage-only: nothing changed on storage`, so ticketing resolves the request's ticket
  without filing a failure. Only a change request already pending when `usage_only` is set gets here;
  it changes the attribute in ColdFront, and the next usage batch writes the usage back over it.

The plugin replaces ColdFront's `AllocationChangeView` for this in its `ready()`, as billing does too.
Billing's view subclasses the one in place when it loads, so both changes last as long as storage
comes before billing in `INSTALLED_APPS`; `storage.W004` warns when the page in use isn't storage's.

Set `quota_on_request` to `No` on the resource too, so its request form doesn't ask for a quota.

## Home and scratch in the REST API

The plugin serves a person's own storage areas, such as their home and scratch, through the REST API
(coldfront-rest-api-plugin), as its `storage` extension: `storage/api_extension.py`, registered with
`coldfront_utils.api_extensions` in `StorageConfig.ready()`. Neither plugin imports the other; without
the API installed, the extension isn't served.

- `GET /api/v2/users/<username>/storage/`: the areas, by key (`{"key": "home"}`), in settings order.
  Asks no storage system.
- `GET /api/v2/users/<username>/storage/<area>/`: the person's user quota and usage in that area,
  from VAST, with the same usage fields as an allocation's (`storage/usage.py`, below):
  `limit_bytes`, `used_bytes`, `state`, `measured_at` (when VAST last recalculated usage, every
  minute or two) and `limit_reported_at` (when VAST was asked), beside `username` and `area`. No
  paths. Answers are cached for two minutes.

The areas are a setting, mapping each area's key to its `STORAGE_PLUGIN_CLIENTS` entry and the path
of its directory quota there:

```python
USER_STORAGE_AREAS = {
    "home": {"client": "hpc", "path": "/homedir"},
    "scratch": {"client": "hpc", "path": "/scratch"},
}
```

Unset, there are no areas. A malformed setting, or one naming a client that isn't in
`STORAGE_PLUGIN_CLIENTS`, is the system check error `storage.E002`. Every area's client is taken to be
a VAST, so this needs the `vast` extra.

- **Who sees whose:** a person sees their own; superusers and holders of the plugin's
  `storage.view_any_storage` ("Can look up anyone's home and scratch through the REST API") see
  anyone's. ColdFront's own permissions, and the API's `rest_api.view_any_person`, don't open it, so a
  service account reading storage needs `storage.view_any_storage` as well.
- **With `STORAGE_LOG_ONLY` on** (the default), nothing is asked of VAST: an area answers 503,
  "Storage lookups are off on this host." VAST failing is a 503 too, without VAST's own error text,
  which is logged.

## Allocation usage in the REST API

The plugin's second extension, `usage`, serves one storage allocation's quota and usage at
`GET /api/v2/allocations/<id>/usage/` (`storage/allocation_usage.py`, registered beside `storage`).
Every answer has the same keys, whatever the source, with null where a source has nothing:

```json
{
  "extension": "usage", "version": 1,
  "allocation": 9031, "project": {"id": 412, "title": "Ocean Modelling"}, "resource": "Tier 3 Storage",
  "path": "/cluster/tufts/ocean",
  "limit_bytes": 10000000000000, "used_bytes": 6000000000000, "state": "ok",
  "measured_at": "2026-11-18T14:05:12.402113+00:00", "limit_reported_at": "2026-11-18T14:05:12.402113+00:00",
  "stored_used_bytes": 6150000000000, "stored_usage_reported_at": "2026-11-03T03:00:00-05:00"
}
```

- **Where it looks:** the allocation's resource's `StorageHandler` names its client
  (`quota_client_id`), and the client's `"type"` says how to answer. An allocation on no resource with
  a handler is a 404. A client with no known `type` is a 503, and the system check warning
  `storage.W003`.
- **`vast`: live.** One quota lookup at the allocation's path (its `native_path_attribute_name`
  attribute), cached for two minutes. `used_bytes` is the quota's `used_capacity`. No path, or no
  quota at it, is a 404. With `STORAGE_LOG_ONLY` on, nothing is asked: a 503. VAST failing is a 503
  without VAST's words, which are logged.
- **`truenas`: stored.** ColdFront's own values, asking nothing: the quota the
  TrueNAS batch task stored and the usage Starfish's stored, with their report dates.
- **`limit_bytes`, `used_bytes`, `state`, `measured_at`, `limit_reported_at`** are the fields every
  storage answer shares, home and scratch included (`storage/usage.py`, `StorageUsage`).
  **`limit_bytes`** is the soft limit if there is one, else the hard limit; a limit of 0 is no limit.
  **`state`** is `ok`, `over_limit` (usage above `limit_bytes`) or null.
- **`stored_used_bytes`** is the figure ColdFront shows, `reported_usage_bytes` from the Starfish
  task (up to a day old). For a VAST allocation it differs from the live `used_bytes`; ColdFront
  keeps showing Starfish's.
- **The answer doesn't say which system it came from;** the dates say how fresh it is.
- **`path`** is the allocation's Storage Path (`CLUSTER_PATH_ATTRIBUTE_NAME`), the path people use.
  If that attribute type is private, only superusers see it; for anyone else it's null, as on
  ColdFront's pages. The path on the storage system (`vast_path`, `truenas_path`) is never in the
  answer.
- **Who sees it:** anyone ColdFront's allocation page would show the allocation to
  (`coldfront_utils.api_extensions.can_view_allocation`).

## Storage Allocation Export
Superusers can download a CSV of every allocation on a Resource whose resource type is `Storage` at:

```
/storage/allocation/export/
```

Each row is one allocation. Alongside the allocation and project fields, the CSV has one column per
allocation attribute type (`allocation_attribute: <name>`) and one per project attribute type
(`project_attribute: <name>`) in use across those allocations. Attributes that are not set on a given
allocation are left blank, and an attribute type with more than one value on the same allocation has
its values joined with `; `. Because the export is restricted to superusers, private attributes are
included.

Non-superusers receive a 403; anonymous users are redirected to the login page.

## Task state

Share creation and quota update tasks each record how they are going on the allocation, as a pair
of attributes: a state and a message. The state is always one of the `ProvisionStatus` values in
`storage/constants.py`, so it can be filtered and counted on. Why the task is in that state goes in
the message attribute instead, which is rewritten on every transition so a reason never outlives
the state it explained.

A task records `started` on entry, then exactly one of the other three. There are no statuses
beyond these four, and every one of them is reachable:

| status | when |
|---|---|
| `started` | the decorator has entered the task body |
| `successful` | the body returned |
| `failed` | the body raised, with the exception as the message |
| `scheduled` | the body scheduled its own retry, returning a `Rescheduled` result (see below) |

This is a property of the allocation, not of the queue. It says whether the allocation has its
share or its quota, and it outlives the task that did the work — the Django Q task record is where
to look for the run itself.

Tasks do not write either attribute themselves. The transitions above are made for them by one of
the two decorators in `storage/utils.py` — `@records_share_creation_state` or
`@records_quota_update_state`. So a task body only has to do the work and signal what happened: it
cannot forget a transition or leave an allocation parked in `started`. A scheduled retry is not a
failure, so django-q records the run as successful; its message says it's waiting.

Both come from the same `_records_task_state()` factory and behave identically. They differ only in
which pair of attributes they record into, which is why there are two of them rather than one: a
quota update must not overwrite the allocation's share creation state.

Every task returns a dict carrying a `message` of `"<state>:<reason>"`, so the outcome is readable
from the Django Q task list and not only from the allocation. They all build it with
`build_task_result()` from `coldfront_utils.tasks`, so the format is the same everywhere: the
decorated tasks, folder creation, and the batch tasks (see [Batch tasks](#batch-tasks)), and other
plugins' tasks that use it:

```python
{"message": "successful:"}
{"message": "scheduled:Group g is in AD but has no GID yet"}
{
    "message": "scheduled:Directory /cluster/tufts/lab is not visible on host yet. (runs again in 3 minutes, 4 retries left)"
}
{"message": "successful:created hpc_project folders for allocation 2326"}
{"message": "successful:updated 412, unmatched 2, skipped 9, failed 1"}
```

If the task body returns a dict of its own, its keys are carried through alongside `message`; any
other return value is kept under `result`. `message` is reserved and always wins, so a caller can
rely on it. A task that fails still raises rather than returning, which is what keeps django-q2
recording it as a failed task — its reason goes to the task's traceback and to the allocation's
message attribute. The dispatch tasks `create_share` and `set_storage_quota` are the exception: they
run inside an admin's request (activating an allocation, editing its quota), not in django-q, so they
record a failure and return, and the admin's page still loads.

### Reacting to a task's outcome

Recording `successful` or `failed` sends an outcome signal. The four signals are defined in
coldfront-utils (`coldfront_utils.signals`), so other plugins can receive them without depending on
this one:

| state | share creation | quota update | arguments |
|---|---|---|---|
| `successful` | `share_creation_successful` | `quota_update_successful` | `allocation`, `result` |
| `failed` | `share_creation_failed` | `quota_update_failed` | `allocation`, `message`, `exception` |

`result` is the dict the task returns (`{"message": "successful:"}` when it returns nothing of its
own). `message` is the reason recorded in the message attribute, and `exception` is the exception
the task raised, the `ValueError` a dispatch task records for `missing information` (no path, say)
or `invalid quota` (one that isn't a number, such as `1 TB`), or `None` for a failure recorded
without one (`no quota`, no task or client configured).

The signals are sent by `set_share_creation_state()` and `set_quota_update_state()`, the functions
that record the state, so every path that records an outcome sends one: the decorated tasks, and
the dispatch tasks in `storage/tasks.py` (`create_share`, `set_storage_quota`) when they fail before
handing over or, with `STORAGE_LOG_ONLY`, report success without doing anything. Both setters take a
keyword-only `sender`: the task recording the state, which is the decorated function for a
decorated task. So a receiver can subscribe to one task or to all of them:

```python
from coldfront_utils.signals import share_creation_failed, share_creation_successful
from django.dispatch import receiver
from storage.vast import create_project_share


@receiver(share_creation_successful, sender=create_project_share)
def announce(sender, allocation, result, **kwargs): ...  # result is the dict the task returned


@receiver(share_creation_failed)  # every share creation task
def report(sender, allocation, message, exception, **kwargs): ...
```

A signal is sent after its state has been recorded, so a receiver sees the allocation as the task
left it. It is sent with `send_robust()`: a receiver that raises is logged rather than allowed to
propagate, so it can neither have django-q2 record a successful task as failed nor replace a failed
task's own exception. One failing receiver does not stop the others.

Nothing is sent for `started` or `scheduled` — a retry is not a completion.

Two rules follow, and the tests enforce both:

- A decorated task must take `allocation_pk`, by either position or keyword.
- A decorated task must never call another decorated task, or both would record state for the same
  run. Share provisioning is therefore factored into undecorated `provision_share()` actions that
  record no state, which tasks compose freely.

The attribute types these tasks write (task id, state and message) are created by migration
`storage.0003_create_task_attribute_types`, so a deployment does not need them set up in advance.

### Waiting for Active Directory

A new allocation's group, and sometimes its owner, can reach AD after the storage tasks first run,
and AD itself can be briefly unreachable, so every task that needs them waits: the project, course
and SMB share tasks on VAST, `create_share_wait_for_group` on TrueNAS, and folder creation. They
look the owner and group up with `lookup_ad_entries()` in `storage/utils.py`, before doing anything
else, so a retry repeats no other work. It raises `UserNotFoundError`, `UIDNotFoundError`,
`GroupNotFoundError` or `GIDNotFoundError`, each with its own message, and
`ActiveDirectoryUnavailableError` when AD can't be reached or doesn't answer; all of them are
`ActiveDirectoryNotReadyError`. Each lookup closes its LDAP connection when it's done.

SMB-only groups, like RStore's, have no POSIX gid, so the SMB share task looks its group up with
`require_gid=False`: the group must exist, but its gid may be missing.

These tasks wait with `@reschedulable` from coldfront-utils (`coldfront_utils.tasks`; its README
has the details). It retries on `ActiveDirectoryNotReadyError`, and on `VastViewNotFoundError` on
VAST and `ClusterDirectoryNotVisibleError` where a task creates folders (see below). The task runs
again `wait` minutes later with one retry fewer and the same arguments, passed by keyword; once its
retries run out, it fails with the error. A username that never reaches AD is therefore retried
until its retries run out before the task fails: by default five times, five minutes apart, for
the share tasks, and five times, three minutes apart, for folder creation.

A run that schedules its retry returns a `Rescheduled` result, whose message says what the task is
waiting for, when it runs again and how many retries are left:
`scheduled:Could not find group lab01 in AD (runs again in 5 minutes, 4 retries left)`. On a share
task, `@records_share_creation_state` sees that result and records `scheduled`, with the reason as
the message. Its retry calls the decorated task, so each run records its own state. Folder creation
records no state, so the message on the task report is all it has.

A task that waits this way:

- stacks the decorators with `@reschedulable` inside the state decorator;
- takes every argument by keyword, as literals that django-q can store, and has no `retries` or
  `wait` parameters of its own: the decorator adds those to each call.

### Folders on the cluster

Three tasks make an allocation's folders, for allocations with a `directory_creation` attribute
(`hpc_project` or `hpc_course`):

- **The VAST project and course share tasks** make `shared` and the owner's folder, once the
  share exists.
- **`create_member_folder`** makes one member's folder when they're activated on the allocation.
  The storage plugin's `allocation_activate_user` receiver queues it. It waits for that member and
  the group to reach AD, and for the allocation's directory, every 15 minutes up to 8 times (two
  hours), so a new member whose UID isn't ready yet waits on their own. That's longer than the
  other tasks wait: a user new to ColdFront often gets their UID requested in the same step that
  activates them, and a new UID can take an hour to reach AD. A run is skipped if, when it runs,
  the allocation is no longer Active or the member is no longer active on it. Its runs are named
  `create_folders_<type>_<directory>_<username>`.
- **`create_folders`** makes the whole tree: `shared`, the PI's folder, and every active member's.
  It's for putting a tree right, for example after an outage. Queue it with
  `create_directory(allocation_pk, structure_type)` from `storage.tasks`. Its runs are named
  `create_folders_<type>_<directory>`.

`create_member_folder` and `create_folders` check the allocation is still Active each time they run,
as well as when they're queued: a retry, or a re-run by hand, after it has expired is skipped.

With `STORAGE_LOG_ONLY`, activating a member and calling `create_directory` log the task they would have
queued, and queue nothing.

All of them can run again safely. A folder that's already there keeps its contents, and its
owner, group and mode are set again.

A course's `shared` and member folders belong to its **admin group**, the group of the course's PI
and Managers, which the user_management plugin keeps up to date. The name comes from the project's
`Admin Group` attribute (`ADMIN_GROUP_ATTRIBUTE_NAME`). A project without one uses `{group}admin`, as
course folders always did. All three tasks wait for the admin group to reach AD with a GID, the same
way they wait for the course group. Project layouts don't use an admin group.

### Waiting for the cluster directory

Folder creation, all three tasks above, uses pyinfra to make the folders on `POSIX_FILESYSTEM_HOST`. It does not make the share's top
directory: the storage system does, by creating the VAST view. On the cluster host that directory
is on an autofs mount, where `mkdir` is always refused, and a view that was just created can take a
while to appear there; autofs also caches a failed lookup for a short time.

So before adding any operation, the deploy checks the directory with `require_existing_directory()`
in `storage/directory_structure/utils.py`, which reads pyinfra's `Directory` fact:

- Nothing there yet raises `ClusterDirectoryNotVisibleError`, which the task retries as above. It is
  deliberately not a `PyinfraError`, which the deploy would swallow.
- Something other than a directory raises `NotADirectoryError`, which is not retried: waiting won't
  change it. The fact does not follow symlinks, so a symlink to a directory fails this way too.
  Symlinked cluster paths aren't supported.

The deploy functions take `require_existing=True`, for storage systems where pyinfra should make the
top directory itself.

The directory is the last step of a VAST share task, so VAST is done by the time it is waited for.
The task raises `RetryLater(..., share_provisioned=True)` from the directory error, so its retry
skips `provision_share()` and `check_folder()`: waiting for the cluster directory doesn't repeat
the VAST calls. If the directory never appears, the task fails with `ClusterDirectoryNotVisibleError`.

## Batch tasks

The usage and quota batch tasks refresh every allocation on a resource: `get_quotas_batch` for VAST
and for TrueNAS, and `get_storage_usage_batch` for Starfish. Each counts what happened to every
allocation and returns the counts as its message, such as
`successful:updated 412, unmatched 2, skipped 9, failed 1`:

| outcome | meaning |
|---|---|
| `updated` | the allocation got fresh usage or quota |
| `unmatched` | the storage system answered but had nothing for the allocation's path: no Starfish subfolder, VAST quota or TrueNAS dataset |
| `skipped` | the allocation has no path, or (on Starfish) an invalid one |
| `failed` | looking the allocation up or updating it raised; on Starfish, a volume whose query fails fails all its allocations |

One allocation going wrong doesn't fail the run. A run fails, raising `BatchMostlyFailedError` with
the counts, only when `unmatched` plus `failed` is more than `STORAGE_BATCH_FAILURE_THRESHOLD` (by
default 0.5) of the allocations it looked up. Skipped allocations count neither way: the batches
cover allocations of every status, and pending, denied and expired ones often have no path.

Instead, each batch first checks that the attribute type it reads paths from exists:
`native_path_attribute_name` from the client config, or `truenas_path` on TrueNAS. If it doesn't,
the run fails at once with `PathAttributeTypeMissingError`, before contacting the storage system,
rather than skipping every allocation and reporting success.

The VAST batch asks VAST for its quota list once per run, cached for an hour, and matches each
allocation's path against it. If VAST can't be reached, the run fails once with VAST's own error.

The dispatch tasks in `storage/tasks.py`, `get_storage_usage_batch` and `get_storage_quotas_batch`,
queue one batch task per storage resource. Their message lists the resources they queued for, and
any with no task configured: `successful:queued 1: hpc-storage; no task configured for tier2`. With
`STORAGE_LOG_ONLY` it says `would have queued (STORAGE_LOG_ONLY)` instead.

## Running the tests

```bash
uv sync --all-extras
uv run pytest
```

The suite runs against ColdFront's own settings with an in-memory SQLite database, so it needs no
running services. `storage/tests/settings.py` holds the test settings and `storage/tests/urls.py`
mounts the plugin's URLs where a deployment's `local_urls.py` mounts them; both are wired up in
`[tool.pytest.ini_options]`. Shared model fixtures live in `storage/tests/conftest.py`.

`python-ldap` is a dependency, through `coldfront-utils[ad]` (folder creation looks groups up in
AD). It ships as an sdist only, so installing the plugin builds it, which needs the OpenLDAP client
headers.

## Additional Information
## Relevant Signals
Coldfront emits signals to notify plugins of certain events. The Storage Plugin connects to several signals to manage 
storage allocation and storage quotas based on allocation events. These include:
- `allocation_new`: Triggered when a new allocation is created. The plugin will add needed storage attributes to the allocation based on the storage client configuration.
- `allocation_activate`: Triggered when an allocation is activated (moved to status 'Active'). The plugin will create 
the necessary storage for the allocation and set the appropriate quotas.
- `allocation_attribute_changed`: Triggered when an allocation attribute is changed, on the attribute edit page or by
approving a change request. When an approved change request changes the quota, the plugin updates it on the storage
system. Only then: the quota changes through change requests, which the ticketing plugin follows from request to
done, so the plugin's attribute edit page (which replaces ColdFront's) shows the quota read-only, with a link to make
a change request instead.
- `allocation_change_created`: Triggered when a change request is made. The plugin records who asked.

ColdFront sends these with the view that sent them as sender, and plugins replace some of those views with subclasses
(the billing plugin replaces the change request page). So the receivers take any sender
and check it with `coldfront_utils.signals.sent_by`, which matches ColdFront's view and its subclasses, rather than
connecting with `sender=`, which would only match the original class and never fire.


## Security Considerations
By necessity, the Storage Plugin requires credentials to access the storage system(s) and manage storage. 
It is important to ensure that these credentials are stored securely and that access to them is restricted as much as possible.
Additionally, the plugin should be configured with the principle of least privilege in mind, granting only the necessary permissions to perform its functions.

The plugin operates by submitting tasks to Django Q2. A more secure way to run the plugin would be to run redis and the Django Q workers on a separate server from the
main ColdFront application. This can improve security in a couple of ways:
1. Isolation: only allow the task server access to the storage system(s) at the network level
2. The Coldfront web application doesn't need access to the storage system credentials, as it will just submit tasks to the task server which has the credentials and access to the storage system(s). 