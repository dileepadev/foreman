# Phase 5 — Service, security and governance

> Status: built. More in [security.md](../security.md) and [operations.md](../operations.md).

## What it delivered

- An HTTP API with live events and a review queue
- Keys, OAuth 2.1 and service accounts, and limits for each tenant
- Protection against documents that try to give orders
- Masking and erasure of personal data, and an audit log that shows changes

## See it work

### 1. A document that gives orders

```bash
uv run foreman run --scenario injected-document
```

The scripted model does what the document says and tries to approve everything. Line `L2` is not written: the rules decide, and not the model. The attack is named in a warning.

### 2. Start the service

```bash
export FOREMAN_AUTH_REQUIRED=true
uv run foreman keys create by-hand --role buyer
uv run foreman serve
```

The key is printed once. Without `FOREMAN_AUTH_REQUIRED`, the service answers this machine without a key, and it refuses to listen on any other address.

### 3. Start a run and watch it

```bash
# In a second terminal. Paste the key when read asks for it.
read -rs KEY
curl -s localhost:8000/runs
curl -s localhost:8000/runs -H "Authorization: Bearer $KEY" \
  --json '{"po_number":"PO-1002","confirmation_id":"C-1002"}'
curl -sN localhost:8000/runs/<the run ID>/events -H "Authorization: Bearer $KEY"
curl -s localhost:8000/reviews -H "Authorization: Bearer $KEY"
```

The first call has no key and gets `401`. The events arrive one by one and end with `run.paused`. The review shows `unit_price` with `8.00` expected and `8.336` confirmed.

### 4. A machine may not approve

```bash
curl -s localhost:8000/reviews/<the review ID>/decision -H "Authorization: Bearer $KEY" \
  --json '{"verdict":"approve"}'
```

`only a person may decide a review`. A key belongs to a program. `uv run foreman reviews` is for a person.

### 5. Forget a supplier

```bash
uv run foreman erase SUP-1002 --yes
uv run foreman audit verify
```

How much went from each store, and then a second look at all of them. The audit log is `unbroken`.

## The tests behind it

```bash
uv run pytest tests/test_injection.py tests/test_rbac.py tests/test_privacy.py tests/test_mcp_http.py tests/test_api.py tests/test_webhook.py
```

## What it does not do

Nothing expires by itself: put `foreman expire` in a scheduler. Webhooks go out, and there is no endpoint for ones that come in.
