"""Load the instruction set for exactly one AI-backed workflow."""

import json
from dataclasses import asdict, dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml


BACKEND_DIR = Path(__file__).resolve().parent.parent
SKILLS_DIR = BACKEND_DIR / "skills"
CONTRACTS_DIR = BACKEND_DIR / "skill_contracts"
SKILL_NAMES = frozenset({
    "entendimiento", "casos-prueba", "documento-funcional", "playwright",
    "evidencias", "sql-chat", "sql-datos", "chat-documental",
    "coach-funcional", "chat-calidad", "chat-proyectos",
    "cucumber-gherkin", "karate-framework",
})
APP_CONTRACT_SKILLS = frozenset({
    "casos-prueba", "documento-funcional", "evidencias", "playwright",
    "sql-chat", "sql-datos", "chat-documental",
})


@dataclass(frozen=True)
class SkillProfile:
    reasoning_effort: str
    temperature: float
    complex_reasoning_effort: Optional[str] = None


@lru_cache(maxsize=len(SKILL_NAMES))
def _read_skill(name: str, directory: Path) -> Tuple[SkillProfile, str]:
    if name not in SKILL_NAMES:
        raise ValueError(f"Skill desconocida: {name}")
    raw = (directory / name / "SKILL.md").read_text(encoding="utf-8")
    opening, _, rest = raw.partition("\n")
    header, closing, body = rest.partition("\n---\n")
    if opening != "---" or not closing:
        raise ValueError(f"Skill sin frontmatter valido: {name}")
    try:
        metadata = yaml.safe_load(header)["metadata"]
        effort = metadata["reasoning_effort"]
        complex_effort = metadata.get("complex_reasoning_effort")
        temperature = float(metadata["temperature"])
        allowed = ("none", "low", "medium", "high", "xhigh")
        if effort not in allowed or (complex_effort is not None and complex_effort not in allowed):
            raise ValueError("Nivel de razonamiento no admitido")
        if isinstance(metadata["temperature"], bool) or not 0 <= temperature <= 2:
            raise ValueError("Temperatura fuera de rango")
    except (yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Perfil de generacion invalido: {name}") from exc
    content = body.strip()
    if not content:
        raise ValueError(f"Skill vacia: {name}")
    return SkillProfile(effort, temperature, complex_effort), content


def skill_profile(name: str) -> SkillProfile:
    return _read_skill(name, SKILLS_DIR)[0]


@lru_cache(maxsize=len(SKILL_NAMES))
def load_skill(name: str) -> str:
    _, content = _read_skill(name, SKILLS_DIR)
    if name in APP_CONTRACT_SKILLS:
        contract = (CONTRACTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()
        if not contract:
            raise ValueError(f"Contrato de skill vacio: {name}")
        content += "\n\n## Requisitos de esta integracion (prevalecen sobre el formato por defecto)\n" + contract
    return content


@lru_cache(maxsize=1)
def skill_revision() -> str:
    """Fingerprint effective prompts, output contracts and generation parameters."""
    digest = sha256()
    for name in sorted(SKILL_NAMES):
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(json.dumps(asdict(skill_profile(name)), sort_keys=True).encode("utf-8") + b"\0")
        digest.update(load_skill(name).encode("utf-8") + b"\0")
    return digest.hexdigest()


def skill_messages(name: str, context: str, feedback: Optional[List[str]] = None) -> List[Dict[str, str]]:
    parts = [context]
    unique_feedback = list(dict.fromkeys(item.strip() for item in (feedback or []) if item.strip()))
    if unique_feedback:
        parts.append("Retroalimentacion relevante:\n" + "\n\n".join(unique_feedback))
    return [
        {"role": "system", "content": load_skill(name)},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
