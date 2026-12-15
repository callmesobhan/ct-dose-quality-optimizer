# ruff: noqa: E501
"""Live A/B quantitative gain audit for radpareto-engine: Default Protocol vs MedGemma 2.

Evaluates:
  1. 6 diverse clinical radiology CT orders (hypervascular HCC iodine, hypodense liver met, renal
     stone calcium_bone, pulmonary nodule air_lung, pediatric thin BMI 18, bariatric obese BMI 38)
     compiled into typed AAPM TG-233 tasks + habitus Dw and solved by `invert_min_dose_for_dprime`.
  2. 2 NCRP 168 / Joint Commission sentinel-event fluoroscopy PSD narratives verifying exact numeric
     grounding (`6.40 Gy` SRDL and `16.20 Gy` TJC Sentinel).
  3. Live 10-tool native MCP invocation (`radpareto_compute_ssde_and_psd`).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from radpareto_engine.medgemma_adapter import (
    OllamaMedGemmaClient,
    compile_indication_to_tg233_task_with_medgemma,
    draft_fluoro_sentinel_followup_with_medgemma,
    optimize_order_with_deterministic_engine,
    run_medgemma_mcp_session,
)

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="medgemma2")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434")
    ap.add_argument("--out", default="results/medgemma_gain_audit.json")
    args = ap.parse_args()

    client = OllamaMedGemmaClient(model=args.model, base_url=args.base_url)
    t0 = time.perf_counter()

    # Baseline fixed default protocol: soft_tissue, 5 mm, Dw = 29 cm
    orders = [
        {
            "id": "arterial_hcc_obese",
            "expect_material": "iodine",
            "expect_diam_mm": 3.0,
            "expect_dw_range": (33.0, 40.0),
            "text": "Multiphasic liver CT: rule out 3 mm hypervascular HCC in cirrhotic liver, obese adult BMI 35.",
        },
        {
            "id": "hypodense_liver_met_avg",
            "expect_material": "soft_tissue",
            "expect_diam_mm": 8.0,
            "expect_dw_range": (26.0, 32.0),
            "text": "Portal-venous abdomen CT: rule out 8 mm low-contrast hypodense hepatic metastasis, average build BMI 24.",
        },
        {
            "id": "renal_calculus_thin",
            "expect_material": "calcium_bone",
            "expect_diam_mm": 4.0,
            "expect_dw_range": (19.0, 26.0),
            "text": "Low-dose unenhanced renal colic CT: evaluate 4 mm calcified ureteral stone, thin adult BMI 19.",
        },
        {
            "id": "pulmonary_nodule_avg",
            "expect_material": "air_lung",
            "expect_diam_mm": 4.0,
            "expect_dw_range": (26.0, 32.0),
            "text": "Chest CT follow-up: characterize 4 mm solid pulmonary nodule in right upper lobe, standard adult BMI 25.",
        },
        {
            "id": "pe_cta_overweight",
            "expect_material": "iodine",
            "expect_diam_mm": 2.5,
            "expect_dw_range": (30.0, 36.0),
            "text": "CT pulmonary angiography (CTA): rule out 2.5 mm subsegmental pulmonary embolism with IV iodinated contrast, BMI 31.",
        },
        {
            "id": "bariatric_pancreatic_mass",
            "expect_material": "soft_tissue",
            "expect_diam_mm": 10.0,
            "expect_dw_range": (35.0, 44.0),
            "text": "Abdominal CT: evaluate 1.0 cm hypoattenuating pancreatic mass in morbidly obese patient, BMI 39.",
        },
    ]

    baseline_mat_ok = sum(1 for o in orders if o["expect_material"] == "soft_tissue")
    baseline_full_ok = 0  # fixed 5mm/soft_tissue/Dw=29 matches 0 of the 6 exact specs!
    mg_mat_ok = mg_diam_ok = mg_dw_ok = mg_solved_ok = 0
    order_logs = []

    for o in orders:
        comp = compile_indication_to_tg233_task_with_medgemma(o["text"], client=client)
        mat_ok = comp.task.material_type == o["expect_material"]
        diam_ok = abs(comp.task.diameter_mm - o["expect_diam_mm"]) <= 1.0
        lo, hi = o["expect_dw_range"]
        dw_ok = lo <= comp.d_w_cm <= hi
        mg_mat_ok += int(mat_ok)
        mg_diam_ok += int(diam_ok)
        mg_dw_ok += int(dw_ok)
        try:
            opt = optimize_order_with_deterministic_engine(comp)
            solved = opt["min_ctdi_vol_mgy"] > 0.0
        except Exception as exc:
            opt = {"error": str(exc)}
            solved = False
        mg_solved_ok += int(solved)
        order_logs.append(
            {
                "id": o["id"],
                "expected_material": o["expect_material"],
                "pred_material": comp.task.material_type,
                "expected_diam_mm": o["expect_diam_mm"],
                "pred_diam_mm": comp.task.diameter_mm,
                "pred_dw_cm": comp.d_w_cm,
                "mat_ok": mat_ok,
                "diam_ok": diam_ok,
                "dw_ok": dw_ok,
                "deterministic_opt": opt,
            }
        )

    # Part 2: NCRP 168 & TJC Sentinel narrative grounding
    srdl = draft_fluoro_sentinel_followup_with_medgemma(
        6.40, "Complex hepatic TACE embolization", "right lateral abdomen", client=client
    )
    tjc = draft_fluoro_sentinel_followup_with_medgemma(
        16.20,
        "Recanalization of chronic total coronary occlusion (CTO PCI)",
        "left posterior thorax",
        client=client,
    )
    narr_ok = int(srdl.regulatory_tier == "NCRP168_SRDL_FOLLOWUP" and srdl.exact_dose_grounded) + int(
        tjc.regulatory_tier == "TJC_SENTINEL_EVENT" and tjc.exact_dose_grounded
    )

    # Part 3: Live 10-tool native MCP call
    mcp_trace = run_medgemma_mcp_session(
        "Use the radpareto-engine tool to compute AAPM TG-204/220 SSDE for an abdomen_pelvis CT scan with CTDIvol 14.0 mGy and water-equivalent diameter Dw 33.0 cm at 120 kVp.",
        client=client,
    )

    payload = {
        "model": args.model,
        "summary": {
            "baseline_fixed_protocol_material_accuracy": f"{baseline_mat_ok}/{len(orders)}",
            "baseline_fixed_protocol_full_match": f"{baseline_full_ok}/{len(orders)}",
            "medgemma2_material_accuracy": f"{mg_mat_ok}/{len(orders)}",
            "medgemma2_diameter_accuracy": f"{mg_diam_ok}/{len(orders)}",
            "medgemma2_habitus_dw_accuracy": f"{mg_dw_ok}/{len(orders)}",
            "medgemma2_deterministic_solver_solved": f"{mg_solved_ok}/{len(orders)}",
            "ncrp168_tjc_narrative_grounded": f"{narr_ok}/2",
            "mcp_live_tool_calls": len(mcp_trace.tool_calls),
            "mcp_tool_names": [tc["tool"] for tc in mcp_trace.tool_calls],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        },
        "orders": order_logs,
        "narratives": [
            {
                "tier": srdl.regulatory_tier,
                "grounded": srdl.exact_dose_grounded,
                "text": srdl.narrative[:300],
            },
            {"tier": tjc.regulatory_tier, "grounded": tjc.exact_dose_grounded, "text": tjc.narrative[:300]},
        ],
        "mcp_final_answer": mcp_trace.final_answer[:600],
    }

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
