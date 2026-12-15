"""Offline unit tests for radpareto-engine MedGemma 2 TG-233 compiler, NCRP 168 narrator, and MCP host."""

from __future__ import annotations

import json
from typing import Any

from radpareto_engine.medgemma_adapter import (
    OllamaMedGemmaClient,
    compile_indication_to_tg233_task_with_medgemma,
    draft_fluoro_sentinel_followup_with_medgemma,
    optimize_order_with_deterministic_engine,
    run_medgemma_mcp_session,
)


def test_tg233_indication_compiler_feeds_deterministic_inverse_solver() -> None:
    order = "Arterial-phase liver CT: rule out 3 mm hypervascular HCC in cirrhotic liver, BMI 35."

    def fake_compile(_m: Any, _t: Any) -> dict[str, Any]:
        return {
            "message": {
                "content": json.dumps(
                    {
                        "task_name": "3mm_hypervascular_hcc",
                        "diameter_mm": 3.0,
                        "contrast_hu": 90.0,
                        "material_type": "iodine",
                        "d_w_cm": 36.0,
                        "anatomy": "abdomen_pelvis",
                        "d_prime_target": 4.0,
                        "preferred_kvp": 100.0,
                        "rationale": "Arterial HCC enhances with iodine; BMI 35 maps to ~36 cm Dw.",
                    }
                )
            }
        }

    compiled = compile_indication_to_tg233_task_with_medgemma(
        order, client=OllamaMedGemmaClient(chat_fn=fake_compile)
    )
    assert compiled.task.material_type == "iodine"
    assert compiled.task.diameter_mm == 3.0
    assert compiled.d_w_cm == 36.0

    opt = optimize_order_with_deterministic_engine(compiled)
    assert opt["min_ctdi_vol_mgy"] > 0.0
    assert opt["achieved_d_prime"] >= 3.9


def test_fluoro_sentinel_narrator_enforces_deterministic_ncrp168_and_tjc_tiers() -> None:
    def fake_draft(_m: Any, _t: Any) -> dict[str, Any]:
        return {
            "message": {
                "content": "Peak skin dose reached 16.20 Gy at right posterior thorax (TJC_SENTINEL_EVENT)."
            }
        }

    res = draft_fluoro_sentinel_followup_with_medgemma(
        16.20,
        "Complex CTO PCI",
        client=OllamaMedGemmaClient(chat_fn=fake_draft),
    )
    assert res.regulatory_tier == "TJC_SENTINEL_EVENT"
    assert res.exact_dose_grounded is True
    assert len(res.mandatory_actions) == 3


def test_medgemma_mcp_session_dispatches_radpareto_tool() -> None:
    calls = {"n": 0}

    def fake_mcp(_m: Any, tools: Any) -> dict[str, Any]:
        assert tools and len(tools) == 10
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "radpareto_compute_ssde_and_psd",
                                "arguments": {
                                    "ctdi_vol_mgy": 12.0,
                                    "d_w_cm": 32.0,
                                    "anatomy": "abdomen_pelvis",
                                },
                            }
                        }
                    ],
                }
            }
        return {"message": {"role": "assistant", "content": "SSDE computed cleanly."}}

    trace = run_medgemma_mcp_session(
        "Compute CT SSDE for CTDIvol 12 mGy and Dw 32 cm abdomen.",
        client=OllamaMedGemmaClient(chat_fn=fake_mcp),
    )
    assert len(trace.tool_calls) == 1
    assert trace.tool_calls[0]["tool"] == "radpareto_compute_ssde_and_psd"
    assert trace.tool_calls[0]["is_error"] is False
