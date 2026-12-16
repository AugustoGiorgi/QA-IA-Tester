"""Load the instruction set for exactly one AI-backed workflow."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Dict, List, Optional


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


@lru_cache(maxsize=len(SKILL_NAMES))
def load_skill(name: str) -> str:
    if name not in SKILL_NAMES:
        raise ValueError(f"Skill desconocida: {name}")
    raw = (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
    opening, _, rest = raw.partition("\n")
    _, closing, body = rest.partition("\n---\n")
    if opening != "---" or not closing:
        raise ValueError(f"Skill sin frontmatter valido: {name}")
    content = body.strip()
    if not content:
        raise ValueError(f"Skill vacia: {name}")
    if name in APP_CONTRACT_SKILLS:
        contract = (CONTRACTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()
        if not contract:
            raise ValueError(f"Contrato de skill vacio: {name}")
        content += "\n\n## Requisitos de esta integracion (prevalecen sobre el formato por defecto)\n" + contract
    return content


@lru_cache(maxsize=1)
def skill_revision() -> str:
    """Fingerprint the effective prompts, including the app output contracts."""
    digest = sha256()
    for name in sorted(SKILL_NAMES):
        digest.update(name.encode("utf-8") + b"\0")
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
