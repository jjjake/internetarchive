import copy
import dataclasses

import pytest
import responses

from internetarchive import get_session
from internetarchive.account import Account
from tests.conftest import TEST_CONFIG, IaRequestsMock

XAUTHN_URL = 'https://archive.org/services/xauthn/'

# The ten keys Account copies, in the order to_dict() returns them.
KNOWN_KEYS = (
    'locked',
    'verified',
    'email',
    'canonical_email',
    'itemname',
    'screenname',
    'notifications',
    'has_disability_access',
    'lastlogin',
    'createdate',
)

ACCOUNT_VALUES = {
    'canonical_email': 'foo@example.com',
    'email': 'Foo@example.com',
    'has_disability_access': False,
    'itemname': '@foo',
    'locked': False,
    'notifications': ['n1'],
    'screenname': 'foo',
    'verified': True,
    'lastlogin': '2026-01-01 00:00:00',
    'createdate': '2020-01-01 00:00:00',
}

# Invented extra keys: the real response shape beyond the ten keys is not known.
EXTRA_VALUES = {
    'comments': 'a comment',
    'nested': {'a': [1, 2], 'b': {'c': 'd'}},
}


@pytest.fixture
def session():
    # A session built from the test config only, never the user's own config.
    return get_session(config_file=TEST_CONFIG)


def _known(values):
    return {k: values[k] for k in KNOWN_KEYS}


def _direct_kwargs(session):
    return {**_known(ACCOUNT_VALUES), 'session': session}


def test_from_json_without_extra_keys_returns_the_ten_keys(session):
    account = Account.from_json(dict(ACCOUNT_VALUES), session)
    d = account.to_dict()
    assert list(d) == list(KNOWN_KEYS)
    assert d == ACCOUNT_VALUES


def test_from_json_keeps_extra_keys_after_the_ten_keys(session):
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    d = account.to_dict()
    assert list(d) == [*KNOWN_KEYS, *EXTRA_VALUES]
    assert d == {**ACCOUNT_VALUES, **EXTRA_VALUES}
    assert account.raw_values == {**ACCOUNT_VALUES, **EXTRA_VALUES}


def test_from_account_lookup_keeps_extra_keys(session):
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.POST,
            XAUTHN_URL,
            json={'success': True, 'values': {**ACCOUNT_VALUES, **EXTRA_VALUES}},
        )
        account = Account.from_account_lookup('screenname', 'foo', session=session)
    d = account.to_dict()
    assert list(d) == [*KNOWN_KEYS, *EXTRA_VALUES]
    assert d == {**ACCOUNT_VALUES, **EXTRA_VALUES}


@pytest.mark.parametrize('missing', KNOWN_KEYS)
def test_from_json_missing_required_key_raises(session, missing):
    values = {**ACCOUNT_VALUES, **EXTRA_VALUES}
    del values[missing]
    with pytest.raises(
        ValueError,
        match=rf'^Missing required requried_field in JSON data: {missing}$',
    ):
        Account.from_json(values, session)


def test_from_json_rejects_a_non_session():
    with pytest.raises(TypeError):
        Account.from_json(dict(ACCOUNT_VALUES), session=object())  # type: ignore[arg-type]


def test_to_dict_reflects_changed_attributes(session):
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    account.locked = True
    account.screenname = 'bar'
    d = account.to_dict()
    assert d['locked'] is True
    assert d['screenname'] == 'bar'
    assert d['comments'] == 'a comment'


def test_from_json_copies_its_input(session):
    values = copy.deepcopy({**ACCOUNT_VALUES, **EXTRA_VALUES})
    account = Account.from_json(values, session)
    values['comments'] = 'changed'
    values['nested']['a'].append(3)
    values['new'] = 'x'
    assert account.to_dict() == {**ACCOUNT_VALUES, **EXTRA_VALUES}


def test_to_dict_extra_values_are_copies(session):
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    d = account.to_dict()
    d['nested']['a'].append(3)
    d['nested']['b']['c'] = 'changed'
    assert account.to_dict()['nested'] == EXTRA_VALUES['nested']


def test_to_dict_known_values_are_the_attributes(session):
    # Unchanged behaviour: the ten keys hand out the attribute objects.
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    assert account.to_dict()['notifications'] is account.notifications


def test_direct_construction_with_keywords_returns_the_ten_keys(session):
    account = Account(**_direct_kwargs(session))
    d = account.to_dict()
    assert list(d) == list(KNOWN_KEYS)
    assert d == ACCOUNT_VALUES
    assert account.raw_values is None


def test_direct_construction_with_positional_arguments(session):
    args = [ACCOUNT_VALUES[k] for k in KNOWN_KEYS]
    account = Account(*args, session, '/custom/')
    assert account.session is session
    assert account.API_BASE_URL == '/custom/'
    assert account.raw_values is None
    assert account.to_dict() == ACCOUNT_VALUES


def test_raw_values_is_not_a_constructor_argument(session):
    with pytest.raises(TypeError):
        Account(**_direct_kwargs(session), raw_values={})  # type: ignore[call-arg]


def test_repr_and_equality_ignore_raw_values(session):
    direct = Account(**_direct_kwargs(session))
    looked_up = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    assert repr(direct) == repr(looked_up)
    assert 'raw_values' not in repr(looked_up)
    assert 'comments' not in repr(looked_up)
    assert direct == looked_up


def test_raw_values_mutated_in_place_changes_to_dict(session):
    # raw_values is the Account's own state, like notifications.
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    assert account.raw_values is not None
    account.raw_values['comments'] = 'changed'
    assert account.to_dict()['comments'] == 'changed'


def test_raw_values_cannot_override_a_known_key(session):
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    assert account.raw_values is not None
    account.raw_values['locked'] = True
    assert account.to_dict()['locked'] is False


def test_replace_resets_raw_values(session):
    account = Account.from_json({**ACCOUNT_VALUES, **EXTRA_VALUES}, session)
    replaced = dataclasses.replace(account, locked=True)
    assert replaced.raw_values is None
    assert list(replaced.to_dict()) == list(KNOWN_KEYS)
