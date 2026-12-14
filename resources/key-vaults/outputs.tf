output "key_vault_name" {
  description = "Name of the vault (for humans and CI logs only)"
  value       = module.key_vault.name
}
