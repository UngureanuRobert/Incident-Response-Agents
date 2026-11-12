output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "aks_name" {
  value = azurerm_kubernetes_cluster.main.name
}

output "acr_login_server" {
  value = azurerm_container_registry.main.login_server
}

output "key_vault_name" {
  value = azurerm_key_vault.main.name
}

output "key_vault_uri" {
  value = azurerm_key_vault.main.vault_uri
}

output "postgres_fqdn" {
  value = azurerm_postgresql_flexible_server.incident_agents.fqdn
}

output "control_plane_identity_client_id" {
  description = "Annotate the incident-agents-api/orchestrator/worker service accounts with this client id (azure.workload.identity/client-id)"
  value       = azurerm_user_assigned_identity.control_plane.client_id
}

output "executor_identity_client_id" {
  description = "Annotate the incident-agents-executor service account with this client id"
  value       = azurerm_user_assigned_identity.executor.client_id
}

output "tenant_id" {
  value = data.azurerm_client_config.current.tenant_id
}
