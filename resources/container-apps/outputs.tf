output "job_name" {
  description = "Name of the cycle job (for humans and CI logs only)"
  value       = module.cycle_job.name
}
