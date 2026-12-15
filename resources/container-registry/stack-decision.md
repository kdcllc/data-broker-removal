---
domain: container-registry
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
resource_group_name: rg-kdcllc-dbr-acr-prod
working_directory: resources/container-registry
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.container-registry.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/container_registry
  - ../../modules/role_assignment
upstream_domains:
  - identity
---
# Stack decision record: container-registry

One environment, `prod`. There is no dev environment.

Basic registry with the admin user off. The job identity and the web UI's identity (`id-kdcllc-dbr-web-prod`) each get AcrPull; the principal running Terraform gets AcrPush so the image workflow can push.
