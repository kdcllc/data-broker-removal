output "job_name" {
  description = "Name of the cycle job (for humans and CI logs only)"
  value       = module.cycle_job.name
}

output "inbox_job_name" {
  description = "Name of the inbox job, or null while mail_secrets_ready is false"
  value       = one(module.inbox_job[*].name)
}
