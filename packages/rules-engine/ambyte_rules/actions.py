"""
Applications choose the names of their actions. These functions tell which names an AI restriction covers.
Keep them in line with policy-library/rego/ambyte/decision/main.rego.
"""


def is_training(action: str) -> bool:
	"""For example "train_model" or "ai_training"."""
	return 'train' in action.lower()


def is_fine_tuning(action: str) -> bool:
	"""For example "fine_tune", "FineTuneModel" or "ai_fine_tuning"."""
	act = action.lower()
	return 'fine' in act and ('tune' in act or 'tuning' in act)
