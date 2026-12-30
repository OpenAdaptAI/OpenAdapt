"""Top-level command registration for ``openadapt-flow``.

One module per capability group, matching docs/commands/<group>/.
``REGISTRATION_ORDER`` keeps the order ``build_parser`` registered the
commands in before they moved here: the order shows in usage and error
text and in the task views, and ``handoff list`` must follow ``handoff``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from types import ModuleType

from openadapt_flow.cli import (
    check_and_admit,
    give_agents_the_program,
    guard_an_agent_you_already_run,
    judge_any_executor,
    proof,
    record_and_build,
    repair_and_learn,
    run_and_answer,
    run_on_premises,
    share_with_cloud,
    try_and_measure,
)

REGISTRATION_ORDER: tuple[
    Callable[[argparse._SubParsersAction[argparse.ArgumentParser], ModuleType], None],
    ...,
] = (
    run_and_answer.register_exceptions,
    try_and_measure.register_demo,
    record_and_build.register_confirm_surfaces,
    record_and_build.register_browser_accessibility,
    record_and_build.register_record,
    record_and_build.register_demo_record,
    try_and_measure.register_tutorial,
    record_and_build.register_compile,
    record_and_build.register_induce,
    record_and_build.register_narration,
    record_and_build.register_for_each,
    record_and_build.register_compose,
    record_and_build.register_process,
    record_and_build.register_variants,
    give_agents_the_program.register_wrap_dispatch,
    record_and_build.register_route,
    run_and_answer.register_replay,
    run_and_answer.register_run,
    proof.register_attach_seal,
    proof.register_local_seal,
    proof.register_redact_report,
    run_on_premises.register_no_outbound,
    run_on_premises.register_at_rest,
    run_on_premises.register_service,
    judge_any_executor.register_verify_run,
    run_and_answer.register_resume,
    run_and_answer.register_approve,
    run_and_answer.register_item_approval,
    check_and_admit.register_approver_grant,
    check_and_admit.register_teach_authorization,
    try_and_measure.register_bench,
    try_and_measure.register_benchmark,
    try_and_measure.register_silent_saves,
    record_and_build.register_pull,
    record_and_build.register_skill,
    record_and_build.register_intake,
    run_and_answer.register_triage,
    check_and_admit.register_lint,
    check_and_admit.register_scaffold_verifier,
    run_and_answer.register_explain,
    record_and_build.register_visualize,
    record_and_build.register_sections,
    proof.register_encrypt,
    proof.register_countersign,
    check_and_admit.register_known_ids,
    check_and_admit.register_bind_record_checks,
    check_and_admit.register_certify,
    check_and_admit.register_qualify,
    check_and_admit.register_propose_qualification,
    record_and_build.register_disambiguate,
    give_agents_the_program.register_emit_skill,
    give_agents_the_program.register_emit_mcp,
    repair_and_learn.register_teach,
    repair_and_learn.register_teach_branch,
    repair_and_learn.register_repair,
    share_with_cloud.register_connect,
    share_with_cloud.register_login,
    share_with_cloud.register_sanitize,
    share_with_cloud.register_review_sanitized,
    share_with_cloud.register_materialize_approved,
    share_with_cloud.register_approve_sanitized,
    share_with_cloud.register_validate_hosted,
    share_with_cloud.register_push,
    share_with_cloud.register_report_break,
    share_with_cloud.register_report_run,
    run_and_answer.register_console,
    give_agents_the_program.register_serve_execute,
    judge_any_executor.register_serve_reward,
    run_and_answer.register_business_decisions,
    share_with_cloud.register_connector,
    check_and_admit.register_admit,
    check_and_admit.register_check,
    check_and_admit.register_api,
    run_and_answer.register_deferred,
    proof.register_ledger,
    repair_and_learn.register_undo,
    repair_and_learn.register_rollback,
    guard_an_agent_you_already_run.register_shadow,
    guard_an_agent_you_already_run.register_gate,
    guard_an_agent_you_already_run.register_readiness,
    check_and_admit.register_onboard,
    proof.register_receipt,
    guard_an_agent_you_already_run.register_learn,
    judge_any_executor.register_reconcile,
    judge_any_executor.register_expected_reconcile,
    repair_and_learn.register_cleanup,
    check_and_admit.register_jit,
    record_and_build.register_compile_agent,
    guard_an_agent_you_already_run.register_guard,
    guard_an_agent_you_already_run.register_flight,
    guard_an_agent_you_already_run.register_hooks,
    guard_an_agent_you_already_run.register_plan,
    guard_an_agent_you_already_run.register_proxy,
    repair_and_learn.register_fleet,
    give_agents_the_program.register_handoff_list,
)


def register_commands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Add every top-level command to ``sub``, in today's order."""
    for register in REGISTRATION_ORDER:
        register(sub, main)
