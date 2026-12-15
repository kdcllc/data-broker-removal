---
domain: storage
resource: dbr
environments:
  - prod
region: eastus
location: eastus
subscription_id: "from the AZURE_SUBSCRIPTION_ID secret of the prod GitHub environment; never committed"
region_in_path: false
region_in_name: false
region_in_key: false
resource_group_layout: per-type
resource_group_name: rg-kdcllc-dbr-st-prod
working_directory: resources/storage
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.storage.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/storage_account
  - ../../modules/storage_share
upstream_domains: []
---
# Stack decision record: storage

One environment, `prod`. There is no dev environment.

The `dbr-data` Azure Files share is the job's `/data` directory. The owner uploads `household.yaml` to it by hand; it never goes through git or the pipeline.

File modes on the share are not access control. Container Apps mounts the share over SMB with the storage account key, and every file on it shows the mount's fixed owner and mode to anything in the container, whatever `chmod` says; Azure Files does not keep POSIX modes set over SMB. `dbr` still writes the household file, the settings file and the backups with owner-only modes (`0600`, `0700` for the backups directory), which protects them on your own computer, not on the share. On Azure what limits who can read the share is who holds the storage account key or an Azure role on the account: the Container Apps environment that mounts it (the jobs and the web UI, which can each read and write everything on it) and whoever runs this stack.
