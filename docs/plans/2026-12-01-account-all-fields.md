# Account lookup: keep every field the API returns

## Problem

The account lookup endpoint (`/services/xauthn/?op=info`) answers with a JSON
object whose `values` member describes the account. `Account` copies ten named
keys out of `values` and drops the rest, so `Account.to_dict()` and
`ia account <user>` never show a key the endpoint adds later (a `comments`
field is expected). A field was already added by hand once (commit e8465f8).

## How `Account` works today

`internetarchive/account.py` defines `Account` as a plain `@dataclass`
(not frozen, `eq=True`, so `__hash__` is `None`).

Dataclass fields, in order, which is also the order of the generated
`__init__` parameters:

| # | Field | Type | Default |
|---|-------|------|---------|
| 1 | `locked` | `bool` | required |
| 2 | `verified` | `bool` | required |
| 3 | `email` | `str` | required |
| 4 | `canonical_email` | `str` | required |
| 5 | `itemname` | `str` | required |
| 6 | `screenname` | `str` | required |
| 7 | `notifications` | `list[str]` | required |
| 8 | `has_disability_access` | `bool` | required |
| 9 | `lastlogin` | `str` | required |
| 10 | `createdate` | `str` | required |
| 11 | `session` | `ArchiveSession` | `get_session()` via `default_factory` |
| 12 | `API_BASE_URL` | `str` | `'/services/xauthn/'` |

`API_BASE_URL` is annotated without `ClassVar`, so it is a real dataclass field
and the twelfth positional parameter; `API_INFO_PARAMS` and
`API_LOCK_UNLOCK_PARAMS` are `ClassVar`s and are not fields. All twelve fields
take part in the generated `__repr__` and `__eq__`.

### Ways a caller builds an `Account`

1. `Account.from_account_lookup(identifier_type, identifier, session=None)`:
   `_fetch_account_data_from_api` POSTs the identifier to the endpoint, raises
   `AccountAPIError` when the request fails, when the answer has a truthy
   `error`, or when `values` is missing or empty, and returns `j["values"]`.
   That dict goes to `from_json`.
2. `Account.from_json(json_data, session=None)`: raises `ValueError` if any of
   the ten keys is missing (this check stays as it is in this change), raises
   `TypeError` if `session` is given and is not an `ArchiveSession`, then calls
   the constructor with the ten keys as keyword arguments. Other keys in
   `json_data` are ignored.
3. `Account(...)` directly, with keyword arguments, positional arguments, or a
   mix, including `session` and `API_BASE_URL` positionally as the 11th and
   12th arguments.

### What reads it

- `lock()` and `unlock()` read `itemname`, `session` and `API_BASE_URL`.
- `to_dict()` builds a new dict of the ten attributes, in the order `locked`,
  `verified`, `email`, `canonical_email`, `itemname`, `screenname`,
  `notifications`, `has_disability_access`, `lastlogin`, `createdate`. The
  values are the attribute objects themselves, so `to_dict()["notifications"]`
  is the same list object as `account.notifications`. A changed attribute is
  reflected in the next `to_dict()`.
- `internetarchive/cli/ia_account.py` is the only caller inside the package.

### What `ia account` prints today

| Option | Output on stdout |
|--------|------------------|
| none | `json.dumps(account.to_dict())`: the ten keys in the order above |
| `-g`, `--get-email` | `account.canonical_email` |
| `-s`, `--get-screenname` | `account.screenname` |
| `-i`, `--get-itemname` | `account.itemname` |
| `-l`, `--is-locked` | `account.locked` (`True` or `False`) |
| `-L`, `--lock` | the lock response body |
| `-u`, `--unlock` | the unlock response body |
| API error (`error` set or empty `values`) | `json.dumps` of the whole response, exit 1 |
| request error (HTTP error, connection) | `error: Failed to fetch account data: ...` on stderr, exit 1 |

A missing required key makes `from_json` raise `ValueError`, which the CLI does
not catch: the command ends with a traceback.

### What the tests cover

`tests/cli/test_ia_account.py` has three hermetic tests using the `responses`
mock: the default lookup output, the API-error output and the request-error
output. Nothing tests `from_json`, `to_dict()`, direct construction, the
`--get-*`, `--is-locked`, `--lock` or `--unlock` options, or the missing-key
error.

