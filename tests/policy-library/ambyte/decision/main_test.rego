# Run with: opa test policy-library/rego tests/policy-library
package ambyte.decision_test

import rego.v1

import data.ambyte.decision

policies := {
	"urn:free": {"resource_urn": "urn:free", "meta": {}},
	"urn:geo": {"geofencing": {
		"allowed_regions": ["US"],
		"blocked_regions": ["CN"],
		"is_global_ban": false,
		"reason_code": "GEO-1",
	}},
	"urn:geo_blocklist": {"geofencing": {
		"allowed_regions": [],
		"blocked_regions": ["CN"],
		"is_global_ban": false,
		"reason_code": "GEO-2",
	}},
	"urn:purpose": {"purpose": {
		"allowed_purposes": ["ANALYTICS"],
		"denied_purposes": ["MARKETING"],
		"reason_code": "PUR-1",
	}},
	"urn:retention": {"retention": {
		"max_seconds": 86400,
		"is_indefinite": false,
		"reason_code": "RET-1",
	}},
	"urn:no_training": {"ai_rules": {"training_allowed": false, "fine_tuning_allowed": true, "rag_allowed": true}},
	"urn:no_fine_tuning": {"ai_rules": {"training_allowed": true, "fine_tuning_allowed": false, "rag_allowed": true}},
	"urn:privacy": {"privacy": {
		"method": "PSEUDONYMIZATION",
		"parameters": {},
		"reason_code": "PRIV-1",
	}},
}

request(urn, context) := {"resource_urn": urn, "action": "read", "actor_id": "u1", "context": context}

missing_region := "Context missing 'region' attribute required for geofencing."

# regal ignore:unresolved-reference,external-reference,with-outside-test-context
allowed(req) if decision.allow with input as req with data.ambyte.policies as policies

reasons(req) := msgs if {
	# regal ignore:unresolved-reference,external-reference,with-outside-test-context
	msgs := decision.deny with input as req with data.ambyte.policies as policies
}

# --- Unknown resources ---

test_unknown_resource_denied if {
	req := request("urn:typo", {"region": "US"})
	not allowed(req)
	reasons(req) == {"No policy found for resource 'urn:typo'."}
}

test_missing_resource_urn_denied if {
	req := {"action": "read", "context": {}}
	not allowed(req)
	reasons(req) == {"No policy found for resource ''."}
}

test_no_policies_loaded_denied if {
	not decision.allow with input as request("urn:free", {})
}

test_known_resource_without_constraints_allowed if {
	allowed(request("urn:free", {}))
}

# --- Several matching context keys ---

test_region_takes_priority_over_country if {
	allowed(request("urn:geo", {"region": "US", "country": "CN"}))
	reasons(request("urn:geo", {"region": "CN", "country": "US"})) == {
		"Region 'CN' is explicitly blocked.",
		"Region 'CN' is not in the allowed list.",
	}
}

test_purpose_takes_priority_over_usage if {
	allowed(request("urn:purpose", {"purpose": "analytics", "usage": "marketing"}))
	not allowed(request("urn:purpose", {"purpose": "marketing", "usage": "analytics"}))
}

test_exact_case_takes_priority if {
	allowed(request("urn:geo", {"REGION": "CN", "region": "US"}))
	not allowed(request("urn:geo", {"REGION": "US", "region": "CN"}))
}

test_other_casing_still_matches if {
	allowed(request("urn:geo", {"Region": "us"}))
}

# --- Empty and non-string values ---

test_empty_region_denied_as_missing if {
	every urn in ["urn:geo", "urn:geo_blocklist"] {
		every context in [{}, {"region": null}, {"region": ""}, {"region": null, "country": "US"}] {
			reasons(request(urn, context)) == {missing_region}
		}
	}
}

test_non_string_region_denied if {
	not allowed(request("urn:geo", {"region": 123, "country": "US"}))
}

# --- AI ---

perform(urn, action) := {"resource_urn": urn, "action": action, "actor_id": "u1", "context": {}}

test_training_denied if {
	every action in ["train", "ai_training", "StartTrainingJob"] {
		not allowed(perform("urn:no_training", action))
		allowed(perform("urn:no_fine_tuning", action))
	}
}

test_fine_tuning_denied if {
	every action in ["fine_tune", "fine-tune", "FineTuneModel", "fine_tuning", "ai_fine_tuning"] {
		not allowed(perform("urn:no_fine_tuning", action))
		allowed(perform("urn:no_training", action))
	}
}

test_other_actions_allowed if {
	every action in ["read", "refine", "tuning_report"] {
		allowed(perform("urn:no_training", action))
		allowed(perform("urn:no_fine_tuning", action))
	}
}

# --- Other users of context_val ---

test_retention if {
	now := time.parse_rfc3339_ns("2026-01-10T00:00:00Z")
	not allowed(request("urn:retention", {"created_at": "2026-01-01T00:00:00Z"})) with time.now_ns as now
	allowed(request("urn:retention", {"created_at": "2026-01-09T12:00:00Z"})) with time.now_ns as now
}

test_raw_output_denied if {
	not allowed(request("urn:privacy", {"mode": "RAW"}))
	allowed(request("urn:privacy", {"mode": "masked"}))
}
