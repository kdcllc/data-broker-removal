# Stack: resources/container-apps/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack, which is
# what lets other stacks rebuild these names in their data.tf.
# No subscription, tenant or principal IDs belong here: they come from the
# pipeline's OIDC secrets.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

# `check` reads the household file and catalog and contacts no broker. The job
# switches to `run` once the browser worker can search real broker sites.
job_args        = ["check"]
cron_expression = null

# The inbox job is manual unless a cron schedule is set. Both jobs read the mailbox
# settings from the mail vault at run time; nothing about mail is set here.
inbox_cron_expression = null

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
