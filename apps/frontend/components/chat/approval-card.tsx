"use client"

import { useEffect, useState } from "react"
import { ShieldAlert } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { cn } from "@/lib/utils"
import type { ActionProposal, ApprovalDecision } from "@/lib/chat-events"

interface ApprovalCardProps {
  proposal: ActionProposal
  decision?: ApprovalDecision
  disabled: boolean
  onDecide: (decision: ApprovalDecision) => void
}

/** Shows a proposed vCenter change and lets the person approve or reject it. */
export function ApprovalCard({ proposal, decision, disabled, onDecide }: ApprovalCardProps) {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    if (decision) return
    const t = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(t)
  }, [decision])

  const secondsLeft = Math.max(0, Math.floor(proposal.expires_at - now))
  const expired = secondsLeft === 0
  const mode = proposal.args.mode === "hard" ? "hard power off" : null
  const snapshot = typeof proposal.args.snapshot_name === "string" ? proposal.args.snapshot_name : null

  return (
    <Card className="border-amber-500/30 bg-amber-500/5 px-3 py-2.5 text-xs space-y-2">
      <div className="flex items-center gap-1.5">
        <ShieldAlert className="h-3.5 w-3.5 text-amber-400" />
        <span className="font-medium text-amber-300">Approval needed: {proposal.label}</span>
        <Badge variant="outline" className="ml-auto text-[9px]">{proposal.risk.replace("_", " ")}</Badge>
      </div>
      <div className="grid grid-cols-[72px_1fr] gap-x-2 gap-y-0.5 text-[11px]">
        <span className="text-muted-foreground">VM</span>
        <span className="font-mono-code">{proposal.target.name}</span>
        <span className="text-muted-foreground">Now</span>
        <span>{proposal.target.power_state ?? "unknown"}</span>
        <span className="text-muted-foreground">Host</span>
        <span>{proposal.target.host ?? "unknown"}</span>
        {mode && (<><span className="text-muted-foreground">Mode</span><span className="text-red-400">{mode}</span></>)}
        {snapshot && (<><span className="text-muted-foreground">Snapshot</span><span className="font-mono-code">{snapshot}</span></>)}
      </div>
      <p className="text-muted-foreground">{proposal.impact}</p>

      {decision ? (
        <p className={cn("text-[11px] font-medium", decision === "approve" ? "text-emerald-400" : "text-muted-foreground")}>
          {decision === "approve" ? "You approved this action." : "You rejected this action. Nothing was changed."}
        </p>
      ) : expired ? (
        <p className="text-[11px] text-muted-foreground">This request expired. Ask again to get a new approval.</p>
      ) : (
        <div className="flex items-center gap-2">
          <Button size="sm" className="h-7 text-[11px]" disabled={disabled} onClick={() => onDecide("approve")}>
            Approve
          </Button>
          <Button size="sm" variant="outline" className="h-7 text-[11px]" disabled={disabled} onClick={() => onDecide("reject")}>
            Reject
          </Button>
          <span className="ml-auto text-[10px] text-muted-foreground">
            expires in {Math.floor(secondsLeft / 60)}:{String(secondsLeft % 60).padStart(2, "0")}
          </span>
        </div>
      )}
    </Card>
  )
}
