"""Check whether the worker can execute a resolved plan."""

from osfabricum.packaging import registry
from osfabricum.resolver.plan import BuildPlan


def build_blockers(
    plan: BuildPlan, *, skip_image: bool = False, has_boot_image: bool = False
) -> list[str]:
    errors: list[str] = []
    unavailable = sorted(
        {
            pkg.name
            for pkg in plan.packages
            if not pkg.artifact_id and registry.get(pkg.name) is None
        }
    )
    if unavailable:
        errors.append(f"packages have no artifact or registered builder: {', '.join(unavailable)}")
    if not skip_image:
        if plan.boot_scheme != "rpi-firmware":
            errors.append(
                f"disk image composition does not support boot scheme {plan.boot_scheme!r}"
            )
        if plan.kernel is None and not has_boot_image:
            errors.append("bootable image requires a kernel or an explicit Image boot file")
    return errors
