# vCenter Agentic Ops Platform

**Ask your VMware vCenter questions in plain English.** An AI agent that inventories, inspects and diagnoses a vSphere environment through a typed tool server, with a safety layer that blocks destructive operations.

> **Status: v0.1, read-only phase.** Inspection and diagnosis tools are live. Write operations (power, snapshots, migration) are defined in the tool registry but disabled on `main`. An approval workflow is in progress on `feat/v0.2-approval-workflow`.

## What it does

- **Chat with your infrastructure:** "Which VMs are powered off?", "How healthy are my datastores?", "Show me the RKE2 cluster nodes". Answers stream back token by token.
- **Grounded answers:** the agent calls real vCenter tools (pyVmomi) and answers from their output, not from the model's memory.
- **How it answers:** keyword rules pick the tool, and the LLM writes the answer from the tool's output.
- **Safe by default:** a safety node classifies every request before any tool runs. High-risk actions (power off, delete, snapshot revert, vMotion, maintenance mode) are blocked, and the tool server itself rejects any tool that is not enabled.
- **Swappable models:** Anthropic Claude, Google Gemini, or any OpenAI-compatible endpoint, selected through a provider factory.
- **Dashboard:** inventory, monitoring, chat sessions, health and settings pages. vCenter and LLM credentials are entered in the UI and stored as Kubernetes Secrets.

## Architecture

```mermaid
flowchart LR
  UI[Next.js 15 frontend<br/>shadcn/ui · SSE chat] --> API[FastAPI backend<br/>settings · inventory · credentials]
  API --> ENG[Agent engine<br/>LangGraph workflow]
  ENG --> MCP[Tool server<br/>36-tool registry]
  MCP --> VC[(VMware vCenter<br/>pyVmomi)]
  ENG --> LLM[LLM provider<br/>Claude · Gemini · OpenAI-compatible]
  ENG --> PG[(Postgres<br/>LangGraph checkpoints · sessions)]
  ENG --> R[(Redis<br/>tool-result cache)]
```

### Agent workflow (LangGraph)

```
load_session → classify_request → safety_check → select_tools → execute_tools
                     │ blocked          │ blocked                      │
                     └──────────────────┴──────→ prepare_llm_context ←─┘
                                                        ↓
                                              generate_llm_answer → save_session
```

Conversations are checkpointed to Postgres (`AsyncPostgresSaver`), so sessions survive pod restarts.

### Tool registry

The tool server is the single source of truth for tool names, schemas, risk levels and execution.

| Category | Examples | State |
|---|---|---|
| Inventory | `list_vms`, `get_vm_details`, `list_hosts`, `list_datastores`, `list_networks`, `list_clusters` | ✅ enabled |
| Monitoring | `get_active_alarms`, `get_recent_events`, `get_vm_stats` | ✅ enabled |
| Context helpers | `get_environment_overview`, `get_powered_off_vms`, `get_datastore_health`, `get_rke2_vms` | ✅ enabled |
| VM management | `power_on_vm`, `power_off_vm`, `clone_vm`, `migrate_vm`, `delete_vm` | 🔒 approval required |
| Snapshots / hosts | `create_snapshot`, `revert_to_snapshot`, `enter_maintenance_mode` | 🔒 approval required |

Of 36 tools, 18 read-only tools are enabled and 18 are defined but disabled.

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
├── engine/     # LangGraph agent: workflow, LLM providers, safety, sessions
└── mcp/        # tool server: registry, schemas, dispatch to vCenter
k8s/            # Kubernetes manifests + Argo CD applications
docs/           # phase design notes
```

## Roadmap

- [x] Dashboard shell, settings and credential wiring
- [x] Live vCenter inventory and chat-ready context
- [x] Tool registry with risk levels; read-only tools enabled
- [ ] Human-in-the-loop approval for write operations (LangGraph interrupts)
- [ ] Automated tests and evals
- [ ] Audit log of every tool call

## Tech

`Python 3.12` · `FastAPI` · `LangGraph` · `pyVmomi` · `Next.js 15` · `TypeScript` · `PostgreSQL` · `Redis` · `Docker` · `Kubernetes (RKE2)` · `Argo CD` · `GitHub Actions`
