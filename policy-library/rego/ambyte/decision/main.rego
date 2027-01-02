package ambyte.decision

import rego.v1

# ==============================================================================
# INPUT CONTRACT
# Expects standard Ambyte CheckRequest:
# {
#   "resource_urn": "urn:snowflake:prod:sales",
#   "action": "read",
#   "actor_id": "user_123",
#   "context": { "region": "US", "purpose": "MARKETING" }
# }
# ==============================================================================

# By default, we deny access unless explicitly allowed.
default allow := false

# Access is allowed if the resource has a policy and no denying constraints are triggered.
allow if {
	target_policy
	count(deny) == 0
}

# The target policy is retrieved from the generated data.json bundle.
# It only exists at runtime, so Regal cannot resolve it statically.
# regal ignore:unresolved-reference
target_policy := data.ambyte.policies[input.resource_urn]

# Unknown Resource (Fail Closed)
# Known resources without constraints still have an entry in the bundle, so a
# missing entry means the URN is absent, mistyped or was never compiled.
deny contains msg if {
	not target_policy
	urn := object.get(input, "resource_urn", "")
	msg := sprintf("No policy found for resource '%v'.", [urn])
}

# ==============================================================================
# 1. GEOFENCING (Space)
# ==============================================================================

# Global Ban
deny contains msg if {
	rule := target_policy.geofencing
	rule.is_global_ban == true
	msg := sprintf("Global Data Ban active (Source: %s)", [rule.reason_code])
}

# Missing Context (Fail Closed)
deny contains msg if {
	rule := target_policy.geofencing
	rule.is_global_ban == false
	not context_val(["region", "geo", "location", "country"])
	count(rule.allowed_regions) + count(rule.blocked_regions) > 0
	msg := "Context missing 'region' attribute required for geofencing."
}

# Explicitly Blocked
deny contains msg if {
	rule := target_policy.geofencing
	region := upper(context_val(["region", "geo", "location", "country"]))
	region in rule.blocked_regions
	msg := sprintf("Region '%s' is explicitly blocked.", [region])
}

# Not in Allowlist
deny contains msg if {
	rule := target_policy.geofencing
	count(rule.allowed_regions) > 0
	region := upper(context_val(["region", "geo", "location", "country"]))
	not region in rule.allowed_regions
	msg := sprintf("Region '%s' is not in the allowed list.", [region])
}

# ==============================================================================
# 2. PURPOSE LIMITATION (Intent)
# ==============================================================================

# Missing Context (Fail Closed)
deny contains msg if {
	rule := target_policy.purpose
	count(rule.allowed_purposes) + count(rule.denied_purposes) > 0
	not context_val(["purpose", "intent", "usage"])
	msg := "Context missing 'purpose' attribute."
}

# Explicitly Denied
deny contains msg if {
	rule := target_policy.purpose
	purpose := upper(context_val(["purpose", "intent", "usage"]))
	purpose in rule.denied_purposes
	msg := sprintf("Purpose '%s' is forbidden.", [purpose])
}

# Not in Allowlist
deny contains msg if {
	rule := target_policy.purpose
	count(rule.allowed_purposes) > 0
	purpose := upper(context_val(["purpose", "intent", "usage"]))
	not purpose in rule.allowed_purposes
	msg := sprintf("Purpose '%s' is not explicitly allowed.", [purpose])
}

# ==============================================================================
# 3. AI / ML RULES (Usage)
# ==============================================================================

deny contains msg if {
	rule := target_policy.ai_rules
	act := lower(input.action)
	contains(act, "train")
	rule.training_allowed == false
	msg := "AI Training is prohibited by policy."
}

deny contains msg if {
	rule := target_policy.ai_rules
	act := lower(input.action)
	is_fine_tuning_action(act)
	rule.fine_tuning_allowed == false
	msg := "Model Fine-Tuning is prohibited by policy."
}

deny contains msg if {
	rule := target_policy.ai_rules
	act := lower(input.action)
	is_rag_action(act)
	rule.rag_allowed == false
	msg := "RAG/Retrieval usage is prohibited by policy."
}

# ==============================================================================
# 4. RETENTION (Time)
# ==============================================================================

deny contains msg if {
	rule := target_policy.retention
	rule.is_indefinite == false

	created_at := context_val(["created_at", "creation_date", "date"])
	created_at != null

	# Parse ISO8601 string to nanoseconds and calculate age
	created_ns := time.parse_rfc3339_ns(created_at)
	age_ns := time.now_ns() - created_ns
	max_ns := rule.max_seconds * 1000000000

	age_ns > max_ns

	# Calculate days for human-readable error message
	age_days := round(age_ns / (((1000000000 * 60) * 60) * 24))
	max_days := round(max_ns / (((1000000000 * 60) * 60) * 24))

	msg := sprintf("Data expired. Age %vd > Limit %vd.", [age_days, max_days])
}

# ==============================================================================
# 5. PRIVACY (Transformation)
# ==============================================================================

deny contains msg if {
	rule := target_policy.privacy
	rule.method != "UNSPECIFIED"

	fmt := lower(context_val(["output_format", "mode", "format"]))
	is_raw_format(fmt)

	msg := sprintf("Access Denied: Policy requires '%s', but '%s' output was requested.", [rule.method, fmt])
}

# ==============================================================================
# UTILITY HELPERS
# ==============================================================================

is_fine_tuning_action(act) if {
	contains(act, "fine")
	contains(act, "tune")
}

is_fine_tuning_action(act) if {
	contains(act, "fine")
	contains(act, "tuning")
}

is_rag_action(act) if contains(act, "rag")
is_rag_action(act) if contains(act, "retrieval")

is_raw_format("raw")

is_raw_format("cleartext")

is_raw_format("unmasked")

is_raw_format("decrypt")

# Finds a value in input.context using case-insensitive keys, returned as a string.
# If several keys match, the earliest one in `keys` wins, and an exact-case match
# beats other casings. If the winning value is empty, the result is undefined, so
# callers treat it as missing instead of falling back to a lower-priority key.
# Matches Python's `_get_context_val` heuristic.
context_val(keys) := sprintf("%v", [val]) if {
	# Tuples sort by key priority, then exact match (false < true), then key name.
	matches := {[i, ctx_k != k, ctx_k] |
		some i, k in keys
		some ctx_k, _ in input.context
		lower(ctx_k) == lower(k)
	}
	val := input.context[min(matches)[2]]
	not val in {null, false, 0, "", [], {}}
}
