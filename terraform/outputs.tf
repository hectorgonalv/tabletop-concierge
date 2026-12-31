output "cloud_run_service_url" {
  description = "Deployed Tabletop Concierge Cloud Run service URL."
  value       = google_cloud_run_v2_service.tabletop_concierge.uri
}

output "artifact_registry_repository" {
  description = "Artifact Registry Docker repository resource name."
  value       = google_artifact_registry_repository.agent_repo.name
}

output "gemini_api_key_secret_id" {
  description = "Secret Manager secret resource ID for populating versions out-of-band."
  value       = google_secret_manager_secret.gemini_api_key.id
}

output "runtime_service_account_email" {
  description = "Least-privilege service account email assigned to Cloud Run."
  value       = google_service_account.agent_runtime.email
}
