"""Check whether the worker can execute a resolved plan."""

from dataclasses import dataclass
from typing import Literal

from osfabricum import aosp
from osfabricum.packaging import registry
from osfabricum.resolver.plan import BuildPlan


@dataclass(frozen=True)
class BuildBlocker:
    field: Literal["packages", "board", "kernel"]
    message: str


def build_blockers(
    plan: BuildPlan, *, skip_image: bool = False, has_boot_image: bool = False
) -> list[BuildBlocker]:
    if plan.boot_scheme == aosp.BOOT_SCHEME:
        if plan.arch not in aosp.PRODUCTS:
            return [
                BuildBlocker("board", f"Cuttlefish does not support architecture {plan.arch!r}")
            ]
        if plan.profile_inputs.get("build_system") != "aosp":
            return [BuildBlocker("board", "The Cuttlefish target requires an AOSP profile")]
        variant = plan.profile_inputs.get("aosp_variant")
        supported = (
            plan.arch == "aarch64"
            if variant == aosp.REPACK_VARIANT
            else aosp.product_for(plan.arch, variant) is not None
        )
        if not supported:
            return [
                BuildBlocker("board", f"Unsupported Cuttlefish variant {variant!r} for {plan.arch}")
            ]
        if skip_image or has_boot_image:
            return [BuildBlocker("board", "AOSP always builds and packages its own boot images")]
        return []
    errors: list[BuildBlocker] = []
    unavailable = sorted(
        {
            pkg.name
            for pkg in plan.packages
            if not pkg.artifact_id and registry.get(pkg.name) is None
        }
    )
    if unavailable:
        errors.append(
            BuildBlocker(
                "packages",
                f"Packages have no artifact or registered builder: {', '.join(unavailable)}",
            )
        )
    if not skip_image:
        if plan.boot_scheme != "rpi-firmware":
            errors.append(
                BuildBlocker(
                    "board",
                    f"Disk image composition does not support boot scheme {plan.boot_scheme!r}",
                )
            )
        if plan.kernel is None and not has_boot_image:
            errors.append(
                BuildBlocker(
                    "kernel", "A bootable image requires a kernel or an explicit Image boot file"
                )
            )
    return errors
