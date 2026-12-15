# Stack: resources/container-apps/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack, which is
# what lets other stacks rebuild these names in their data.tf.
# No subscription, tenant or principal IDs belong here: they come from the
# pipeline's OIDC secrets.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

# The check, every 15 minutes. `dbr scheduled` reads the household's settings file on
# the data share and exits in seconds when nothing is due. It honours the Run page's
# requests (a cycle or an inbox read; the page only writes the request into that file
# and starts no job) whatever the schedule; with the schedule weekly or monthly it
# also reads the inbox once a UTC day and runs a cycle when one is due. With the
# schedule off (the default) it does nothing by itself. The owner picks the schedule
# on the Run page, so no Terraform change is needed to change it. While the bundled
# search flows are empty a cycle visits no broker site, and sending stays off.
job_args        = ["scheduled"]
cron_expression = "*/15 * * * *"

# The inbox job stays manual: the check above reads the inbox once a day and on the Run
# page's request. Both jobs read the mailbox settings from the mail vault at run time;
# nothing about mail is set here.
inbox_cron_expression = null

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
