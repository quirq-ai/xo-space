"""Print host directories the Docker installer should expose to the runtime.

The installer asks the image for this list instead of hardcoding backend
names or paths. Agents contribute required state homes from manifests.
"""

from __future__ import annotations

from pathlib import Path

from services.cowork_agent.registry.agent_registry import all_agents


def runtime_mounts() -> list[tuple[str, str, bool]]:
    container_home = Path.home().resolve()
    paths: set[Path] = set()

    def add(path: Path) -> None:
        paths.add(path.expanduser().resolve())

    for manifest in all_agents():
        add(manifest.home_dir)
        setup = manifest.raw.get("runtime_setup") or {}
        for raw_path in setup.get("extra_mounts") or []:
            if isinstance(raw_path, str) and raw_path.strip():
                add(Path(raw_path))

    mounts: list[tuple[str, str, bool]] = []
    for destination in sorted(paths, key=str):
        try:
            relative = destination.relative_to(container_home)
        except ValueError:
            continue
        if not relative.parts:
            continue
        mounts.append((relative.as_posix(), str(destination), True))
    return mounts


if __name__ == "__main__":
    for relative_path, container_path, required in runtime_mounts():
        print(f"{relative_path}\t{container_path}\t{int(required)}")
