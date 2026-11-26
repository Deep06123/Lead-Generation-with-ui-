"""Named prompt sets — one per offering you sell.

The pipeline's wording and its scoring criteria have to move together: a set
written to sell web development is useless if it is still scored against the
AI-automation ICP. So a set bundles all four files.

Layout on disk:

    config/
      icp.yaml                 <- the default set's ICP
      prompts/
        summary.md             <- the default set, kept at the root so the
        score.md                  original CLI paths still work
        email.md
        web-development/       <- a named set
          summary.md
          score.md
          email.md
          icp.yaml
"""

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_SLUG = "default"
DEFAULT_NAME = "Default (AI services)"
PROMPT_FILES = ("summary", "score", "email")

# Every placeholder each template must still contain after an edit. Lose one
# and that stage fails for every lead, so this is checked before saving.
REQUIRED: dict[str, set[str]] = {
    "summary": {"company", "website", "homepage_text"},
    "score": {"icp", "lead", "summary"},
    "email": {"lead", "summary", "score"},
}

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_FIELD_RE = re.compile(r"(?<!\{)\{([a-zA-Z_][a-zA-Z0-9_]*)\}(?!\})")


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug[:48]


@dataclass(frozen=True)
class PromptSet:
    slug: str
    name: str
    directory: Path
    icp_file: Path
    is_default: bool = False

    def prompt_file(self, which: str) -> Path:
        return self.directory / f"{which}.md"

    def read(self, which: str) -> str:
        if which == "icp":
            return self.icp_file.read_text(encoding="utf-8")
        return self.prompt_file(which).read_text(encoding="utf-8")

    @property
    def targets(self) -> str:
        """A one-line 'who this sells to', for the dashboard list."""
        try:
            icp = yaml.safe_load(self.icp_file.read_text(encoding="utf-8")) or {}
            industries = icp.get("industries") or []
            return ", ".join(str(i) for i in industries[:4])
        except (OSError, yaml.YAMLError):
            return ""


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def default_set(prompts_dir: Path, icp_file: Path) -> PromptSet:
    return PromptSet(DEFAULT_SLUG, DEFAULT_NAME, prompts_dir, icp_file, is_default=True)


def _name_file(directory: Path) -> Path:
    return directory / "name.txt"


def _read_name(directory: Path) -> str:
    path = _name_file(directory)
    if path.is_file():
        label = path.read_text(encoding="utf-8").strip()
        if label:
            return label
    return directory.name.replace("-", " ").title()


def list_sets(prompts_dir: Path, icp_file: Path) -> list[PromptSet]:
    """The default set first, then named sets alphabetically."""
    sets = [default_set(prompts_dir, icp_file)]
    if prompts_dir.is_dir():
        for child in sorted(prompts_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if not all((child / f"{f}.md").is_file() for f in PROMPT_FILES):
                continue
            own_icp = child / "icp.yaml"
            sets.append(
                PromptSet(
                    slug=child.name,
                    name=_read_name(child),
                    directory=child,
                    icp_file=own_icp if own_icp.is_file() else icp_file,
                )
            )
    return sets


def get_set(prompts_dir: Path, icp_file: Path, slug: str | None) -> PromptSet:
    """Resolve a slug, falling back to the default set."""
    if not slug or slug == DEFAULT_SLUG:
        return default_set(prompts_dir, icp_file)
    for item in list_sets(prompts_dir, icp_file):
        if item.slug == slug:
            return item
    return default_set(prompts_dir, icp_file)


# --------------------------------------------------------------------------
# Editing
# --------------------------------------------------------------------------


class PromptError(ValueError):
    """A prompt or ICP edit that would break the pipeline."""


def validate(which: str, text: str) -> None:
    """Reject an edit that the pipeline could not actually run.

    Catches the two mistakes that would otherwise fail on every lead: dropping
    a placeholder the stage needs, and a stray single brace (JSON examples in
    these templates must be written {{ }}).
    """
    if not text.strip():
        raise PromptError("The file cannot be empty.")

    if which == "icp":
        try:
            icp = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise PromptError(f"Not valid YAML: {exc}") from exc
        if not isinstance(icp, dict):
            raise PromptError("The ICP must be a YAML mapping of settings.")
        scoring = icp.get("scoring")
        if not isinstance(scoring, dict) or "high" not in scoring or "medium" not in scoring:
            raise PromptError("The ICP needs a `scoring:` block with `high:` and `medium:`.")
        return

    required = REQUIRED[which]
    found = set(_FIELD_RE.findall(text))
    missing = required - found
    if missing:
        raise PromptError(
            "Missing placeholder(s): "
            + ", ".join("{" + m + "}" for m in sorted(missing))
            + ". The pipeline fills these in — the prompt will not work without them."
        )

    unknown = found - required
    if unknown:
        raise PromptError(
            "Unknown placeholder(s): "
            + ", ".join("{" + u + "}" for u in sorted(unknown))
            + ". Use {{ }} for literal braces, e.g. in a JSON example."
        )

    try:
        text.format(**dict.fromkeys(required, "x"))
    except (IndexError, KeyError, ValueError) as exc:
        raise PromptError(
            f"Template error ({exc}). Literal braces must be doubled: {{{{ and }}}}."
        ) from exc


def create_set(
    prompts_dir: Path, icp_file: Path, name: str, copy_from: str | None = None
) -> PromptSet:
    slug = slugify(name)
    if not slug:
        raise PromptError("Give the prompt set a name.")
    if slug == DEFAULT_SLUG:
        raise PromptError("'default' is reserved. Pick another name.")

    target = prompts_dir / slug
    if target.exists():
        raise PromptError(f"A prompt set called '{name}' already exists.")

    source = get_set(prompts_dir, icp_file, copy_from)
    target.mkdir(parents=True)
    for which in PROMPT_FILES:
        shutil.copyfile(source.prompt_file(which), target / f"{which}.md")
    shutil.copyfile(source.icp_file, target / "icp.yaml")
    _name_file(target).write_text(name.strip(), encoding="utf-8")

    return PromptSet(slug, name.strip(), target, target / "icp.yaml")


def save(prompt_set: PromptSet, which: str, text: str) -> None:
    validate(which, text)
    if prompt_set.is_default and which == "icp":
        # The default set writes back to the shared config/icp.yaml.
        prompt_set.icp_file.write_text(text, encoding="utf-8")
        return
    target = prompt_set.icp_file if which == "icp" else prompt_set.prompt_file(which)
    target.write_text(text, encoding="utf-8")


def delete_set(prompts_dir: Path, slug: str) -> None:
    if slug == DEFAULT_SLUG:
        raise PromptError("The default prompt set cannot be deleted.")
    target = (prompts_dir / Path(slug).name).resolve()
    if target.parent != prompts_dir.resolve() or not target.is_dir():
        raise PromptError("No such prompt set.")
    shutil.rmtree(target)
