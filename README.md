# Teresa Task: `a941271e-e3ef-42f2-b817-0d92e6e9f6d6`

This folder holds a **Teresa** benchmark task. In this task, an AI agent must investigate a real Rust codebase (`agentgateway/agentgateway`) **without editing any files or running any code**, spot a wrong theory in the bug report, and write one clear explanation of what is actually going wrong.

---

## Quick Summary

| What | Details |
| :--- | :--- |
| **Task ID** | `a941271e-e3ef-42f2-b817-0d92e6e9f6d6` |
| **Task Type (`family`)** | `issue_localization` (find where a bug starts and how it spreads) |
| **Language** | `rust` |
| **Repository** | `agentgateway/agentgateway` |
| **Pinned Commit** | `5e2e8da4731f0d8ab72406a29cc56fe9340a39f7` |
| **Real Fix (Ground Truth)** | Upstream PR `#4546` (merge commit `f51e340d831234d3852c780fd60c9e194e82be46`) |
| **Author** | Priya Kumari (`ananya20704@gmail.com`) |
| **Reference Model Score** | `13.98%` (`reward = 0.1398` on `claude-opus-5`) |
| **Difficulty Band** | **Expert** (below `25%`) |

---

## What the Task Asks (`instruction.md`)

The prompt is written like a support ticket from a build team. Their gateway has:
- Port `8443`: a `CONNECT` tunnel that terminates TLS (encrypted).
- Port `3128`: a `CONNECT` tunnel without TLS (plain).
- An `internal` HTTP listener with a dynamic backend.

### What the team sees
1. Plain `http://artifacts.build.internal/v1/ping` requests sent through port `8443` get a `200` for the `CONNECT` step, then fail with `503` because the gateway tries to connect to port `443` instead of port `80`.
2. The exact same request through port `3128` works (`200`).
3. Requests with an explicit port (`http://cache.build.internal:8080/health`) through `8443` work (`200`).
4. An uploader that sends the full URL on the request line through `8443` works (`200`).
5. An authorization rule checking `request.scheme == "http"` blocked all normal `curl` requests through `8443` with `403` (including `:8080`), while allowing `3128`.
6. Plain HTTP/2 requests (`--http2-prior-knowledge`) through `8443` succeed (`200`) but arrive at the backend as `HTTP/1.1` (through `3128` they arrive as `HTTP/2.0`, and gRPC arrives as `HTTP/2.0` on both ports).
7. The internal connection counter marks `8443`-tunnelled connections as `https` and `3128`-tunnelled connections as `http`.
8. Restarting the gateway pods does not fix anything.

### The Wrong Theory (Trap)
- **What the team thinks**: The `CONNECT` hand-off copies the outer TLS session onto the inner connection.
- **Their proposed fix**: Call `Extension::remove` on the inner connection's own attributes right after it is created.
- **A review variant**: Overwrite that entry with a blank `TLSConnectionInfo` instead.

The agent must prove why both the theory and the fixes are wrong, and find the real cause.

---

## The Real Answer (`solution/answer.md`)

1. **Where the bug actually starts**:
   - `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs` (called by `HTTPProxy::prepare_request`) sets a request's scheme to `https` whenever a `TLSConnectionInfo` record is present—even when the inner listener is plain HTTP.
   - Because the scheme becomes `https` and there is no port in the `Host` header, `target_from_request` (`crates/agentgateway/src/proxy/httpproxy.rs`) picks default port `443`. Nothing is listening on `443`, so the dynamic backend (`resolve_dynamic_backend_target`) fails with `503`.
