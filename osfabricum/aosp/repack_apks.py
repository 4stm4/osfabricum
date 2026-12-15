"""Build the small native home app and the default settings overlay."""

import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

ASSETS = Path(__file__).with_name("repack_overlays")
SDK = Path("/opt/osfabricum/android")
FRAMEWORK_RES = "/usr/share/android-framework-res/framework-res.apk"


def build(directory: Path, avb_key: Path) -> None:
    def run(*args: str | Path) -> None:
        subprocess.run(args, check=True)

    key = directory / "overlay-key.pk8"
    run("openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER", "-in", avb_key, "-out", key)
    cert = ASSETS / "aosp-test-overlay-cert.pem"
    framework = directory / "framework.zip"
    run("aapt2", "compile", "--dir", ASSETS / "framework/res", "-o", framework)
    classes = directory / "classes"
    classes.mkdir()
    run(
        "javac",
        "--release",
        "8",
        "-cp",
        SDK / "android.jar",
        "-d",
        classes,
        ASSETS / "home/HomeActivity.java",
    )
    run(
        "java",
        "-Xmx384m",
        "-cp",
        SDK / "r8.jar",
        "com.android.tools.r8.D8",
        "--min-api",
        "23",
        "--lib",
        SDK / "android.jar",
        "--output",
        directory,
        classes / "org/osfabricum/lite/home/HomeActivity.class",
    )

    for name, resources in (("framework", (framework,)), ("home", ())):
        unsigned = directory / f"{name}-unsigned.apk"
        run(
            "aapt2",
            "link",
            "-I",
            FRAMEWORK_RES,
            "--manifest",
            ASSETS / name / "AndroidManifest.xml",
            "--no-resource-deduping",
            "--no-resource-removal",
            "-o",
            unsigned,
            *resources,
        )
        if name == "home":
            with ZipFile(unsigned, "a") as apk:
                apk.write(directory / "classes.dex", "classes.dex")
        output = directory / f"{name}.apk"
        run("apksigner", "sign", "--key", key, "--cert", cert, "--out", output, unsigned)
        run("apksigner", "verify", output)


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
