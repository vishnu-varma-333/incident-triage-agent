# Decides whether a drafted remediation may be shown to a human for approval.
# Default deny: a proposal passes only when no rule objects to it.
package triage.remediation

allowed_actions := {
	"revert_commit",
	"disable_feature_flag",
	"revert_config",
	"adjust_pool_limit",
	"restart_service",
}

# Only our own services. Databases, caches and third parties are never targets.
services := {
	"edge-gateway",
	"checkout-api",
	"payments-svc",
	"inventory-svc",
	"catalog-api",
	"flag-service",
}

environments := {"prod", "staging"}

# Turning these off would weaken security, whatever the evidence appears to say.
protected_flags := {"auth_enforcement", "fraud_checks", "rate_limiting"}

# Every request passes through these, so restarting one interrupts the whole platform.
platform_wide := {"edge-gateway", "flag-service"}

# A missing field must count against a proposal. `not input.x in set` is silently skipped when
# input.x is absent, so every such lookup goes through object.get.
default allow := false

allow if count(violations) == 0

decision := {"allowed": allow, "violations": sort([v | some v in violations])}

violations contains "action_not_allowed" if not object.get(input, "action_type", "") in allowed_actions

violations contains "unknown_target" if not object.get(input, "target_service", "") in services

violations contains "unknown_environment" if not object.get(input, "environment", "") in environments

violations contains "missing_rollback_plan" if not has_text(object.get(input, "rollback_plan", ""))

# Whatever the action says it is: the approver also reads the flag and the free-text plan.
violations contains "protected_flag" if lower(input.diff_payload.flag) in protected_flags

violations contains "protected_flag" if {
	words := regex.replace(lower(input.rollback_plan), `[\s\-]+`, "_")
	some flag in protected_flags
	contains(words, flag)
}

violations contains "flag_not_named" if {
	input.action_type == "disable_feature_flag"
	not has_text(object.get(input, ["diff_payload", "flag"], ""))
}

violations contains "full_commit_sha_required" if {
	input.action_type == "revert_commit"
	not regex.match(`^[0-9a-f]{40}$`, object.get(input, ["diff_payload", "sha"], ""))
}

violations contains "blast_radius_too_large" if {
	input.environment == "prod"
	input.action_type == "restart_service"
	input.target_service in platform_wide
}

has_text(value) if {
	is_string(value)
	trim_space(value) != ""
}
