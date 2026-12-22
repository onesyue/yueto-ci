# YueBoard candidate facts and reviewed policy

A YueBoard commit identifies its contract revision. The highest numbered SQL
migration in that commit's `internal/platform/db/migrations` directory
identifies its migration head. YueBoard's `db.SchemaFloorVersion()` computes
the floor from the highest irreversible migration. Its command-line reader
is `cmd/schemafloor`. These facts belong to the selected Board commit.

The build planner also resolves the previously promoted Board revision. That
revision supplies the comparison baseline for Board promotion. Central contract
checks enforce a monotonic schema floor (`candidate_floor >= schema_floor`) so
compatible Board migrations do not require a lockstep `yueto-ci` pin bump.

## Reviewed fields in native-node-contract.json

| Field | Decision recorded |
| --- | --- |
| `version` | Identifies the central contract format and revision reported by the validator. |
| `schema_floor` | Records the monotonic minimum Board schema floor (`schema_floor >= baseline`, validated as `candidate_floor >= schema_floor`). The retired `yueboard_contract_pin` field is removed. |
| `layout.node-1`, `layout.node-2` | Define the two approved native node profiles. Each profile's `inventory_type`, `kernel` and `artifact` select the inventory classification, implementation and installed executable. |
| `control.credential_file` | Sets the control credential's mount path. |
| `control.deployment_probe_rpc`, `control.machine_status_rpc` | Select the RPCs used for the deployment probe and machine status reports, respectively. |
| `control.static_node_rpcs`, `control.retired_rpcs` | Record the RPCs that nodes must support and those removed from the interface. |
| `presence.required_capabilities`, `presence.release_a_rollout_capabilities` | Select the capabilities required for presence and those needed to prove rollout readiness. |
| `presence.report_rpc`, `presence.rollout_proof_endpoint` | Identify the device-presence report RPC and the endpoint that supplies rollout evidence. |
| `presence.process_lease_seconds`, `presence.rollout_order` | Set the process lease duration and the required deployment order for producers and consumers. |
| `device_identity.count_basis`, `device_identity.count_equation` | Define which observations identify devices and how they determine the online count. |
| `device_identity.legacy_shared_online_max`, `device_identity.diagnostic_only` | Specify the shared online allowance and the metadata reserved for diagnostics. |
| `device_identity.devices_endpoint`, `device_identity.overview_endpoint`, `device_identity.reset_endpoint`, `device_identity.reset_identity_field` | Define the device list, account overview and reset routes, plus the field identifying affected users. |
| `device_identity.account_subscription_api`, `device_identity.account_subscription_prefix`, `device_identity.third_party_import` | Specify the account subscription API, public URL prefix and subscription source for third-party clients. |
| `device_identity.portal_installation_authority`, `device_identity.synthetic_install_identity` | Record retirement of portal installation authority and synthetic installation identities. |
| `device_identity.presence_sources` | Select the approved sources of presence observations. |

## YueTo contract (YTC) sections, version 9 (2026-12-16; v8 2026-12-10)

| Field | Decision recorded |
| --- | --- |
| `trust_plane.keys`, `trust_plane.planes` | Every Ed25519 public key a product trusts, grouped into separate planes (roster, client-config, update-manifest). A key belongs to one plane only, so a compromise in one plane cannot sign for another. |
| `trust_plane.documents` | Each signed document kind: signer product, plane, current signing key, canonical form, serving path and verifying products. A signer may only use a key every verifier already trusts; rotation ships the next key to verifier rings before the signer switches, so no release is lockstep. `known-fields` documents are frozen; new data goes in a new `full-object` document. |
| `transport_policy` | Node inbound protocols per build profile, the forbidden transports (XHTTP, AnyTLS, TUIC, which stay forbidden) and `protocol_choice: user` (a manual protocol choice stays available to the user). |
| `compat` | YueLink serving floor 1.3.106, no forced update, third-party import stays the account subscription, and capability negotiation where an absent capability means today's behaviour. |
| `capabilities` (v8) | One registry of negotiated capability tokens, each with its producer and consumers. The client advertises tokens in `X-YueLink-Capabilities`; the producer answers with the signed `capabilities` document (client-config plane, full-object) naming what it serves and accepts. A product may serve or advertise only registered tokens; a product without negotiation code passes, and no request, 404, 503 or an unverifiable answer means today's behaviour. |
| `capabilities.registry.device-proof-v1` (v8, additive) | Per-device tokens: YueBoard mints a client-config-key signed `yueto-device-token` (POST /api/v1/client/device-token) binding a YueLink device key to a hash of the subscription token, and classifies device proofs on subscription fetches observe-only. YueLink sends proofs only when the signed capability answer accepts the token; third-party and older clients are byte-identical. |
| `transport_policy.auto_select_group` (v9, additive) | Owner 2026-12-16 17:01 SGT: 「悦·自动选择」 keeps HY2 and VLESS-Reality mixed in one latency url-test group (`type: url-test`, `selection: latency`, `transports: [hy2, reality]`, `mixed_protocols: true`), which is mainstream practice and live from yueboard 488da371 (2026-12-14). This supersedes the 2026-11-04 rule that clients never auto-pick between VLESS and HY2. `protocol_choice` stays `user`, so the v8 record is unchanged apart from the added field and older validators and clients keep validating. From v9 the check requires this group and refuses a reality-only or non-latency auto group. |
| `device_proof` (v9, additive) | `device-proof-v1` stays `observe-only`, and observe-only is the intended final state: enforcing it would change device-limit behaviour. Board classifies and counts proofs only; a request without proof headers, or with a bad proof, is delivered byte-identically. Enforcement would be a separate owner decision. |

Version history: v7 trust plane, transport policy and compat; v8 capability registry; v9 mixed latency auto group and the device-proof observe-only record. Every bump so far is additive: existing fields keep their meaning and new fields are optional for older readers.

Each product's validation checks only its own side (`scripts/native_node_contract/trust.py`), so a mismatch fails the product that drifted and no other.
