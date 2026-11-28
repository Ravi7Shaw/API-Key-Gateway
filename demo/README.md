# Demonstration

`start_demo.py` runs the whole service on one machine:

1. It starts the Vault stub on port 8200 and loads its pepper versions and operator entry through the Vault API.
2. It applies the database migrations, using the migration role the stub issues.
3. It loads the plan catalogue.
4. It starts the API on port 8080.
5. It creates a demo customer on the `pro` plan, with one key.

Files written, all readable by their owner only:

- `out/api_key.txt`: the customer's key, for `client/setup.py`
- `out/operator_token.txt`: the operator credential, for `quotesctl` and for the admin endpoints

Stop everything with Ctrl+C.

`python -m quotes_api.vault_seed` does step 1 on its own, for `docker-compose.yml`.
