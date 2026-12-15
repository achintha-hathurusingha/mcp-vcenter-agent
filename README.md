# vCenter Agentic Ops Platform

**Ask your VMware vCenter questions in plain English.** A ReAct agent that inventories, inspects and diagnoses a vSphere environment with typed read-only tools, and can make a small set of changes only after a person approves them.

> **Status: v0.2, human-in-the-loop actions.** Inspection and diagnosis tools are live. Four single-VM actions (power on, power off, guest reboot, create snapshot) run only after a person approves them in the console, behind a feature flag that is off by default. Deletes, snapshot reverts, migrations and maintenance mode stay blocked.

## What it does

- **Chat with your infrastructure:** "Which VMs are powered off?", "How healthy are my datastores?", "Show me the RKE2 cluster nodes". Answers stream back token by token.
- **Grounded answers:** the agent calls real vCenter tools (pyVmomi) and answers from their output, not from the model's memory.
- **Safe by default:** the model gets read-only tools. The four action tools are offered only when a feature flag is on, and even then the model can only propose them; destructive operations are not available at all.
- **Human approval for changes:** "power off web-01" shows an approval card with the VM, its current state and the impact. Nothing happens until you click Approve. See [Approval workflow](#approval-workflow).
- **Swappable models:** Anthropic Claude, Google Gemini, or any OpenAI-compatible endpoint, selected through a provider factory.
- **Dashboard:** inventory, monitoring, chat sessions, health and settings pages. vCenter and LLM credentials are entered in the UI and stored as Kubernetes Secrets.

## Architecture

```mermaid
flowchart LR
  UI[Next.js 15 frontend<br/>shadcn/ui · SSE chat] --> API[FastAPI backend<br/>settings · inventory · credentials]
  API --> ENG[Agent engine<br/>LangGraph ReAct agent]
  ENG -->|read-only tools| API
  ENG -->|approved actions + signed token| MCP[Tool server<br/>36-tool registry]
  MCP --> API
  API --> VC[(VMware vCenter<br/>pyVmomi)]
  ENG --> LLM[LLM provider<br/>Claude · Gemini · OpenAI-compatible]
  ENG --> PG[(Postgres<br/>LangGraph checkpoints · sessions)]
  ENG --> R[(Redis<br/>tool-result cache)]
```

### Agent workflow (LangGraph)

```
START → agent ──(read-only tool calls)──→ tools ──┐
          ↑  │                                    │
          └──┼────────────────────────────────────┘
             │ (no tool calls)                         → save_session → END
             │ (write tool call)                      ↗
             └→ plan_action → approval_gate → execute_action → finish_action
                (exact VM,     (interrupt():   (mint token,    (verbatim answer,
                 preconditions) run pauses)     call tool)      ends the turn)
```

The agent is an LLM with tools bound (Gemini or OpenAI-compatible via LangChain). A router after each agent step sends any write-tool call to the approval path, never to the normal `ToolNode`, so the model cannot execute a change by itself.

Conversations are checkpointed to Postgres (`AsyncPostgresSaver`), so sessions survive pod restarts.

### Tool registry

The tool server is the single source of truth for tool names, schemas, risk levels and execution.

| Category | Examples | State |
|---|---|---|
| Inventory | `list_vms`, `get_vm_details`, `list_hosts`, `list_datastores`, `list_networks`, `list_clusters` | ✅ enabled |
| Monitoring | `get_active_alarms`, `get_recent_events`, `get_vm_stats` | ✅ enabled |
| Context helpers | `get_environment_overview`, `get_powered_off_vms`, `get_datastore_health`, `get_rke2_vms` | ✅ enabled |
| VM actions | `power_on_vm`, `power_off_vm`, `reboot_guest`, `create_snapshot` | 🟡 run after approval (flag `ENABLE_WRITE_ACTIONS`) |
| Destructive | `delete_vm`, `migrate_vm`, `clone_vm`, `revert_to_snapshot`, `delete_snapshot`, `enter_maintenance_mode` | 🔒 blocked, even with approval |

Of 36 tools, 18 read-only tools are enabled, 4 actions run after approval, and 14 are defined but blocked.

## Approval workflow

1. **Propose:** with the flag on, the model can call `power_on_vm`, `power_off_vm`, `reboot_guest` or `create_snapshot`. The router sends that call to the approval path. Arguments are validated, only one change per step is accepted, and any other tool calls in the same step are answered as skipped.
2. **Plan:** it looks the VM up, requires an exact name match, pins the VM's managed object id, and checks preconditions (already on/off, VMware Tools needed for a clean shutdown or reboot).
3. **Pause:** the `approval_gate` node calls LangGraph `interrupt()`. The run is checkpointed in Postgres and the console shows an approval card with the VM, current state, host and impact. The proposal expires after 10 minutes.
4. **Decide:** Approve or Reject sends `POST /api/v1/chat/approve`, which resumes the run with `Command(resume=...)`. A stale or mismatched approval returns 409; a new message abandons the pending one.
5. **Execute:** only after approval, the engine mints an HMAC-signed token bound to the action id, tool, exact arguments and expiry. The tool server and the backend both verify it, the backend records it in Redis so it can be used once, then runs the pyVmomi task and waits for it.
6. **Report:** `finish_action` answers the tool call and ends the turn with the result verbatim, so the LLM never paraphrases it or chains a second change. Every proposal, decision and result is written as a structured `audit_*` log line.

The backend fails closed: if the flag is off, the token is invalid, already used, or Redis is unreachable, nothing runs.

**Enable it** (both namespaces need the same key):

```bash
KEY=$(openssl rand -hex 32)
kubectl -n agentic-app patch secret agentic-app-secrets --type merge -p "{\"stringData\":{\"APPROVAL_SIGNING_KEY\":\"$KEY\"}}"
kubectl -n agentic-agents patch secret agentic-engine-secrets --type merge -p "{\"stringData\":{\"APPROVAL_SIGNING_KEY\":\"$KEY\"}}"
```

Then set `ENABLE_WRITE_ACTIONS: "true"` in both configmaps under `k8s/apps/` and let Argo CD sync.

**Known limits:** the console has no login yet, so the approver is recorded as `console-user`; anyone who can reach the console can approve. Audit records are log lines, not yet a Postgres table.

## Tests

```bash
pip install pytest pytest-asyncio fakeredis   # plus each app's requirements.txt
cd apps/engine  && pytest   # registry, token, routing, interrupt/approve/reject/expiry flow, HTTP routes
cd apps/mcp     && pytest   # write tools refuse calls without a valid token
cd apps/backend && pytest   # single use, wrong VM/action, flag off, Redis down
```

## Deployment

Runs on an on-premises **RKE2** Kubernetes cluster with a GitOps workflow:

1. Push to the deploy branch → **GitHub Actions** builds the four images (frontend, backend, engine, tool server) and pushes them to GHCR.
2. The workflow commits the new image tag back to the manifests in [`k8s/`](k8s/).
3. **Argo CD** syncs the change to the cluster.

The cluster stack includes NGINX ingress, MetalLB, cert-manager with a private CA, and a HorizontalPodAutoscaler on the agent engine.

## Repository layout

```
apps/
├── frontend/   # Next.js 15 + TypeScript + shadcn/ui + TanStack Query
├── backend/    # FastAPI: settings, vCenter inventory, credential storage
├── engine/     # LangGraph ReAct agent: graph, tools, LLM providers, approval, sessions
└── mcp/        # tool server: registry, schemas, dispatch to vCenter
k8s/            # Kubernetes manifests + Argo CD applications
docs/           # phase design notes
```

## Roadmap

- [x] Dashboard shell, settings and credential wiring
- [x] Live vCenter inventory and chat-ready context
- [x] Tool registry with risk levels; read-only tools enabled
- [x] Human-in-the-loop approval for write operations (LangGraph interrupts)
- [x] Automated tests for the approval path (84 tests across engine, tool server and backend)
- [ ] Console login, so approvals record a real user
- [ ] Audit log table in Postgres (currently structured log lines)
- [ ] Evals for tool choice and answers
- [ ] Re-enable secret redaction of tool output in the ReAct agent

## Tech

`Python 3.12` · `FastAPI` · `LangGraph` · `pyVmomi` · `Next.js 15` · `TypeScript` · `PostgreSQL` · `Redis` · `Docker` · `Kubernetes (RKE2)` · `Argo CD` · `GitHub Actions`
