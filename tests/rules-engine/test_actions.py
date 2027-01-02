import pytest
from ambyte_rules.actions import is_fine_tuning, is_training


@pytest.mark.parametrize('action', ['train', 'train_model', 'ai_training', 'StartTrainingJob', 'retrain'])
def test_training(action):
	assert is_training(action)
	assert not is_fine_tuning(action)


@pytest.mark.parametrize(
	'action',
	[
		'fine_tune',
		'fine-tune',
		'finetune',
		'FineTuneModel',
		'fine_tuning',
		'ai_fine_tuning',
		'finetuning',
		'fine tuned',
	],
)
def test_fine_tuning(action):
	assert is_fine_tuning(action)


@pytest.mark.parametrize('action', ['read', 'write', 'rag_query', 'define', 'refine', 'autotune', 'tuning_report', ''])
def test_other_actions(action):
	assert not is_training(action)
	assert not is_fine_tuning(action)
