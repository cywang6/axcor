# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""工作区作用域树：私有仓、作用域记录（内存记录与落表存储）、写入闸门与三阶段操作日志。"""

from workflow_controller.core.workspace.actions import (
    AbandonScope,
    IntegrateScope,
    IntegrationLineRetracted,
    PrepareScopeWorkspace,
    ScopeAbandoned,
    ScopeIntegrated,
    ScopeIntegrationRejected,
    ScopeWorkspacePrepared,
    ScopeWorkspaceSpec,
)
from workflow_controller.core.workspace.claims import (
    WORKSPACE_CLAIM_REJECTED_EVENT,
    ClaimRejectedError,
    ClaimsRegistry,
    claims_overlap,
)
from workflow_controller.core.workspace.gate import (
    DEFAULT_BACKGROUND_DRAIN_TIMEOUT_S,
    GateState,
    QuiesceOutcome,
    ScopeGate,
    ScopeGateError,
)
from workflow_controller.core.workspace.integration import (
    MERGE_TREE_MIN_GIT_VERSION,
    ConflictPolicy,
    IntegrationConflict,
    IntegrationCoordinator,
    IntegrationCoordinatorError,
    IntegrationSuccess,
    WorkspaceTarget,
)
from workflow_controller.core.workspace.manager import (
    ScopeQuiesceFailedError,
    WorkspaceManager,
    WorkspaceManagerError,
)
from workflow_controller.core.workspace.manifest import (
    DEFAULT_WRITER_LOCAL_PATHSPECS,
    CheckpointKind,
    InheritBinding,
    InheritDeclaration,
    IntegrationPolicy,
    PathPolicy,
    RebuildScript,
    RollbackPolicy,
    WorkspaceManifest,
    WorkspaceManifestError,
)
from workflow_controller.core.workspace.oplog import (
    OPLOG_FILENAME,
    CommitFacts,
    OperationPhase,
    OplogError,
    RecoveryAction,
    RecoveryDecision,
    SagaOperation,
    SagaOplog,
    operation_marker,
)
from workflow_controller.core.workspace.repository import (
    INNER_GIT_RESERVED_PATH,
    ROOT_INTEGRATION_REF,
    ROOT_SEED_REF,
    RootRefs,
    ScopeWorkspace,
    WorkspaceRepository,
    WorkspaceRepositoryError,
)
from workflow_controller.core.workspace.scope_ledger import ScopeLedgerStore
from workflow_controller.core.workspace.scope_tree import (
    INITIAL_EPOCH,
    AbandonedScope,
    ScopeGateState,
    ScopeKind,
    ScopeRecord,
    ScopeState,
    ScopeTree,
    ScopeTreeError,
)

__all__ = [
    "DEFAULT_BACKGROUND_DRAIN_TIMEOUT_S",
    "DEFAULT_WRITER_LOCAL_PATHSPECS",
    "INITIAL_EPOCH",
    "INNER_GIT_RESERVED_PATH",
    "MERGE_TREE_MIN_GIT_VERSION",
    "OPLOG_FILENAME",
    "ROOT_INTEGRATION_REF",
    "ROOT_SEED_REF",
    "WORKSPACE_CLAIM_REJECTED_EVENT",
    "AbandonScope",
    "AbandonedScope",
    "CheckpointKind",
    "ClaimRejectedError",
    "ClaimsRegistry",
    "CommitFacts",
    "ConflictPolicy",
    "GateState",
    "InheritBinding",
    "InheritDeclaration",
    "IntegrateScope",
    "IntegrationConflict",
    "IntegrationCoordinator",
    "IntegrationCoordinatorError",
    "IntegrationLineRetracted",
    "IntegrationPolicy",
    "IntegrationSuccess",
    "OperationPhase",
    "OplogError",
    "PathPolicy",
    "PrepareScopeWorkspace",
    "QuiesceOutcome",
    "RebuildScript",
    "RecoveryAction",
    "RecoveryDecision",
    "RollbackPolicy",
    "RootRefs",
    "SagaOperation",
    "SagaOplog",
    "ScopeAbandoned",
    "ScopeGate",
    "ScopeGateError",
    "ScopeGateState",
    "ScopeIntegrated",
    "ScopeIntegrationRejected",
    "ScopeKind",
    "ScopeLedgerStore",
    "ScopeQuiesceFailedError",
    "ScopeRecord",
    "ScopeState",
    "ScopeTree",
    "ScopeTreeError",
    "ScopeWorkspace",
    "ScopeWorkspacePrepared",
    "ScopeWorkspaceSpec",
    "WorkspaceManager",
    "WorkspaceManagerError",
    "WorkspaceManifest",
    "WorkspaceManifestError",
    "WorkspaceRepository",
    "WorkspaceRepositoryError",
    "WorkspaceTarget",
    "claims_overlap",
    "operation_marker",
    "pathspec_matches",
]
