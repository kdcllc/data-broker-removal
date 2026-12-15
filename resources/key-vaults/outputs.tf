output "key_vault_name" {
  description = "Name of the vault (for humans and CI logs only)"
  value       = module.key_vault.name
}

output "mail_key_vault_name" {
  description = "Name of the mail vault (for humans and CI logs only)"
  value       = module.mail_key_vault.name
}
