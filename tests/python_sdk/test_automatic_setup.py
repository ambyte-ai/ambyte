"""The SDK must work without any setup call: `from ambyte import guard` is enough."""

import logging
from pathlib import Path
from unittest import mock

import ambyte
import pytest
from ambyte.client import AmbyteClient
from ambyte.config import AmbyteMode, get_config, reset_config
from ambyte.core.decision import DecisionEngine


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
	"""A machine with no key, no .env file and nobody logged in."""
	monkeypatch.setattr(Path, 'home', lambda: tmp_path)
	monkeypatch.chdir(tmp_path)
	monkeypatch.delenv('AMBYTE_API_KEY', raising=False)
	monkeypatch.setattr(AmbyteClient, '_instance', None)
	monkeypatch.setattr(DecisionEngine, '_instance', None)
	reset_config()
	yield tmp_path
	reset_config()


def write_credentials(home, text):
	(home / '.ambyte').mkdir()
	(home / '.ambyte' / 'credentials').write_text(text, encoding='utf-8')


def test_key_comes_from_ambyte_login(home):
	write_credentials(home, 'default:\n  api_key: sk_live_from_login\n')
	assert get_config().api_key_value == 'sk_live_from_login'


def test_environment_wins_over_login(home, monkeypatch):
	write_credentials(home, 'default:\n  api_key: sk_live_from_login\n')
	monkeypatch.setenv('AMBYTE_API_KEY', 'sk_live_from_env')
	assert get_config().api_key_value == 'sk_live_from_env'


def test_unreadable_credentials_are_ignored_without_leaking_the_key(home, caplog):
	write_credentials(home, 'default: [api_key: sk_live_secret\n')
	assert get_config().api_key is None
	assert 'Ignoring unreadable' in caplog.text
	assert 'sk_live_secret' not in caplog.text


def test_missing_home_directory(monkeypatch):
	def no_home():
		raise RuntimeError('Could not determine home directory.')

	monkeypatch.setattr(Path, 'home', no_home)
	assert get_config().api_key is None


def test_settings_changed_after_decorating_still_apply(monkeypatch):
	@ambyte.guard('urn:test', action='read')
	def read():
		return 'data'

	@ambyte.audit('urn:test', action='read')
	def audited():
		return 'data'

	monkeypatch.setenv('AMBYTE_API_KEY', 'sk_live_set_later')
	with mock.patch.object(AmbyteClient, 'check_permission', return_value=True):
		assert read() == 'data'
	assert AmbyteClient.get_instance()._headers['Authorization'] == 'Bearer sk_live_set_later'


def test_missing_key_is_explained(caplog):
	with caplog.at_level(logging.WARNING, logger='ambyte'):
		AmbyteClient.get_instance()
	assert 'ambyte login' in caplog.text


def test_init_still_works_but_is_deprecated():
	with pytest.warns(DeprecationWarning, match='no longer needed'):
		ambyte.init(api_key='sk_live_explicit', mode='OFF')
	assert get_config().api_key_value == 'sk_live_explicit'
	assert get_config().mode == AmbyteMode.OFF
