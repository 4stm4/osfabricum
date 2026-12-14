"""AOSP targets supported by the image pipeline."""

BOOT_SCHEME = "cuttlefish"
WORKER_TAG = "build:aosp"
MANIFEST = "https://android.googlesource.com/platform/manifest"
BRANCH = "android-latest-release"
PRODUCTS = {
    "aarch64": "aosp_cf_arm64_phone_pgagnostic",
    "x86_64": "aosp_cf_x86_64_only_phone",
}
BUILD_STEP = "aosp.build"


def lunch_target(product: str) -> str:
    return f"{product}-aosp_current-userdebug"
