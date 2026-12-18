"""Venue skills (.claude/skills/<name>/SKILL.md): discoverable, commands exist, onboarding probe always used."""
import re
from pathlib import Path

import pytest

from tests.test_new_city import _commands, _frontmatter

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / ".claude" / "skills"
VENUE_SKILLS = ("add-venue", "validate-venues", "london-events")   # new-city: tests/test_new_city.py


def test_no_flat_skill_files():
    """Flat .claude/skills/*.md files are not loaded as skills: every skill is a dir with SKILL.md."""
    assert not list(SKILLS.glob("*.md"))


@pytest.mark.parametrize("name", VENUE_SKILLS)
def test_frontmatter_and_commands(name):
    text = (SKILLS / name / "SKILL.md").read_text()
    fm = _frontmatter(text)
    assert fm["name"] == name and "Trigger" in fm["description"]
    main_src = (ROOT / "main.py").read_text()
    for c in _commands(text):
        parts = c.split()
        target = ROOT / (parts[2].replace(".", "/") + ".py") if parts[1] == "-m" else ROOT / parts[1]
        assert target.exists(), c
        src = main_src if target.name == "main.py" else target.read_text()
        for flag in re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", c):
            assert f'"{flag}"' in src, f"{flag} not defined for: {c}"


@pytest.mark.parametrize("name", ("add-venue", "validate-venues", "new-city"))
def test_venue_skills_run_the_onboarding_probe(name):
    text = (SKILLS / name / "SKILL.md").read_text()
    assert "probe_discovery.py --onboard" in text


def test_add_venue_checklist_and_options():
    text = (SKILLS / "add-venue" / "SKILL.md").read_text()
    for s in ("--test-site", "build_registry.py", "areas.yaml", "--triage", "health:", "crawl_date_mass"):
        assert s in text, s
    from src.config import DiscoverCfg, EnrichCfg, FetchCfg, FixCfg, FollowCfg, VenueConfig
    documented = set(re.findall(r"`([a-z_]+)(?:[.:` /])", text))
    keys = set(VenueConfig.model_fields) - {"name", "city", "map"}
    for cls, prefix in ((FetchCfg, "fetch"), (FixCfg, "fix"), (DiscoverCfg, "discover")):
        keys |= {f"{prefix}.{k}" for k in cls.model_fields}
    missing = [k for k in keys if k.split(".")[-1] not in documented and k not in text]
    assert not missing, f"undocumented config keys: {missing}"
    assert {"link_pattern", "detail"} <= set(FollowCfg.model_fields) and "fields" in EnrichCfg.model_fields
