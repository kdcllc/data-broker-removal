# Stack: resources/container-apps/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack, which is
# what lets other stacks rebuild these names in their data.tf.
# No subscription, tenant or principal IDs belong here: they come from the
# pipeline's OIDC secrets.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

# The daily check, at 13:00 UTC. `dbr scheduled` reads the household's settings file
# on the data share: with the schedule off (the default) it does nothing; weekly or
# monthly, it reads the inbox each day and runs a cycle when one is due, or when the
# owner asked for one on the Run page. The owner picks the schedule there, so no
# Terraform change is needed to change it. While the bundled search flows are empty a
# cycle visits no broker site, and sending stays off.
job_args        = ["scheduled"]
cron_expression = "0 13 * * *"

# The inbox job stays manual: the daily check above already reads the inbox, and the
# Run page's "Read the inbox now" starts this job. Both jobs read the mailbox settings
# from the mail vault at run time; nothing about mail is set here.
inbox_cron_expression = null

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
