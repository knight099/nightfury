output "backend_url" {
  description = "Cloud Run backend URL (set as NEXT_PUBLIC_API_URL in frontend)"
  value       = google_cloud_run_v2_service.backend.uri
}

output "gcs_bucket" {
  description = "GCS bucket name for event snapshots and clips"
  value       = google_storage_bucket.events.name
}

output "artifact_registry" {
  description = "Artifact Registry host for Docker images"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.nightwatch.repository_id}"
}

output "backend_service_account" {
  description = "Backend service account email (for Cloud Run identity)"
  value       = google_service_account.backend.email
}

output "next_steps" {
  description = "What to do after terraform apply"
  value       = <<-EOT
    1. Update frontend env:
         NEXT_PUBLIC_API_URL=${google_cloud_run_v2_service.backend.uri}
       Then redeploy frontend (Vercel: push to main or run `vercel --prod`)

    2. Run alembic migrations against your production DB:
         DATABASE_URL=<prod-url> alembic upgrade head

    3. Pair an edge box: run the agent on the customer LAN with
         BACKEND_URL=${google_cloud_run_v2_service.backend.uri}
  EOT
}
