# Stack: resources/monitoring/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack.
# No subscription, tenant or principal IDs and no alert address belong here:
# the address (alert_email) comes from a pipeline secret.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

# Azure requires the first day of a month, not before the month the budget
# is created in.
budget_start_date = "2026-12-01T00:00:00Z"

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
