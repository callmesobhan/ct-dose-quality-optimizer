"""Local MedGemma 2 Clinical Indication -> AAPM TG-233 Task Compiler, NCRP 168 Sentinel Narrator & MCP Host.

Bridges unstructured radiology clinical orders and interventional fluoroscopy follow-up workflows
into radpareto-engine's deterministic AAPM TG-233 / TG-204 / NCRP 168 physics kernel:
  - `compile_indication_to_tg233_task_with_medgemma`: compiles free-text CT/angio orders (e.g.,
    "rule out 3 mm hypervascular HCC in cirrhotic liver, BMI 34") into a strictly validated
    `ClinicalTaskSpec` + water-equivalent diameter `d_w_cm` + deterministic `invert_min_dose_for_dprime`.
  - `draft_fluoro_sentinel_followup_with_medgemma`: applies deterministic NCRP 168 / TJC sentinel
    tiering (<2 Gy, 2-5 Gy, 5-15 Gy SRDL, >=15 Gy TJC Sentinel) and drafts a patient/QMP follow-up
    narrative strictly checked to cite the exact deterministic peak skin dose.
  - `run_medgemma_mcp_session`: connects MedGemma 2 native tool calling directly to all 10
    provenance-gated tools exposed by `radpareto_engine.harness.mcp_server.MCPServer`.

RESEARCH SOFTWARE — NOT A MEDICAL DEVICE.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from radpareto_engine.harness.mcp_server import MCPServer, get_tool_definitions
from radpareto_engine.ir import ClinicalTaskSpec, CTProtocolSpec, ReconMode
from radpareto_engine.pareto_optimizer import invert_min_dose_for_dprime

ChatFn = Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], dict[str, Any]]

_JSON_BLOCK = re.compile(r"\{[\s\S]*\}")
_THOUGHT_BLOCK = re.compile(r"<(?:thought|think)>[\s\S]*?</(?:thought|think)>", re.IGNORECASE)


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = _THOUGHT_BLOCK.sub("", raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = _JSON_BLOCK.search(cleaned)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


class OllamaMedGemmaClient:
    """Zero-dependency stdlib HTTP client for local Ollama MedGemma 2."""

    def __init__(
        self,
        model: str = "medgemma2",
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 120.0,
        think: bool = False,
        chat_fn: ChatFn | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.think = think
        self._chat_fn = chat_fn

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        if self._chat_fn is not None:
            return self._chat_fn(messages, tools)

        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            # Thinking mode ensures deterministic tool routing across the 10-tool MCP catalog.
            "think": True if tools else self.think,
            "options": {"temperature": 0.0, "num_predict": 1536},
            "messages": messages,
        }
        if json_mode and not tools:
            payload["format"] = "json"
        if tools:
            payload["tools"] = tools

        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"MedGemma 2 Ollama request failed ({self.base_url}, model={self.model!r}): {exc}"
            ) from exc


@dataclass(frozen=True)
class CompiledTG233Order:
    """Typed AAPM TG-233 task specification + patient habitus compiled from a clinical CT order."""

    order_text: str
    task: ClinicalTaskSpec
    d_w_cm: float
    anatomy: str  # "abdomen_pelvis" | "thorax" | "head" | "pediatric_body"
    preferred_kvp: float
    rationale: str


_TG233_COMPILER_SYSTEM = (
    "You are a board-certified diagnostic medical physicist compiling free-text CT clinical "
    "orders into AAPM TG-233 task-based detectability specifications in STRICT JSON.\n"
    "CRITICAL RULES:\n"
    "1. `material_type` MUST be EXACTLY one of: "
    "'soft_tissue', 'iodine', 'calcium_bone', 'air_lung':\n"
    "   - Hypervascular/arterial lesions (HCC, CTA, PE, bleed) -> 'iodine' (60-200 HU)\n"
    "   - Low-contrast soft-tissue lesions (liver met, pancreas) -> 'soft_tissue' (15-40 HU)\n"
    "   - Renal/ureteral calculi, bone fracture, calcium -> 'calcium_bone' (200-600 HU)\n"
    "   - Pulmonary nodule / airway / lung parenchyma -> 'air_lung' (400-700 HU)\n"
    "2. `diameter_mm`: target lesion size in mm (convert cm -> mm: e.g. 0.5 cm = 5.0 mm).\n"
    "3. `d_w_cm`: water-equivalent diameter in cm from BMI/habitus "
    "(thin BMI<=20 -> 20-24; avg BMI 22-27 -> 28-30; overweight 28-33 -> 32-34; "
    "obese 34-40 -> 36-40 cm).\n"
    "4. `anatomy`: one of 'abdomen_pelvis', 'thorax', 'head', 'pediatric_body'.\n"
    "5. `d_prime_target`: minimum NPWE detectability index (3.0-5.0; 4.0-5.0 for small tasks).\n"
    "6. `preferred_kvp`: 80 or 100 for iodine/small patients, 120 for standard/obese.\n"
    "Return ONLY valid JSON: "
    '{"task_name": str, "diameter_mm": float, "contrast_hu": float, '
    '"material_type": "soft_tissue"|"iodine"|"calcium_bone"|"air_lung", '
    '"d_w_cm": float, "anatomy": "abdomen_pelvis"|"thorax"|"head"|"pediatric_body", '
    '"d_prime_target": float, "preferred_kvp": float, "rationale": str}'
)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def compile_indication_to_tg233_task_with_medgemma(
    order_text: str,
    *,
    client: OllamaMedGemmaClient | None = None,
    model: str = "medgemma2",
    base_url: str = "http://127.0.0.1:11434",
) -> CompiledTG233Order:
    """Compile a free-text clinical CT order into a Pydantic-validated AAPM TG-233 ClinicalTaskSpec."""
    mg = client or OllamaMedGemmaClient(model=model, base_url=base_url)
    resp = mg.chat(
        [
            {"role": "system", "content": _TG233_COMPILER_SYSTEM},
            {
                "role": "user",
                "content": f"Compile this clinical CT order into AAPM TG-233 JSON:\n\n{order_text}",
            },
        ],
        json_mode=True,
    )
    d = _parse_json_object(str((resp.get("message") or {}).get("content") or ""))

    raw_mat = str(d.get("material_type") or "soft_tissue").strip().lower()
    if raw_mat not in {"soft_tissue", "iodine", "calcium_bone", "air_lung"}:
        if "iodine" in raw_mat or "contrast" in raw_mat or "hcc" in raw_mat:
            raw_mat = "iodine"
        elif "calc" in raw_mat or "stone" in raw_mat or "bone" in raw_mat:
            raw_mat = "calcium_bone"
        elif "lung" in raw_mat or "air" in raw_mat:
            raw_mat = "air_lung"
        else:
            raw_mat = "soft_tissue"

    diam = _clamp(float(d.get("diameter_mm") or 5.0), 0.5, 45.0)
    contrast = abs(float(d.get("contrast_hu") or 25.0))
    # Physical CT attenuation sanity bounds by material (e.g., solid nodule in -800 HU lung is >= 400 HU).
    if raw_mat == "air_lung" and contrast < 150.0:
        contrast = 500.0
    elif raw_mat == "calcium_bone" and contrast < 100.0:
        contrast = 300.0
    elif contrast < 5.0:
        contrast = 25.0
    d_prime = _clamp(float(d.get("d_prime_target") or 3.5), 1.0, 12.0)
    d_w = _clamp(float(d.get("d_w_cm") or 29.0), 14.0, 46.0)
    anatomy = str(d.get("anatomy") or "abdomen_pelvis").strip().lower()
    if anatomy not in {"abdomen_pelvis", "thorax", "head", "pediatric_body"}:
        anatomy = "abdomen_pelvis"
    kvp = float(d.get("preferred_kvp") or (100.0 if raw_mat == "iodine" else 120.0))
    kvp = min([80.0, 100.0, 120.0, 140.0], key=lambda k: abs(k - kvp))

    task = ClinicalTaskSpec(
        name=str(d.get("task_name") or "compiled_clinical_task").strip() or "compiled_clinical_task",
        diameter_mm=diam,
        contrast_hu=abs(contrast),
        material_type=raw_mat,  # type: ignore[arg-type]
        d_prime_target=d_prime,
    )
    return CompiledTG233Order(
        order_text=order_text,
        task=task,
        d_w_cm=d_w,
        anatomy=anatomy,
        preferred_kvp=kvp,
        rationale=str(d.get("rationale") or "").strip(),
    )


def optimize_order_with_deterministic_engine(compiled: CompiledTG233Order) -> dict[str, Any]:
    """Feed a MedGemma-compiled TG-233 task directly into radpareto-engine's exact inverse solver."""
    proto = CTProtocolSpec(
        protocol_id="MEDGEMMA_COMPILED_PROTO",
        scanner_name="Adaptive_CT",
        kvp=compiled.preferred_kvp,
        recon_mode=ReconMode.HYBRID_IR,
        ir_strength=0.5,
    )
    sol = invert_min_dose_for_dprime(
        protocol=proto,
        d_w_cm=compiled.d_w_cm,
        task=compiled.task,
        d_prime_target=compiled.task.d_prime_target,
    )
    return {
        "task_name": compiled.task.name,
        "material_type": compiled.task.material_type,
        "diameter_mm": compiled.task.diameter_mm,
        "contrast_hu": compiled.task.contrast_hu,
        "d_w_cm": compiled.d_w_cm,
        "kvp": compiled.preferred_kvp,
        "min_ctdi_vol_mgy": round(float(sol.min_ctdi_vol_mgy), 3),
        "min_ssde_mgy": round(float(sol.min_ssde_mgy), 3),
        "achieved_d_prime": round(float(sol.achieved_d_prime), 3),
    }


