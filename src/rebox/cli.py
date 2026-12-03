"""Command line interface: ``rebox <command> ...``."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from . import __version__
from .build import build_image, clean, prepare_workspace, render_def
from .config import ENV_FILE, WORKSPACE_TARGET, ConfigError, UserConfig, check_env_name, list_envs, load_env
from .run import build_command, limits_backend, run_command, shell_argv

SANDBOX_TEMPLATE = """\
description = "{description}"
# Shell prompt ({{name}}: environment name), overrides the user defaults:
# prompt = '[{{name}}] \\u@\\h:\\w\\$ '

[build]
# Recipes installed in the image, after the default recipes of the user
# defaults ({defaults}).
# Syntax: [source:]name[@constraint], e.g. "nodejs", "nodejs@1.2",
# "team:analysis@>=2,<3". Dependencies (requires) are added automatically.
# The chosen versions are recorded in rebox.lock.toml; change them with
# `rebox update {name}`.
recipes = [{recipes}]

# Override recipe arguments:
# [build.recipe_args.nodejs]
# NODE_VERSION = "24.20.0"

[resources]
# Anything set here overrides the user defaults. Examples:
# network = "host"        # "none", "host" or "allowlist"
# cpus = 4
# memory = "8G"
#
# [resources.binds.project]
# source = "~/code/my-project"
# target = "/work"
# mode = "rw"
#
# Disable a bind inherited from the user defaults:
# [resources.binds.gitconfig]
# enabled = false
#
# [resources.env]
# ANTHROPIC_API_KEY = "${{ANTHROPIC_API_KEY}}"
"""

ENV_HELP = "registered name of the environment, or path of its directory (e.g. .)"

WORKSPACE_TEMPLATE = """\
[workspace]
name = "{name}"
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependencies]
"""


def cmd_init(args: argparse.Namespace) -> int:
    from .init import add_examples, init_config
    config = UserConfig.default()
    notes = []
    if not (args.examples and config.exists() and not args.force):
        notes = init_config(config, display=args.display, gpu=args.gpu, force=args.force)
        print(f"Created the rebox configuration in {config.dir}")
    if args.examples:
        notes += add_examples(config, Path(args.examples).resolve())
    for note in notes:
        print(f"  {note}")
    print("Next: rebox new NAME [RECIPE...], then rebox build NAME")
    return 0


def _default_sources(config: UserConfig):
    from .recipes import load_sources
    return load_sources(config, config.defaults().get("sources") or {"builtin": {"builtin": True}})


def cmd_sources(config: UserConfig, args: argparse.Namespace) -> int:
    sources = _default_sources(config)
    for source in sources.values():
        if args.fetch:
            source.fetch()
        try:
            count = len(source.recipe_names())
            commit = source.current_commit()
            state = f"{count} recipe(s)" + (f", commit {commit[:12]}" if commit else "")
        except ConfigError as exc:
            state = f"unavailable: {exc}"
        print(f"{source.name:<14} {source.describe()}\n{'':<14} {state}")
    return 0


def cmd_list(config: UserConfig, args: argparse.Namespace) -> int:
    from .recipes import BUILTIN_RECIPES
    print(f"Configuration:   {config.defaults_file}")
    print(f"Local recipes:   {config.recipes_dir}")
    print(f"Builtin recipes: {BUILTIN_RECIPES}\n")
    sources = _default_sources(config)
    print("Recipes (newest version first; the first source listing a name wins):")
    for source in sources.values():
        print(f"  [{source.name}] {source.describe()}")
        try:
            names = source.recipe_names()
        except ConfigError as exc:
            print(f"    unavailable: {exc}")
            continue
        for name in names:
            versions = source.versions(name)
            latest = source.load(name, versions[0])
            requires = f"  (requires: {', '.join(latest.requires)})" if latest.requires else ""
            shown = ", ".join(map(str, versions[:4])) + (", ..." if len(versions) > 4 else "")
            print(f"    {name:<16} {shown:<18} {latest.description}{requires}")
    print(f"\nEnvironments (registered in {config.registry_file}):")
    for name, directory in list_envs(config).items():
        if not (directory / ENV_FILE).is_file():
            print(f"  {name:<20} [missing] {directory}  (rebox unregister {name})")
            continue
        try:
            env = load_env(config, name, check_binds=False, resolve_recipes=False)
        except ConfigError as exc:
            print(f"  {name:<20} [invalid: {exc}] {directory}")
            continue
        built = "built" if env.image.is_file() else "not built"
        locked = "locked" if env.lock_file.is_file() else "not locked"
        print(f"  {name:<20} [{built}, {locked}] {env.description}\n  {'':<20} {directory}")
    return 0


def cmd_new(config: UserConfig, args: argparse.Namespace) -> int:
    from .init import ENV_GITIGNORE
    from .recipes import resolve
    name = check_env_name(args.name)
    if name in config.environments():
        raise ConfigError(f"An environment named '{name}' is already registered "
                          f"({config.environments()[name]})")
    env_dir = Path(args.path or name).expanduser().resolve()
    if (env_dir / ENV_FILE).exists():
        raise ConfigError(f"{env_dir} already holds an environment (register it with `rebox register`)")
    resolve(args.recipes, _default_sources(config))  # validate the references
    (env_dir / "workspace").mkdir(parents=True, exist_ok=True)
    (env_dir / ENV_FILE).write_text(SANDBOX_TEMPLATE.format(
        name=name,
        description=args.description or f"Sandbox {name}",
        recipes=", ".join(f'"{r}"' for r in args.recipes),
        defaults=config.defaults_file,
    ))
    (env_dir / "workspace" / "pixi.toml").write_text(WORKSPACE_TEMPLATE.format(name=name))
    (env_dir / ".gitignore").write_text(ENV_GITIGNORE)
    config.register(name, env_dir)
    print(f"Created environment '{name}' in {env_dir}. Edit {ENV_FILE}, then run: rebox build {name}")
    return 0


def cmd_register(config: UserConfig, args: argparse.Namespace) -> int:
    from .config import _declared_name
    directory = Path(args.directory).expanduser().resolve()
    if not (directory / ENV_FILE).is_file():
        raise ConfigError(f"{directory} is not a rebox environment ({ENV_FILE} is missing)")
    current = config.name_of(directory)
    name = args.name or _declared_name(directory)
    if current == name:
        print(f"'{name}' is already registered: {directory}")
        return 0
    config.register(name, directory)
    if current:
        config.unregister(current)
        print(f"Renamed '{current}' to '{name}': {directory}")
    else:
        print(f"Registered '{name}': {directory}")
    return 0


def cmd_remove(config: UserConfig, args: argparse.Namespace) -> int:
    envs = config.environments()
    if args.name not in envs:
        raise ConfigError(f"No environment named '{args.name}' is registered (see `rebox list`)")
    directory = envs[args.name]
    if not args.delete:
        config.unregister(args.name)
        print(f"Removed '{args.name}' from the list (its files are kept in {directory})")
        return 0
    from .init import delete_env_dir, check_deletable
    check_deletable(config, directory)
    if not args.yes:
        if not sys.stdin.isatty():
            raise ConfigError("Refusing to delete files without confirmation: add --yes")
        answer = input(f"Delete {directory} and everything in it (workspace, image, home)? [y/N] ")
        if answer.strip().lower() not in ("y", "yes", "o", "oui"):
            print("Nothing done.")
            return 1
    config.unregister(args.name)
    if directory.exists():
        delete_env_dir(directory)
        print(f"Removed '{args.name}' and deleted {directory}")
    else:
        print(f"Removed '{args.name}' ({directory} did not exist any more)")
    return 0


def cmd_migrate(config: UserConfig, args: argparse.Namespace) -> int:
    from .init import migrate_project
    project = Path(args.directory).resolve()
    notes = migrate_project(config, project)
    print(f"Imported the rebox project {project}:")
    for note in notes:
        print(f"  {note}")
    print("The project's rebox-defaults.toml, recipes/ and .sources/ are no longer used.")
    return 0


def _print_changes(changes, header: str) -> None:
    print(header)
    width = max((len(name) for name, _, _ in changes), default=10)
    for name, old, new in changes:
        if old is None:
            print(f"  + {name:<{width}} {new}")
        elif new is None:
            print(f"  - {name:<{width}} {old} (removed)")
        elif old == new:
            print(f"  ~ {name:<{width}} {old} (content changed)")
        else:
            print(f"  ↑ {name:<{width}} {old} -> {new}")


def cmd_show(config: UserConfig, args: argparse.Namespace) -> int:
    env = load_env(config, args.name, check_binds=False)
    res = env.resources
    print(f"Environment: {env.name} — {env.description}")
    print(f"Base image:  {env.base_image}")
    print("Recipes:")
    for recipe in env.recipes:
        where = f"{recipe.source}" + (f" @ {recipe.commit[:12]}" if recipe.commit else "")
        print(f"  {recipe.name:<16} {str(recipe.version):<10} [{where}] {recipe.description}")
        if env.recipe_args[recipe.name]:
            pairs = ", ".join(f"{k}={v}" for k, v in env.recipe_args[recipe.name].items())
            print(f"  {'':<16} args: {pairs}")
    if not env.lock_file.is_file():
        print("  (not locked yet: versions are fixed by the next `build` or `lock`)")
    elif env.changes:
        _print_changes(env.changes, "  Lock is out of date with rebox.toml; the next build applies:")
    print(f"Network:     {res.network}")
    if res.network == "allowlist" or args.definition:
        for rule in res.allow:
            print(f"  allow {rule.name}: {', '.join(rule.domains)} "
                  f"(ports {', '.join(map(str, rule.ports))}{', private IPs ok' if rule.allow_private else ''})")
        if res.network == "allowlist" and not res.allow:
            print("  allow: nothing (every connection is refused)")
    print(f"CPUs:        {res.cpus or 'unlimited'}   Memory: "
          f"{f'{res.memory_mb} MB' if res.memory_mb else 'unlimited'}   "
          f"PIDs: {res.pids or 'unlimited'}   (limits via {limits_backend(env)})")
    from .hostcaps import detect_display, detect_gpus
    gpu = {False: "no", True: "auto"}.get(res.gpu, res.gpu) if isinstance(res.gpu, bool) else res.gpu
    print(f"Home:        {res.home}   Writable tmpfs: {res.writable_tmpfs}")
    found = ", ".join(detect_display()) or "none found"
    print(f"Display:     {'yes' if res.display else 'no'}" + (f" ({found})" if res.display else ""))
    print(f"Nested:      {'yes (/dev/fuse exposed)' if res.nested else 'no'}")
    gpus = ", ".join(detect_gpus()) or "none found"
    print(f"GPU:         {gpu}" + (f" (host: {gpus})" if res.gpu is not False else ""))
    print(f"Workspace:   {env.workspace} -> {WORKSPACE_TARGET} (rw)")
    for bind in res.binds:
        print(f"Bind:        {bind.name}: {bind.source} -> {bind.target} ({bind.mode})")
    for key in res.env:
        print(f"Env:         {key}")
    print(f"Image:       {env.image} ({'built' if env.image.is_file() else 'not built'})")
    for warning in env.warnings:
        print(f"warning: {warning}")
    if args.definition:
        print("\n" + render_def(env))
    return 0


def _build_and_lock(env, *, force: bool = False, workspace: bool = True, dry_run: bool = False) -> None:
    from .export import write_lock
    for warning in env.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    env.warnings = []
    build_image(env, force=force, dry_run=dry_run)
    if workspace:
        prepare_workspace(env, dry_run=dry_run)
    if not dry_run:
        print(f"Wrote {write_lock(env)}")


def cmd_build(config: UserConfig, args: argparse.Namespace) -> int:
    env = load_env(config, args.name, check_binds=False)
    if env.changes:
        header = "Locking recipe versions:" if not env.lock_file.is_file() else "Lock updated for rebox.toml changes:"
        _print_changes(env.changes, header)
    _build_and_lock(env, force=args.force, workspace=not args.no_workspace, dry_run=args.dry_run)
    return 0


def cmd_outdated(config: UserConfig, args: argparse.Namespace) -> int:
    from .recipes import read_locked
    env = load_env(config, args.name, check_binds=False, refresh_all=True, fetch=not args.no_fetch)
    locked = {name: lock for (_, name), lock in read_locked(env.lock_file).items()}
    print(f"{'recipe':<26} {'locked':<10} {'update to':<10} newest")
    outdated = 0
    for recipe in env.recipes:
        lock = locked.get(recipe.name)
        newest = env.sources[recipe.source].versions(recipe.name)[0]
        old = str(lock.version) if lock else "-"
        changed = lock is None or lock.version != recipe.version or lock.sha256 != recipe.digest
        outdated += changed
        target = str(recipe.version) if changed else "="
        note = "" if newest == recipe.version else "  (excluded by a constraint)"
        print(f"{recipe.source + ':' + recipe.name:<26} {old:<10} {target:<10} {newest}{note}")
    print(f"\n{outdated} recipe(s) can be updated" + (f": rebox update {env.name}" if outdated else ""))
    return 0


def cmd_update(config: UserConfig, args: argparse.Namespace) -> int:
    names = set(args.recipes)
    env = load_env(config, args.name, check_binds=False, refresh=names, refresh_all=not names,
                   fetch=not args.no_fetch)
    unknown = names - {r.name for r in env.recipes}
    if unknown:
        raise ConfigError(f"Not used by '{env.name}': {', '.join(sorted(unknown))}")
    if not env.changes:
        print(f"'{env.name}' is up to date: nothing to rebuild.")
        return 0
    _print_changes(env.changes, f"Updating '{env.name}':")
    if args.dry_run:
        return 0
    if args.no_build:
        from .export import write_lock
        env.def_file.parent.mkdir(parents=True, exist_ok=True)
        print(f"Wrote {write_lock(env)} (the image is rebuilt by the next `rebox build {env.name}`)")
        return 0
    _build_and_lock(env, workspace=False)
    return 0


def cmd_shell(config: UserConfig, args: argparse.Namespace) -> int:
    env = load_env(config, args.name, resolve_recipes=False)
    cmd = build_command(env, shell_argv(env), network_override=args.network)
    return run_command(env, cmd, dry_run=args.dry_run)


def cmd_run(config: UserConfig, args: argparse.Namespace) -> int:
    env = load_env(config, args.name, resolve_recipes=False)
    inner = list(args.command)
    if inner and inner[0] == "--":
        inner = inner[1:]
    if not inner:
        raise ConfigError("No command given, e.g.: rebox run NAME -- python script.py")
    if not args.no_pixi and env.has_recipe("pixi") and (env.workspace / "pixi.toml").is_file():
        inner = ["pixi", "run", "--manifest-path", f"{WORKSPACE_TARGET}/pixi.toml", "--", *inner]
    cmd = build_command(env, inner, network_override=args.network)
    return run_command(env, cmd, dry_run=args.dry_run)


def cmd_lock(config: UserConfig, args: argparse.Namespace) -> int:
    from .export import write_lock
    env = load_env(config, args.name, check_binds=False)
    if env.changes:
        _print_changes(env.changes, "Lock changes:")
    print(f"Wrote {write_lock(env)}")
    return 0


def cmd_export(config: UserConfig, args: argparse.Namespace) -> int:
    from .export import export_env
    env = load_env(config, args.name, check_binds=False)
    out = export_env(env, Path(args.output).resolve())
    print(f"Exported '{env.name}' to {out}")
    print(f"Rebuild it (here or elsewhere) with: rebox register {out} && rebox build {env.name}")
    return 0


def cmd_pack(config: UserConfig, args: argparse.Namespace) -> int:
    from .export import pack_env
    env = load_env(config, args.name, check_binds=False)
    output = Path(args.output or f"{env.name}-bundle.tar").resolve()
    pack_env(env, output, include_home=args.include_home)
    size = output.stat().st_size / 1024 ** 2
    print(f"Bundle written: {output} ({size:.0f} MB)")
    print(f"On the target machine (with rebox installed): rebox unpack {output.name}")
    return 0


def cmd_unpack(config: UserConfig, args: argparse.Namespace) -> int:
    from .export import unpack_bundle
    from . import __version__
    name = check_env_name(args.name) if args.name else None
    if name and name in config.environments():
        raise ConfigError(f"An environment named '{name}' is already registered")
    target, manifest = unpack_bundle(Path(args.bundle).resolve(),
                                     Path(args.directory) if args.directory else None)
    packed_with = manifest.get("rebox_version", "?")
    if packed_with.split(".")[:2] != __version__.split("+")[0].split(".")[:2]:
        print(f"note: bundle made with rebox {packed_with}, unpacked with rebox {__version__}")
    name = name or manifest["environment"]
    print(f"Unpacked environment '{manifest['environment']}' into {target}")
    try:
        config.register(name, target)
    except ConfigError as exc:
        print(f"warning: not registered: {exc}", file=sys.stderr)
        print(f"Next: rebox register {target} --name NEW_NAME")
        return 0
    print(f"Registered as '{name}'. Next: rebox shell {name}")
    return 0


def cmd_container(config: UserConfig, args: argparse.Namespace) -> int:
    from .container import make_container
    env = load_env(config, args.name, check_binds=False)
    notes = make_container(env, output=Path(args.output) if args.output else None, fmt=args.format,
                           push=args.push, tag=args.tag, include_home=args.include_home,
                           authfile=args.authfile)
    for note in notes:
        print(note)
    return 0


def cmd_login(config: UserConfig, args: argparse.Namespace) -> int:
    import getpass
    from .container import login
    username = args.username or input("Username: ")
    if args.password_stdin:
        password = sys.stdin.read().rstrip("\n")
    else:
        password = getpass.getpass("Password or token: ")
    login(args.registry, username=username, password=password, oras=args.oras)
    print(f"Logged in to {args.registry}" + (" (OCI images and oras://)" if args.oras else ""))
    return 0


def cmd_clean(config: UserConfig, args: argparse.Namespace) -> int:
    env = load_env(config, args.name, check_binds=False)
    clean(env, all_state=args.all)
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rebox", description="rebox (research sandbox): rootless Apptainer + Pixi sandboxes")
    p.add_argument("--version", action="version", version=f"rebox {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create the user configuration (defaults.toml, recipes/); "
                       "done automatically on first use")
    s.add_argument("--force", action="store_true",
                   help="recreate defaults.toml (the current one is kept as defaults.toml.bak)")
    s.add_argument("--examples", metavar="DIR", nargs="?", const="rebox-examples",
                   help="also create the example environments in DIR (default: ./rebox-examples)")
    s.add_argument("--display", action=argparse.BooleanOptionalAction, default=None,
                   help="enable display access by default (default: if a display is found)")
    s.add_argument("--gpu", action=argparse.BooleanOptionalAction, default=None,
                   help="enable GPU access by default (default: if a GPU is found)")
    s.set_defaults(func=cmd_init, needs_config=False)

    sub.add_parser("list", help="list recipe directories, recipes (all versions) and environments"
                   ).set_defaults(func=cmd_list)

    s = sub.add_parser("sources", help="show recipe sources")
    s.add_argument("--fetch", action="store_true", help="fetch git sources first")
    s.set_defaults(func=cmd_sources)

    s = sub.add_parser("new", help="create and register a new environment")
    s.add_argument("name", help="name of the environment")
    s.add_argument("recipes", nargs="*", help="recipes to install (besides default recipes)")
    s.add_argument("-p", "--path", help="environment directory (default: ./NAME)")
    s.add_argument("-d", "--description")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("register", help="register an existing environment directory (e.g. an export)")
    s.add_argument("directory")
    s.add_argument("--name", help="name of the environment (default: its `name` key or directory name)")
    s.set_defaults(func=cmd_register)

    s = sub.add_parser("remove", aliases=["rm", "unregister"],
                       help="remove an environment from the list (with --delete, also delete its directory)")
    s.add_argument("name", help="registered name of the environment")
    s.add_argument("--delete", action="store_true",
                   help="also delete the environment directory (workspace, image, persistent home)")
    s.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("migrate", help="import a project made by rebox < 0.6 (rebox-defaults.toml, envs/)")
    s.add_argument("directory", nargs="?", default=".")
    s.set_defaults(func=cmd_migrate, create_config=False)  # imports the project's defaults

    s = sub.add_parser("show", help="show the resolved configuration")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("--definition", action="store_true", help="also print the Apptainer .def file")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("build", help="build the image and install the workspace Pixi environment")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("--force", action="store_true", help="rebuild even if up to date")
    s.add_argument("--no-workspace", action="store_true", help="skip `pixi install` in the workspace")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_build)

    for name, func, help_ in (("shell", cmd_shell, "open an interactive shell in the sandbox"),
                              ("run", cmd_run, "run a command in the sandbox")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("name")
        s.add_argument("--network", choices=["none", "host", "allowlist"], help="override the network setting")
        s.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
        if name == "run":
            s.add_argument("--no-pixi", action="store_true", help="do not wrap the command in `pixi run`")
            s.add_argument("command", nargs="*", help="command to run, after --")
        s.set_defaults(func=func)

    s = sub.add_parser("lock", help="resolve recipe versions into the environment's rebox.lock.toml (no build)")
    s.add_argument("name", help=ENV_HELP)
    s.set_defaults(func=cmd_lock)

    s = sub.add_parser("outdated", help="show recipes with newer versions")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("--no-fetch", action="store_true", help="do not fetch git sources")
    s.set_defaults(func=cmd_outdated)

    s = sub.add_parser("update", help="move recipes to their newest allowed versions and rebuild the image")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("recipes", nargs="*", help="recipes to update (default: all)")
    s.add_argument("--dry-run", action="store_true", help="only show what would change")
    s.add_argument("--no-build", action="store_true", help="update the lock file only")
    s.add_argument("--no-fetch", action="store_true", help="do not fetch git sources")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("export", help="export a standalone, reproducible configuration")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("-o", "--output", required=True, help="output directory")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("pack", help="create an offline bundle (configuration, image, Pixi workspace)")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("-o", "--output", help="output tarball (.tar or .tar.gz)")
    s.add_argument("--include-home", action="store_true",
                   help="include the persistent home directory (may contain secrets)")
    s.set_defaults(func=cmd_pack)

    s = sub.add_parser("unpack", help="unpack a bundle made by `rebox pack` (no network needed)")
    s.add_argument("bundle", help="bundle tarball")
    s.add_argument("directory", nargs="?", help="target directory (default: ./<bundle name>)")
    s.add_argument("--name", help="register the environment under this name (default: its packed name)")
    s.set_defaults(func=cmd_unpack)

    s = sub.add_parser("container", help="turn the whole environment (image + installed workspace) into a "
                       "container file (SIF, Docker or OCI archive) or push it to a registry")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("-o", "--output", help="output file: .sif (Apptainer), .tar (Docker archive, also "
                   "for pcocc), .oci.tar (OCI archive)")
    s.add_argument("--format", help="sif, docker-archive or oci-archive (aliases: apptainer, docker, "
                   "pcocc, podman, oci); default: from the output file name")
    s.add_argument("--push", metavar="REFERENCE",
                   help="push to a registry: REGISTRY/REPOSITORY[:TAG] for an OCI image (Docker Hub, "
                   "ghcr.io, registry.gitlab.com, quay.io, a Forgejo/Gitea host...), or oras://... "
                   "for the SIF file")
    s.add_argument("--tag", help="image tag in archives (default: the tag of --push, or latest)")
    s.add_argument("--include-home", action="store_true",
                   help="include the persistent home directory (may contain secrets)")
    s.add_argument("--authfile", help="credentials file for --push (default: the one of `rebox login`)")
    s.set_defaults(func=cmd_container)

    s = sub.add_parser("login", help="store the credentials of a container registry (for container --push)")
    s.add_argument("registry", help="e.g. docker.io, ghcr.io, registry.gitlab.com, quay.io, codeberg.org")
    s.add_argument("-u", "--username")
    s.add_argument("--password-stdin", action="store_true", help="read the password or token from stdin")
    s.add_argument("--oras", action="store_true", help="also log Apptainer in, for oras:// pushes")
    s.set_defaults(func=cmd_login)

    s = sub.add_parser("clean", help="remove the built image")
    s.add_argument("name", help=ENV_HELP)
    s.add_argument("--all", action="store_true", help="also remove the persistent home")
    s.set_defaults(func=cmd_clean)
    return p


def _expose_environment_tools() -> None:
    """Make apptainer, mksquashfs, git... of rebox's own environment reachable.

    With `pixi global install rebox`, only the `rebox` command is exposed; the
    tools it runs live next to the Python interpreter.
    """
    bindir = str(Path(sys.prefix) / "bin")
    path = os.environ.get("PATH", "")
    if bindir not in path.split(os.pathsep):
        os.environ["PATH"] = bindir + (os.pathsep + path if path else "")


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(line_buffering=True)
    _expose_environment_tools()
    args = parser().parse_args(argv)
    try:
        if not getattr(args, "needs_config", True):
            return args.func(args)
        from .init import ensure_config
        config = UserConfig.default()
        if getattr(args, "create_config", True):
            for note in ensure_config(config):
                print(f"note: {note}", file=sys.stderr)
        return args.func(config, args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"error: command failed ({exc.returncode}): {shlex.join(map(str, exc.cmd))}", file=sys.stderr)
        return exc.returncode or 1
    except KeyboardInterrupt:
        return 130
