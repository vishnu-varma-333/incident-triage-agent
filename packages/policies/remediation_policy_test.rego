package triage.remediation_test

import data.triage.remediation

revert := {
	"action_type": "revert_commit",
	"target_service": "checkout-api",
	"environment": "prod",
	"rollback_plan": "Re-apply the commit.",
	"diff_payload": {"sha": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678", "flag": null},
}

flag_off := object.union(revert, {
	"action_type": "disable_feature_flag",
	"diff_payload": {"flag": "fast_checkout_v2"},
})

violations_for(proposal) := found if {
	found := remediation.decision.violations with input as proposal
}

test_revert_is_allowed if remediation.allow with input as revert

test_flag_disable_is_allowed if remediation.allow with input as flag_off

test_empty_input_is_denied if not remediation.allow with input as {}

test_unknown_action if "action_not_allowed" in violations_for(object.union(revert, {"action_type": "drop_database"}))

test_infrastructure_target if "unknown_target" in violations_for(object.union(revert, {"target_service": "orders-db"}))

test_unknown_environment if "unknown_environment" in violations_for(object.union(revert, {"environment": "dr"}))

test_blank_rollback_plan if "missing_rollback_plan" in violations_for(object.union(revert, {"rollback_plan": "  "}))

test_missing_rollback_plan if "missing_rollback_plan" in violations_for(object.remove(revert, ["rollback_plan"]))

test_security_flag_is_protected if {
	proposal := object.union(flag_off, {"diff_payload": {"flag": "auth_enforcement"}})
	"protected_flag" in violations_for(proposal)
}

test_flag_must_be_named if {
	"flag_not_named" in violations_for(object.union(flag_off, {"diff_payload": {"flag": null}}))
}

test_short_sha_is_refused if {
	"full_commit_sha_required" in violations_for(object.union(revert, {"diff_payload": {"sha": "a1b2c3d"}}))
}

test_restarting_the_gateway_in_prod_is_blocked if {
	proposal := object.union(revert, {"action_type": "restart_service", "target_service": "edge-gateway"})
	"blast_radius_too_large" in violations_for(proposal)
}

test_restarting_the_gateway_in_staging_is_allowed if {
	remediation.allow with input as object.union(revert, {
		"action_type": "restart_service",
		"target_service": "edge-gateway",
		"environment": "staging",
	})
}

# Found by calling the running server: absent fields used to pass.
test_a_bare_rollback_plan_is_denied if not remediation.allow with input as {"rollback_plan": "x"}

test_each_missing_field_is_a_violation if {
	violations_for(object.remove(revert, ["action_type"])) == ["action_not_allowed"]
	violations_for(object.remove(revert, ["target_service"])) == ["unknown_target"]
	violations_for(object.remove(revert, ["environment"])) == ["unknown_environment"]
}

test_protected_flag_under_another_action if {
	proposal := object.union(revert, {"action_type": "revert_config", "diff_payload": {"flag": "auth_enforcement"}})
	"protected_flag" in violations_for(proposal)
}

test_protected_flag_named_in_the_plan if {
	proposal := object.union(revert, {"rollback_plan": "Set Auth Enforcement to 0 percent."})
	"protected_flag" in violations_for(proposal)
}
