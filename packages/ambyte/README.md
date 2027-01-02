# Ambyte

**Policy as Code for Data & AI.**

Turn legal obligations into machine-enforceable data policies. Ambyte reads your contracts, extracts constraints using AI, resolves conflicts, and compiles them into executable policies for Snowflake, Databricks, AWS IAM, and Python applications.

## Installation

```bash
pip install ambyte
```

## Quick Start

Run `ambyte login`, or set `AMBYTE_API_KEY` on servers. The SDK picks it up by itself.

```python
from ambyte import guard, trace

@guard(resource="urn:snowflake:prod:sales_data", action="read", context={"purpose": "marketing"})
def fetch_sales_data():
    return db.query("SELECT * FROM sales_data")
```

- If a policy denies access, `guard` raises `AmbyteAccessDenied`.
- If the API key is missing or rejected, it raises `AmbyteRequestRejected`. To develop without a server, set `AMBYTE_MODE=OFF`.
- If the Control Plane is down, access is allowed and a warning is logged. Set `AMBYTE_FAIL_OPEN=false` to block instead.
- Audit logs and lineage that can't be sent are kept in `~/.ambyte/unsent` and sent later, even if your program has stopped in the meantime. In containers, set `AMBYTE_UNSENT_EVENTS_PATH` to a folder on a volume. If several applications share a machine, give each its own `AMBYTE_SERVICE_NAME`.

## Optional Extras

```bash
# Databricks Unity Catalog connector
pip install ambyte[databricks]
```

For full documentation and architecture details, visit the [GitHub repository](https://github.com/ambyte-ai/ambyte).