## Design

### A new field holding the received `values`

```python
raw_values: dict | None = field(default=None, init=False, repr=False, compare=False)
```

placed after `API_BASE_URL`, the last field.

- `init=False`: the field is not a constructor parameter at all, so the
  generated `__init__` signature is unchanged, and no positional or keyword call
  that works today can change meaning. Being last also means it cannot shift
  any positional argument even if `init` were ever turned on.
- `from_json` sets it after construction to a deep copy of `json_data`. A
  directly built `Account` keeps `None`.
- `repr=False`: `repr()` stays exactly as it is today; dumping every received
  field (possibly large or sensitive) into logs is not wanted.
- `compare=False`: equality stays exactly as it is today. An account built from
  a lookup and one built directly with the same ten values and session still
  compare equal, as they do now.

### `to_dict()`

1. The ten keys first, in today's order, with today's values: the current
   attributes, the same objects as today. When an attribute is changed after
   construction, `to_dict()` returns the changed value, as today.
2. Then every other key of `raw_values`, in the order received, each value a
   deep copy.

A directly built `Account` (no `raw_values`) returns exactly today's ten keys.
Because the ten keys keep their order and come first, `ia account <user>`
prints exactly today's output when the endpoint sends only the ten keys, and
today's output followed by the extra keys when it sends more.

### References a caller could mutate

- The dict passed to `from_json` is deep-copied, so changing it afterwards does
  not change the `Account`.
- The extra keys in `to_dict()` are deep copies, so changing them does not
  change the `Account`.
- The ten known keys keep today's behaviour: `to_dict()` hands out the
  attribute objects, so mutating the `notifications` list in the returned dict
  mutates `account.notifications`, exactly as it does today. Changing that is
  out of scope.
- `account.raw_values` is the `Account`'s own state, like `notifications`;
  mutating it in place changes what later `to_dict()` calls return for the
  extra keys. It is documented as the object as received.
- `copy.copy(account)` shares one `raw_values` dict between the two copies, as
  it already shares the `notifications` list; `copy.deepcopy` does not.
- `from_json` now deep-copies its input. Any dict decoded from JSON can be
  deep-copied; a caller passing an object that cannot be deep-copied inside
  the dict would now get an error from `copy.deepcopy`. No such use is known.

### `ia account`

`ia_account.py` needs no change: it already prints `to_dict()`. The other
options read the same attributes as before.

## What could break for an outside caller, and why it does not

- Positional or keyword construction: the `__init__` signature is unchanged
  (`init=False`).
- Attribute reads and writes: the ten attributes, `session` and `API_BASE_URL`
  are unchanged.
- `repr()` and `==`: unchanged (`repr=False`, `compare=False`).
- `to_dict()` on a directly built `Account`: unchanged. On a looked-up
  `Account`: the same ten keys and values in the same order, plus any extra
  keys at the end. A caller that assumed exactly ten keys from a lookup would
  see more; that is the point of the change.
- `from_json` with a missing key: still `ValueError`, same message.
- Introspection: `dataclasses.fields(Account)` lists one more field, and
  `dataclasses.asdict()` / `astuple()` gain one more entry at the end. These
  are the only visible differences for code that introspects the dataclass.
- `dataclasses.replace(account, ...)`: works as before; the copy gets
  `raw_values=None` (an `init=False` field is reset to its default), so its
  `to_dict()` returns the ten keys.

## Tests (written first, failing before the change)

- Lookup whose `values` has extra keys (`comments` and a nested object):
  `to_dict()` returns them after the ten keys; `ia account <user>` prints them.
- `from_json` keeps extra keys; deep-copies its input; `to_dict()` extras are
  copies; changed attributes are reflected.
- Direct construction (keyword and positional, including `session`
  positionally) returns exactly the ten keys; `repr()` and `==` ignore
  `raw_values`.
- `from_json` raises `ValueError` with today's message when a required key is
  missing.
- `--get-email`, `--get-screenname`, `--get-itemname`, `--is-locked`,
  `--lock`, `--unlock` print today's output with extra keys present.

## Not verified

The real response shape beyond the ten documented keys was not checked; the
tests use the ten keys plus invented extra keys. No request was sent to
archive.org.
