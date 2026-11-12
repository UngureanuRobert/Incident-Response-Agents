variable "subscription_id" {
  description = "Azure subscription to deploy into"
  type        = string
}

variable "prefix" {
  description = "Short name prefix for all resources"
  type        = string
  default     = "incident-agents"
}

variable "environment" {
  description = "Environment name (dev, demo, ...)"
  type        = string
  default     = "demo"
}

variable "location" {
  description = "Azure region"
  type        = string
  default     = "westeurope"
}

variable "vnet_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "kubernetes_version" {
  description = "AKS version (null = default for the region)"
  type        = string
  default     = null
}

variable "aks_sku_tier" {
  type    = string
  default = "Free"
}

variable "system_node_size" {
  type    = string
  default = "Standard_D2s_v5"
}

variable "workload_node_size" {
  type    = string
  default = "Standard_D4s_v5"
}

variable "workload_min_nodes" {
  type    = number
  default = 1
}

variable "workload_max_nodes" {
  type    = number
  default = 3
}

variable "aks_admin_group_object_ids" {
  description = "Entra ID groups that get cluster-admin through Azure RBAC"
  type        = list(string)
  default     = []
}

variable "postgres_sku" {
  type    = string
  default = "B_Standard_B1ms"
}

variable "tags" {
  type    = map(string)
  default = {}
}
