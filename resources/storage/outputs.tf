output "storage_account_name" {
  description = "Storage account name (for humans and CI logs only)"
  value       = module.storage_account.name
}
