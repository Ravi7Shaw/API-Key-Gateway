# Development only: replace keys every 15 seconds

This is a temporary switch for watching key replacement work end to end on your own computer. It is not part of
the service, and it is off unless you turn it on.

## Turn it on (local only)

1. Stop the service, if it is running (Ctrl+C).
2. Start it with the setting:

   ```sh
   QUOTES_DEV_ROTATION_SECONDS=15 ./start-local.sh
   ```

3. Create a company key whose label starts with `rotate-`. Keys with any other label are not touched:

   ```sh
   python3 client/quotes_cli.py admin create-key <ORG_ID> --label rotate-demo --ttl none
   ```

4. Save the key on the client side, then watch it change:

   ```sh
   python3 client/quotes_cli.py dev setup --api-key "$KEY" --website http://127.0.0.1:8080
   python3 client/quotes_cli.py dev watch --every 15
   ```

   Each line shows the key the client is using. When the server replaces the key, the line says "renewed".
   Press Ctrl+C to stop, or add `--for 120` to stop after two minutes.

What happens on the server, every 15 seconds: each active `rotate-` key is asked to be replaced, with a 15-second
overlap. Its replacement is created by the client on its next check. Replaced keys that have expired are revoked,
so the company never reaches its ten-live-key limit. The six-renewals-an-hour limit is lifted while the switch
is on.

## Turn it off (undo)

1. Stop the service (Ctrl+C).
2. Start it again without the setting:

   ```sh
   ./start-local.sh
   ```

   The rotation stops. Keys that were being rotated expire within 15 seconds, then stop working. Create new keys
   afterwards.

## Before you deploy

- Check that the setting is not in your shell: `env | grep QUOTES_DEV_ROTATION` should print nothing.
- The deploy scripts never pass this setting to AWS, and the compose files do not refer to it.
- Caution: the AWS nodes run with `QUOTES_ENV=development`, which is how the demo is set up. So the
  development-only guard does not, by itself, stop the switch on AWS. The protection there is that nothing sets it.
  A separate production-only guard is still to be added.

## Limits of this switch

- The client only renews a key when it checks. If the client is not running `dev watch` (or does not check),
  its key expires within 15 seconds and stops.
- A revoked key that expired while rotating reports `key_revoked`, not `key_expired`.
