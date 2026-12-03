"""Creating the user configuration (`rebox init`), environments and migrating old projects."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .config import ENV_FILE, ConfigError, UserConfig, load_toml

DATA_DIR = Path(__file__).resolve().parent / "data"

ENV_GITIGNORE = """\
# rebox generated files
.state/
workspace/.pixi/
"""

LOCAL_SOURCE = """\
# Your own recipes. Layout: <recipe>/<version>.toml, e.g. myapp/1.0.0.toml.
# A published version must never be modified: add a new version instead.
description = "Recipes of this user"
"""


def defaults_for_host(*, display: bool | None = None, gpu: bool | None = None,
                      notes: list[str] | None = None) -> str:
    """The defaults.toml template, with display/gpu enabled if the host has them.

    ``None`` means auto-detect; ``True`` / ``False`` force the value.
    """
    from .hostcaps import detect_display, detect_gpus

    notes = [] if notes is None else notes
    text = (DATA_DIR / "defaults.toml").read_text()
    displays = detect_display()
    gpus = detect_gpus()
    use_display = bool(displays) if display is None else display
    use_gpu = bool(gpus) if gpu is None else gpu
    if use_display:
        found = f"found by rebox init: {', '.join(displays)}" if displays else "forced by rebox init"
        text = text.replace("\ndisplay = false\n", f"\ndisplay = true  # {found}\n", 1)
    if use_gpu:
        found = f"found by rebox init: {', '.join(gpus)}" if gpus else "forced by rebox init"
        text = text.replace("\ngpu = false\n", f"\ngpu = true  # {found}\n", 1)
    notes.append(f"display access: {'on' if use_display else 'off'}"
                 + (f" ({', '.join(displays)})" if displays else " (no display found)"))
    notes.append(f"GPU access: {'on' if use_gpu else 'off'}"
                 + (f" ({', '.join(gpus)})" if gpus else " (no GPU found)"))
    return text


def init_config(config: UserConfig, *, display: bool | None = None, gpu: bool | None = None,
                force: bool = False) -> list[str]:
    """Create the user configuration (defaults.toml, recipes/); return notes for the user.

    With ``force``, an existing defaults.toml is kept as defaults.toml.bak and
    replaced; local recipes and the registry are never touched.
    """
    notes: list[str] = []
    if config.defaults_file.exists():
        if not force:
            raise ConfigError(f"{config.defaults_file} already exists (use --force to recreate it)")
        backup = config.defaults_file.with_name("defaults.toml.bak")
        config.defaults_file.replace(backup)
        notes.append(f"previous defaults kept in {backup}")
    config.dir.mkdir(parents=True, exist_ok=True)
    config.defaults_file.write_text(defaults_for_host(display=display, gpu=gpu, notes=notes))
    config.recipes_dir.mkdir(exist_ok=True)
    if not (config.recipes_dir / "source.toml").exists():
        (config.recipes_dir / "source.toml").write_text(LOCAL_SOURCE)
    return notes


def ensure_config(config: UserConfig) -> list[str]:
    """Create the user configuration on first use (display/GPU auto-detected)."""
    if config.exists():
        return []
    return [f"created {config.defaults_file} (first use of rebox)", *init_config(config)]


def add_examples(config: UserConfig, directory: Path) -> list[str]:
    """Copy the example environments into ``directory`` and register them."""
    notes = []
    for example in sorted((DATA_DIR / "examples").iterdir()):
        if not example.is_dir():
            continue
        target = directory / example.name
        if config.name_of(target) or example.name in config.environments():
            notes.append(f"example '{example.name}' skipped: already registered")
            continue
        if target.exists():
            notes.append(f"example '{example.name}' skipped: {target} exists")
            continue
        shutil.copytree(example, target)
        config.register(example.name, target)
        notes.append(f"example environment '{example.name}': {target}")
    return notes


def migrate_project(config: UserConfig, project: Path) -> list[str]:
    """Import a project made by rebox < 0.6 (rebox-defaults.toml, recipes/, envs/).

    Its environments stay where they are and are registered. Its defaults
    become the user defaults if there are none yet, and its local recipes are
    copied to the user recipes (a version that already exists with another
    content is left out, with a warning).
    """
    project = project.resolve()
    old_defaults = project / "rebox-defaults.toml"
    if not old_defaults.is_file():
        raise ConfigError(f"{project} is not a rebox project (no rebox-defaults.toml)")
    notes: list[str] = []
    if config.exists():
        notes.append(f"defaults NOT imported: {config.defaults_file} already exists; compare it with "
                     f"{old_defaults} and merge what you need by hand")
    else:
        config.dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_defaults, config.defaults_file)
        notes.append(f"defaults imported into {config.defaults_file}")
    config.recipes_dir.mkdir(parents=True, exist_ok=True)
    if not (config.recipes_dir / "source.toml").exists():
        (config.recipes_dir / "source.toml").write_text(LOCAL_SOURCE)
    old_recipes = project / "recipes"
    copied = 0
    for version_file in sorted(old_recipes.glob("*/*.toml")) if old_recipes.is_dir() else []:
        target = config.recipes_dir / version_file.relative_to(old_recipes)
        if target.exists():
            if target.read_bytes() != version_file.read_bytes():
                notes.append(f"warning: recipe {target.parent.name} {target.stem} differs from the one "
                             f"in {config.recipes_dir}: not copied")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(version_file, target)
        copied += 1
    if copied:
        notes.append(f"{copied} recipe version(s) copied to {config.recipes_dir}")
    registered = config.environments()
    for env_file in sorted((project / "envs").glob(f"*/{ENV_FILE}")):
        env_dir, name = env_file.parent.resolve(), env_file.parent.name
        if registered.get(name) == env_dir:
            continue
        try:
            config.register(name, env_dir)
            notes.append(f"environment '{name}' registered: {env_dir}")
        except ConfigError as exc:
            notes.append(f"warning: environment '{name}' not registered: {exc}")
        sources = load_toml(env_file).get("sources", {})
        if any(isinstance(spec, dict) and "path" in spec and not Path(os.path.expanduser(str(spec["path"]))).is_absolute()
               for spec in sources.values()):
            notes.append(f"check the [sources] of {env_file}: relative paths are now relative "
                         "to the environment directory")
    return notes


def check_deletable(config: UserConfig, directory: Path) -> None:
    """Refuse to delete a directory that is not clearly an environment directory."""
    directory = directory.resolve()
    if not directory.exists():
        return
    protected = {Path("/"), Path.home().resolve(), config.dir.resolve()}
    if directory in protected or config.dir.resolve().is_relative_to(directory):
        raise ConfigError(f"Refusing to delete {directory}")
    if not (directory / ENV_FILE).is_file():
        raise ConfigError(f"Refusing to delete {directory}: it holds no {ENV_FILE}")
    others = [n for n, p in config.environments().items() if p != directory and p.is_relative_to(directory)]
    if others:
        raise ConfigError(f"Refusing to delete {directory}: it contains other environments ({', '.join(others)})")


def force_rmtree(path: Path) -> None:
    """``shutil.rmtree`` that also removes read-only directories (image trees, caches)."""
    def onexc(func, target, _exc):
        parent = os.path.dirname(target)
        for p in (parent, target):
            try:
                os.chmod(p, 0o700, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
        func(target)
    shutil.rmtree(path, onerror=lambda func, target, exc: onexc(func, target, exc))


def delete_env_dir(directory: Path) -> None:
    force_rmtree(directory)
