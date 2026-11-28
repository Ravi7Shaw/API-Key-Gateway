# Quotes API client

A small client for the quotes API. It needs only Python 3.11 and the standard library.

## Set up and check your key

```sh
python setup.py --api-key qk_...
```

If you leave out `--api-key`, the script asks for it, and the input is hidden.

The script:

1. Checks that the key has the expected format. A malformed key is refused without sending anything.
2. Saves your settings to `~/.quotes-client/config.json`, with owner-only permissions. The key is not printed.
3. Runs nine checks and prints PASS or FAIL for each.

| Check | What it proves | Charges |
|---|---|---|
| service reachable | The address answers | No |
| key accepted | The key is known and active | No |
| usage before checks | Starting point for the billing check | No |
| quote served | A real quote comes back | 1 call |
| idempotent retry billed once | A retry with the same key does not bill twice | 1 call |
| usage matches calls | Usage rises by exactly the calls made | No |
| amount in paise | The amount equals calls times the price per call | No |
| unknown key refused | An unknown key gets `invalid_key` | No |
| malformed key refused locally | A malformed key is refused before any request | No |

The script exits with code 0 only if every check passes. If a check fails, send its output to your provider.

## Using the library

```python
from quotes_client import QuotesClient, QuotesError, RateLimitError

client = QuotesClient("http://127.0.0.1:8080", api_key)
quote = client.quote("ABC")  # one billable call
usage = client.usage()  # free: used, remaining, amount in paise

key = QuotesClient.new_idempotency_key()
quote = client.quote("ABC", idempotency_key=key)  # safe to retry with the same key
```

- `client.quote` waits for the time the service asks for when it refuses for rate, up to `max_retries` times.
- It does not retry a quota refusal, or a block for abuse. Retrying those only adds to the problem.
- `RateLimitError` carries `retry_after` in seconds.
- Every other refusal raises `QuotesError`, with `status`, `code` and `message`.

## Tests

```sh
PYTHONPATH=. pytest tests/test_client_offline.py -q   # no service needed
QUOTES_API_KEY=... QUOTES_BASE_URL=... PYTHONPATH=. pytest tests -q   # against a running service
```

## Keys that expire, and rotating them

Some keys expire, for example after 60 minutes. The setup script tells you when:

```sh
python setup.py --api-key qk_...    # shows "This key expires at ..., in about N minutes"
```

Before the key expires, rotate it. The new key is saved, and the old key keeps working for a short overlap:

```sh
python setup.py --rotate
```

Your own code can rotate automatically. Turn on `auto_refresh` and the client rotates the key when less than
five minutes remain, then calls `on_rotate` with the new key so you can save it:

```python
import os
from quotes_client import QuotesClient

client = QuotesClient(
    "http://127.0.0.1:8080",
    os.environ["QUOTES_API_KEY"],
    auto_refresh=True,
    on_rotate=lambda new_key: print("new key received; save it to QUOTES_API_KEY"),
)
client.quote("ABC")
```

Each key can be rotated at most six times an hour. A key that is already being replaced cannot be rotated again.
