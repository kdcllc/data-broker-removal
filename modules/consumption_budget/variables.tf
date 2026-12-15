variable "name" {
  description = "Name of the budget"
  type        = string
}

variable "subscription_id" {
  description = "Subscription resource ID the budget applies to (/subscriptions/...)"
  type        = string
}

variable "amount" {
  description = "Monthly budget amount"
  type        = number
}

variable "start_date" {
  description = "First day of a month, not before the month the budget is created in (RFC 3339)"
  type        = string
}

variable "resource_group_names" {
  description = "Resource groups the budget counts"
  type        = list(string)
}

variable "thresholds" {
  description = "Percent of the amount at which to notify"
  type        = list(number)
  default     = [80, 100]
}

variable "threshold_type" {
  description = "Actual or Forecasted spend"
  type        = string
  default     = "Actual"
}

variable "action_group_ids" {
  description = "Resource IDs of the action groups to notify"
  type        = list(string)
}