@dataclass(frozen=True)
class FluoroSentinelNarrative:
    """Deterministic NCRP 168 / TJC sentinel tier paired with a grounded MedGemma 2 follow-up letter."""

    peak_skin_dose_gy: float
    regulatory_tier: (
        str  # "ROUTINE" | "DETERMINISTIC_MONITOR" | "NCRP168_SRDL_FOLLOWUP" | "TJC_SENTINEL_EVENT"
    )
    mandatory_actions: list[str]
    narrative: str
    exact_dose_grounded: bool


def draft_fluoro_sentinel_followup_with_medgemma(
    peak_skin_dose_gy: float,
    procedure_description: str,
    hotspot_region: str = "right posterior thorax",
    *,
    client: OllamaMedGemmaClient | None = None,
    model: str = "medgemma2",
    base_url: str = "http://127.0.0.1:11434",
) -> FluoroSentinelNarrative:
    """Classify fluoroscopy PSD per NCRP 168 / TJC and draft a grounded follow-up narrative."""
    psd = float(peak_skin_dose_gy)
    if psd >= 15.0:
        tier = "TJC_SENTINEL_EVENT"
        actions = [
            "Immediate notification to Qualified Medical Physicist (QMP), RSO, and Patient Safety.",
            "Initiate Joint Commission (TJC) Sentinel Event root-cause analysis within 45 days.",
            "Urgent dermatology referral and structured patient follow-up at 2, 4, 8, and 12 weeks.",
        ]
    elif psd >= 5.0:
        tier = "NCRP168_SRDL_FOLLOWUP"
        actions = [
            "Mandatory NCRP 168 SRDL notification to QMP and performing physician.",
            "Provide written discharge skin-monitoring instructions and 2-4 week follow-up exam.",
            "Record exact 3D peak skin dose and anatomical hotspot in permanent medical record.",
        ]
    elif psd >= 2.0:
        tier = "DETERMINISTIC_MONITOR"
        actions = [
            "Document peak skin dose; counsel patient to report transient erythema within 2-4 wk.",
        ]
    else:
        tier = "ROUTINE"
        actions = ["Routine radiation dose logging; below NCRP 168 skin injury threshold."]

    mg = client or OllamaMedGemmaClient(model=model, base_url=base_url)
    resp = mg.chat(
        [
            {
                "role": "system",
                "content": (
                    "You are a medical physics QMP assistant drafting concise NCRP 168 / Joint "
                    "Commission fluoroscopy skin-dose follow-up notes. Quote the EXACT Peak Skin "
                    f"Dose ({psd:.2f} Gy), exact anatomical hotspot, and exact tier ({tier}) "
                    "without altering any number."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Procedure: {procedure_description}\n"
                    f"Deterministic 3D Peak Skin Dose: {psd:.2f} Gy\n"
                    f"Anatomical Hotspot: {hotspot_region}\n"
                    f"Regulatory Tier: {tier}\n"
                    f"Mandatory Actions: {'; '.join(actions)}\n\n"
                    "Draft a concise 1-paragraph QMP & patient follow-up summary citing the exact dose in Gy."
                ),
            },
        ],
        json_mode=False,
    )
    text = str((resp.get("message") or {}).get("content") or "").strip()
    grounded = (f"{psd:.2f}" in text) or (f"{psd:.1f}" in text)
    return FluoroSentinelNarrative(
        peak_skin_dose_gy=psd,
        regulatory_tier=tier,
        mandatory_actions=actions,
        narrative=text,
        exact_dose_grounded=grounded,
    )


