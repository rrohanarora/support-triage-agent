variable "project_id" {
  description = "Google Cloud project ID where resources will be provisioned."
  type        = string
}

variable "region" {
  description = "Google Cloud region for Cloud Run and Artifact Registry."
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Name of the Cloud Run service and supporting resources."
  type        = string
  default     = "support-triage-agent"
}

variable "container_image" {
  description = "Full Artifact Registry container image URI for the agent service."
  type        = string
}

variable "fast_model" {
  description = "Fast Gemini model ID for coordinator triage and lookups."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "reasoning_model" {
  description = "Reasoning Gemini model ID for complex refund and policy disputes."
  type        = string
  default     = "gemini-4-neon"
}

variable "use_cloud_dlp" {
  description = "Enable Google Cloud Sensitive Data Protection (DLP) API for PII scrubbing."
  type        = bool
  default     = false
}
