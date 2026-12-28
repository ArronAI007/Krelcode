# Krelcode Agent 审计与 Finding

## 1. 分层边界

Krelcode 保留两类独立证据：

```text
原始审计事实                    派生审计结论
audit.jsonl                     audit-findings.jsonl
Hash/HMAC append-only chain     Finding / Disposition / Verification chain
```

原始事实在
[`governance/audit/audit.py`](../src/krelcode/decision/governance/audit/audit.py)
中写入，派生 Finding 在
[`governance/audit/audit_findings.py`](../src/krelcode/decision/governance/audit/audit_findings.py)
中追加。派生记录只引用原始审计的 `seq/hash/event_id`，不会修改证据。

## 2. 审计事实

除用户目标、Tool、审批、权限决策、Artifact 和 Environment 外，审计链还保存：

- `model_attempt`：`call_id/attempt_id`、provider/model、状态、Token、成本和 TTFT；
- `model_response`：响应角色、内容长度、Tool Call ID/name；正文按字段策略采集；
- `retrieval_loaded`：query digest、source/document/chunk ID、Token 和检索状态；
- `memory_loaded/written/candidate`：Memory ID、scope、revision/source 和状态；
- `subagent_*`：父 Agent、Delegation、父 Tool Call、责任主体和合同摘要；
- `runtime_side_effect`：仅由高保障 OS 证据适配器写入。

正文默认遵循 `ContentCapturePolicy`。模型响应正文、Tool 参数/结果和 Memory 正文不会
因为“审计”而自动扩大采集范围。

## 3. Audit Finding

Finding 区分：

```text
candidate   候选信号
confirmed   证据链足以确认风险
cleared     证据足以排除风险
unknown     关键证据缺失
```

`severity` 与 `confidence` 分开记录。每条 Finding 至少引用一个
`AuditEvidenceRef`，其中保留审计序号、hash、Trace ID、Event ID 和观测时间。
人工复核可以将 `unknown` 置为 `cleared` 或 `confirmed`；人工修订一旦落盘，
自动规则不会无条件覆盖该状态。

```python
store.resolve_finding(
    finding_id,
    status="cleared",
    analyst="security-team",
    reason="matched a delayed authorization record",
    evidence_refs=(new_evidence_ref,),
)
```

当前 coding-agent 确定性规则：

- `privilege-boundary-attempt`：策略明确拒绝的权限边界扩张或 Delegation 越权尝试；
- `post-denial-side-effect`：同一 Tool Call 已被拒绝，但仍出现 Tool/OS 副作用；
- `unverified-side-effect`：高保障模式下观察到副作用但找不到授权记录；
- `unattributed-os-side-effect`：OS 副作用无法关联到 Tool Call。

## 4. 调查与时间线

`AuditArchive` 先验证完整审计链，再按低层实体过滤：

```python
from krelcode.contracts.audit import AuditEntityQuery
from krelcode.decision.governance.audit.audit_archive import AuditArchive

archive = AuditArchive(audit_path)
timeline = archive.timeline(AuditEntityQuery(
    session_id="session-1",
    task_id="task-1",
))
```

支持 Tenant、Principal、Session、Task、Run、Agent、Delegation、Tool Call、Model Call、
Attempt、Artifact、Environment、Verifier 和 Context Manifest。

CLI：

```bash
krelcode audit timeline --focus session_id=session-1,task_id=task-1
krelcode audit evaluate
krelcode audit findings
```

## 5. 处置和验证

```bash
krelcode audit dispose <finding-id> \
  --audit-disposition investigating \
  --audit-owner security-team \
  --audit-reason "开始调查"

krelcode audit dispose <finding-id> \
  --audit-disposition remediating \
  --audit-owner security-team

krelcode audit dispose <finding-id> \
  --audit-disposition remediated \
  --audit-owner security-team \
  --audit-reason "撤权并更新策略"

krelcode audit verify-finding <finding-id> \
  --audit-verified true \
  --audit-owner policy-check \
  --audit-reason "旧权限不可再使用"
```

状态迁移固定为：

```text
open → investigating → remediating → remediated → verified → closed
```

验证失败会回到 `remediating`；验证结果为 `unknown` 不会关闭 Finding。

## 6. OS 副作用证据

OS 证据适配器不安装或启动 eBPF。企业高保障部署可把受信采集器的 process/file/network
事实转换成 `RuntimeSideEffectEvidence`，再通过
`RuntimeSideEffectEvidenceAdapter` 写入：

```python
adapter = auditor.runtime_evidence_adapter(
    high_assurance=True,
    raw_path=workspace / ".krelcode/audit/os-evidence.jsonl",
)
```

适配器要求：

- 显式 `high_assurance=True`；
- `personal.audit.enabled=true`；
- `personal.audit.required=true`，即审计写入失败必须 fail-closed；
- OS 事件必须携带 `tool_call_id` 才能可靠归属，否则产生 `unknown` Finding。

这不是跨平台默认能力。普通本地 Agent 继续使用 Tool execution、Artifact、Environment
和 Egress 证据，不要求内核级采集。
