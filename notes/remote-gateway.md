# Remote members over HTTPS and gRPC

Central AEM and the standalone remote adapter run independently. The adapter makes both outbound connections. It starts with the team's configured HTTPS address, gets the gRPC port from discovery and opens a persistent bidirectional stream to the same host. The remote machine needs no inbound listener or copy of the team database.

The team gateway listens on two TLS ports. HTTPS handles discovery, registration and administration. The [gRPC service](../gateway/adapter.proto) carries the same AEM messages as SSH, including status updates, requests, actions and acknowledgements. For each authenticated stream the gateway runs `aem remote-serve` with the connector name bound to the credential.

```
connector machine                                     team machine
aem remote-register HOME  -- HTTPS ->                 aem remote-gateway CONFIG
aem remote-connect HOME   -- gRPC over TLS ->         aem remote-serve box
```

Nothing listens unless you start `aem remote-gateway`. Try it on loopback with a test team first. Team settings and member bindings are the same as in [Remote members](remote-members.md).

## Install

The gRPC connection needs `grpcio` and `protobuf` on both machines. In each checkout, create a virtual environment if needed, install the packages and activate the environment before running `./aem`.

```
uv venv .venv
uv pip install -r requirements-grpc.txt
source .venv/bin/activate
```

## Team machine

1. Add the connector under `remotes` in the team settings, as for SSH.
2. Get a TLS certificate and key for the name that connectors use. Give the key file mode `0600`. Make an admin file with the same mode containing one random string of at least 32 characters. You can generate it with `openssl rand -hex 32` in a private directory.
3. Write the server settings. Give an explicit listen address and absolute paths. `state` is made by the gateway and holds only digests of tokens and invites. The gateway locks a `.lock` file beside it, so one state file serves one gateway.

```json
{"listen": "127.0.0.1:8443", "grpc_port": 8444, "team": "/home/sample/team",
 "cert": "/home/sample/gateway/cert.pem", "key": "/home/sample/gateway/key.pem",
 "admin": "/home/sample/gateway/admin.token", "state": "/home/sample/gateway/credentials.json"}
```

4. Run `aem remote-gateway CONFIG` in the foreground. The example listens only on loopback. For another machine, choose a reachable interface and use the hostname covered by the certificate in the adapter settings. Omitting `grpc_port` runs HTTPS administration alone without the gRPC packages.

## Invite and register

Admin calls carry `Authorization: Bearer <admin string>`. Keep that string out of command lines and shell history, for example with a private curl config file (`curl -K FILE`).

| Call | Result |
| --- | --- |
| `GET /v1/discovery` | Public protocol version, registration path, RPC method and gRPC port |
| `GET /v1/adapters` | Admin view of configured, invited, registered and connected adapters |
| `POST /v1/adapters/box/invite` | A single-use `invite` valid for 15 minutes |
| `POST /v1/register` | Exchanges the invite bearer and matching team and connector names for a scoped token |
| `POST /v1/adapters/box/revoke` | Ends access, pending invites and the live stream |

On the adapter machine, make a private folder (mode `0700`) with `members.json`, as for SSH. Transfer the invitation over a trusted channel into `grpc.invite` (mode `0600`). Put the HTTPS address, CA file, team's `project` and connector name in `grpc.json`.

```json
{"url": "https://central.example:8443", "ca": "/home/sample/box/ca.pem", "team": "example", "connector": "box"}
```

Then run `aem remote-register HOME_FOLDER` once. It reads the gRPC port from the gateway, checks the certificate and host name, and writes `grpc.token` (mode `0600`). It follows no redirect, uses no proxy and has no insecure option.

## Run

The gateway runs on the AEM host. On the client, `aem remote-connect HOME_FOLDER` connects to the gateway and opens the [adapter dashboard](remote-members.md#the-adapter-dashboard). Add `--launch` to [start the assistants](remote-members.md#let-the-connector-start-the-assistants) first. Press `q` or Ctrl-C to exit the adapter and leave the members running.

Use `--headless` to skip the dashboard. Redirecting input or output also selects headless mode. You can open a separate read-only viewer with `aem remote-dash HOME_FOLDER`.

| What happens | What the connector does |
| --- | --- |
| The connection is lost, or the gateway restarts | connects again with the same token and journal, with the same waits as ssh |
| Wrong certificate, refused token or bad settings | stops, because a person must look |
| The connector is revoked | its stream ends and later attempts are refused |

It never registers again by itself.

## Revoke and rotate

- **Revoke** the credential before removing or reusing a connector name. Removing a binding alone leaves the grant on disk. If the gateway reports a failed save, retry the revocation before restarting it.
- **Rotate** the credential by getting a new invite and running `aem remote-register` again. The new token replaces the old one and ends the old stream. Restart the connector to use the new token.
- A revoked connector needs a new invite.

## Using SSH alongside gRPC

One team can serve SSH and gRPC adapters together. Each connector folder must contain exactly one transport file. Use `grpc.json` for the gateway or `ssh.json` for SSH. Embedded adapters and `aem remote` pipe connections still work as before. Manage SSH keys and gateway tokens independently.

## Limitations

- Loopback on one machine is the only tested setup. No public or multi-machine deployment has been tested.
- No plaintext, no proxy and no redirect, so a TLS-terminating proxy in front is not supported.
- There is one admin string with full control. There are no roles and no audit log of admin calls.
- You manage certificates yourself. AEM does not issue or renew them.
- A token gives access to all members bound to its connector.
- A connector has one live stream. A second connection is refused and retries until the first one ends.
- A message including its JSON encoding must fit in 256 KiB.

## Test

The tests use a temporary team, a temporary loopback certificate and a simulated member. They need `openssl`. Without `grpcio` and `protobuf` the connection tests are skipped.

```
cd tests && timeout 180 python -m unittest test_gateway_integration
```
