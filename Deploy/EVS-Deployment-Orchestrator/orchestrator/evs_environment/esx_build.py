# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Choose the ESXi build for a VCF version. Pure: no AWS calls, no imports.

The one rule both the deploy preflight and phase 2 host creation apply: VCF
X.Y.Z needs an ESXi X.Y.Z build, because the VCF Installer rejects a host from
another release (for example ESXi 9.1.1 with VCF 9.1.0) at spec validation.
The orchestrator loads this file by path, before phase 2 is on sys.path, so it
must stay free of other project imports.
"""


class EsxBuildError(ValueError):
    """No usable ESXi build for the requested VCF version."""


def release_prefix(target_version: str) -> str:
    """The build prefix a VCF version needs: 'ESXi-9.1.0.' for '9.1.0' or '9.1.0.0'.

    A two-part version ('9.1') matches any patch of that release.
    """
    parts = str(target_version).strip().split(".")
    if len(parts) >= 3:
        return f"ESXi-{parts[0]}.{parts[1]}.{parts[2]}."
    if len(parts) == 2:
        return f"ESXi-{parts[0]}.{parts[1]}."
    return f"ESXi-{target_version}"


def check_release(build: str, target_version: str) -> None:
    """Raise EsxBuildError if ``build`` is not from ``target_version``'s release."""
    prefix = release_prefix(target_version)
    if not build.startswith(prefix):
        raise EsxBuildError(
            f"ESXi build '{build}' is not from the VCF {target_version} release "
            f"(it needs a build starting '{prefix}'): the VCF Installer rejects "
            f"a host from another release. Pin a matching build, or remove the "
            f"pin to pick the newest one for VCF {target_version}."
        )


def _sort_key(build: str) -> tuple[int, ...]:
    """Sort on the full numeric version, so 9.0.2.50 ranks above 9.0.1.100.

    A non-numeric segment counts as 0, so an unexpected string sorts last
    instead of raising.
    """
    key = []
    for segment in build.removeprefix("ESXi-").split("."):
        try:
            key.append(int(segment))
        except ValueError:
            key.append(0)
    return tuple(key)


def select_build(builds: list[str], target_version: str, pinned: str | None = None) -> str:
    """The ESXi build to use: ``pinned`` if it is valid, else the newest match.

    ``builds`` are the builds EVS offers for the instance type. A pin must be
    offered and from ``target_version``'s release; without one, the newest
    offered build of that release wins.
    """
    if pinned:
        if pinned not in builds:
            raise EsxBuildError(
                f"ESXi build '{pinned}' is not offered for this instance type. "
                f"Builds offered: {builds}."
            )
        check_release(pinned, target_version)
        return pinned
    prefix = release_prefix(target_version)
    matching = sorted((b for b in builds if b.startswith(prefix)), key=_sort_key, reverse=True)
    if not matching:
        raise EsxBuildError(f"No ESXi version matching '{prefix}*'. Available: {builds}.")
    return matching[0]


def offered_releases(builds: list[str]) -> list[str]:
    """The VCF releases (X.Y.Z) that ``builds`` has an ESXi build for."""
    return sorted({
        ".".join(b.removeprefix("ESXi-").split(".")[:3])
        for b in builds if b.startswith("ESXi-")
    })
