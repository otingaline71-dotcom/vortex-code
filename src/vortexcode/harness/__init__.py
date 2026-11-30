"""DeepSeek-style Execution Harness, Isolation, Verification, and Telemetry for VortexCode."""

from vortexcode.harness.inheritance import (
    CodeInheritanceEngine,
    CodeInheritancePlugin,
    InheritanceResult,
)
from vortexcode.harness.isolation import (
    IsolatedWorkspace,
    apply_unified_diff,
    check_command_sink_safety,
)
from vortexcode.harness.telemetry import HarnessTraceHook, HarnessTracer, TraceEvent
from vortexcode.harness.verifier import (
    CheckResult,
    ExecutionHarness,
    ExecutionHarnessPlugin,
    VerificationReport,
)

__all__ = [
    "CheckResult",
    "CodeInheritanceEngine",
    "CodeInheritancePlugin",
    "ExecutionHarness",
    "ExecutionHarnessPlugin",
    "HarnessTraceHook",
    "HarnessTracer",
    "InheritanceResult",
    "IsolatedWorkspace",
    "TraceEvent",
    "VerificationReport",
    "apply_unified_diff",
    "check_command_sink_safety",
]