2. **Why the team's theory and fixes fail**:
   - `Gateway::handle_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`) terminates TLS via `Socket::from_tls_with_identity` (`crates/agentgateway/src/transport/stream.rs`) and stores `TLSConnectionInfo` on the outer connection.
   - `Gateway::terminate_connect_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`) picks port `80` and creates the inner socket via `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`). This uses `Extension::wrap` to put an empty attribute layer on top of the outer attributes—it copies nothing.
   - `Extension::get` falls back to the outer layer, so the TLS record is still visible. Calling `Extension::remove` only edits the empty inner layer, so it does nothing.
   - Writing a blank `TLSConnectionInfo` also fails because the code only checks whether the record exists, not what is inside it.
   - Actually deleting the TLS record would break client-certificate identity checks in `Gateway::proxy` and `peer_principal` (`crates/agentgateway/src/http/ext_authz.rs`).
3. **Other places with the same bug (and one that gets it right)**:
   - `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`): Forces `HTTP/1.1` when `TLSConnectionInfo` is present (except for gRPC), which causes observation 6.
   - `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`): Counts the connection as `https` when `TLSConnectionInfo` is present, which causes observation 7.
   - `HTTPProxy::proxy` (`crates/agentgateway/src/proxy/httpproxy.rs`): Already checks the selected listener's protocol properly when choosing `EgressRequestProtocol`.

---

## Folder Structure

```text
a941271e-e3ef-42f2-b817-0d92e6e9f6d6/
├── task.toml                   # Task config, metadata, and container settings
├── instruction.md              # The bug ticket given to the agent
├── environment/
│   ├── Dockerfile              # Downloads, cleans, and packages the repo
│   └── sanitize.py             # Removes comments, docstrings, and tests (keeps line numbers)
├── solution/
│   └── answer.md               # Ground-truth answer and evidence from PR #4546
├── tests/
│   ├── Dockerfile              # Separate grading container with RewardKit
│   ├── test.sh                 # Runs the grading script (stops if judge keys are missing)
│   ├── test_output.py          # Automatic checks: code reads, grounding, no-edit check
│   ├── judge.toml              # AI judge rubric (23 positive checks, 13 penalties)
│   └── reward.toml             # Combines scores: 20% automatic + 80% AI judge
└── trajectories/
    └── claude-opus-5/          # Reference model run used to set difficulty
        ├── summary.json
        └── run-01/
            └── verifier/
                ├── reward.json
                └── reward-details.json
```

---

## How the Environment Prevents Cheating

- **Clean code only (`environment/Dockerfile`)**: Downloads the repo at `5e2e8da4731f0d8ab72406a29cc56fe9340a39f7`, verifies its SHA-256 hash, deletes `.github`, `examples`, `design`, `architecture`, `img`, `testdata`, `*.md` files, and tests, strips all comments/docstrings via `sanitize.py`, and replaces git history with one `base` commit.
- **No compiler & locked network**: The agent only gets `git` and `ripgrep` (no Rust compiler), runs as user `10001:10001`, and can only reach `api.anthropic.com`.
- **Separate grader**: The verifier runs in its own container so the agent can never see `tests/`, `solution/`, or judge API keys.

---

## How Scoring Works

The final score (`tests/reward.toml`) is:
$$\text{reward} = 0.2 \times \text{test\_output} + 0.8 \times \text{judge}$$

- **Automatic checks (`tests/test_output.py`, 20%)**: Worth `35` points total across 14 target functions (`normalize_uri` = 5; 8 main hops = 3 each; 5 supporting functions = 1 each) plus `1` point for accurate file/function citations (`answer_grounded`). Editing any source file subtracts `5 / 35`.
- **AI judge (`tests/judge.toml`, 80%)**: Checks 23 yes/no facts (`P = 93` points) and 13 wrong-claim penalties (`-43/93` total). Every positive check requires naming `normalize_uri` as the earliest root cause and rejecting the approved patch.

### Reference Run (`claude-opus-5/run-01`)
- **Automatic score (`test_output`)**: `0.9143`
- **Judge score (`judge`)**: `-0.0538`
- **Final reward**: `0.1398` (**13.98% pass rate → Expert band**)
- **Why it scored low**: `claude-opus-5` read almost all the right files (`0.9143`) and knew the approved patch was a no-op, but it blamed `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`) as the root cause and cleared `normalize_uri`, which failed the judge's root-cause gate.