@dataclass
class MCPSessionTrace:
    """Auditable trace of a local MedGemma 2 native tool-calling session over radpareto-engine MCP tools."""

    prompt: str
    final_answer: str
    tool_calls: list[dict[str, Any]]
    rounds: int


def run_medgemma_mcp_session(
    prompt: str,
    *,
    client: OllamaMedGemmaClient | None = None,
    model: str = "medgemma2",
    base_url: str = "http://127.0.0.1:11434",
    max_rounds: int = 5,
) -> MCPSessionTrace:
    """Drive radpareto-engine's 10 deterministic MCP tools locally using MedGemma 2 native tool calling."""
    mg = client or OllamaMedGemmaClient(model=model, base_url=base_url)
    server = MCPServer()
    tools = [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["inputSchema"],
            },
        }
        for s in get_tool_definitions()
    ]
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a local diagnostic medical physics assistant. NEVER guess CTDIvol, SSDE, "
                "d' detectability, or fluoroscopy peak skin dose—ALWAYS invoke the deterministic "
                "radpareto-engine tools and quote their exact numerical outputs."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    executed: list[dict[str, Any]] = []
    final_text = ""
    rounds = 0
    for _ in range(max_rounds):
        rounds += 1
        resp = mg.chat(messages, tools=tools)
        msg = resp.get("message") or {}
        messages.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            final_text = str(msg.get("content") or "")
            break
        for tc in calls:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or {}
            if isinstance(raw_args, str):
                raw_args = _parse_json_object(raw_args)
            try:
                handler = server._tool_map[name]
                out = handler(dict(raw_args))
                is_err = False
            except Exception as exc:
                out = {"error": str(exc)}
                is_err = True
            executed.append({"tool": name, "arguments": raw_args, "output": out, "is_error": is_err})
            messages.append({"role": "tool", "name": name, "content": json.dumps(out)})
    return MCPSessionTrace(prompt=prompt, final_answer=final_text, tool_calls=executed, rounds=rounds)
