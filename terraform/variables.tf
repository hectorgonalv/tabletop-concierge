variable "project_id" {
  description = "Google Cloud Project ID where Tabletop Concierge resources are provisioned."
  type        = string
}

variable "region" {
  description = "Google Cloud region for Cloud Run and Artifact Registry."
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Cloud Run service name."
  type        = string
  default     = "tabletop-concierge"
}

variable "artifact_registry_repo" {
  description = "Artifact Registry repository ID for container images."
  type        = string
  default     = "tabletop-concierge-repo"
}

variable "container_image" {
  description = "Full Artifact Registry image URI built and pushed for deployment."
  type        = string
}

variable "gemini_api_key_secret_id" {
  description = "Secret Manager secret ID storing the Gemini API key (populate version out-of-band)."
  type        = string
  default     = "tabletop-concierge-gemini-api-key"
}

variable "use_vertex_ai" {
  description = "When true, route Gemini inference through Vertex AI using the runtime SA."
  type        = bool
  default     = true
}

variable "fast_model_name" {
  description = "Fast model used for routing, shelf filtering, retrieval, and campaign logging."
  type        = string
  default     = "gemini-helium"
}

variable "reasoning_model_name" {
  description = "Reasoning model used by the Rules Adjudicator specialist."
  type        = string
  default     = "gemini-4-neon"
}
