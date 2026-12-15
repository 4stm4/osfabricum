"""AOSP targets supported by the image pipeline."""

BOOT_SCHEME = "cuttlefish"
WORKER_TAG = "build:aosp"
MANIFEST = "https://android.googlesource.com/platform/manifest"
BRANCH = "android-latest-release"
PRODUCTS = {
    "aarch64": "aosp_cf_arm64_phone_pgagnostic",
    "x86_64": "aosp_cf_x86_64_only_phone",
}
LITE_PRODUCT = "osfabricum_cf_arm64_lite"
BUILD_STEP = "aosp.build"
REPACK_VARIANT = "lite-repack"
REPACK_STEP = "aosp.repack"
REPACK_WORKER_TAG = "build:aosp-repack"
REPACK_BASE_BUILD = "17174557"
REPACK_INPUTS = {
    "images.zip": "2e28335423abb020bba47a8c2f3836e59151e7dd0e56a727b58c4680f0e1c538",
    "cvd-host_package.tar.gz": "9ed4d0968e8710300d2aef3c7b3d73228528a517e13956c4082ae77f732b9b1b",
    "aosp-testkey-rsa4096.pem": "6a224754880a57ab9cbd308267cd157d94cf05a1c8cb851aec4090e045d24121",
}


def product_for(arch: str, variant: object = None) -> str | None:
    if variant is None:
        return PRODUCTS.get(arch)
    if variant == "lite" and arch == "aarch64":
        return LITE_PRODUCT
    return None


def lunch_target(product: str) -> str:
    return f"{product}-aosp_current-userdebug"
