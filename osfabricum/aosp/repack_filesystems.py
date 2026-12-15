"""Rebuild EROFS filesystems within one fakeroot process tree."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from osfabricum.aosp.repack_apks import ASSETS

REMOVED = {
    "product": (
        "app/Calendar",
        "app/Camera2",
        "app/DeskClock",
        "app/Gallery2",
        "app/Music",
        "app/Browser2",
        "app/webview",
        "app/QuickSearchBox",
        "app/LatinIME",
        "app/messaging",
        "etc/permissions/com.android.imsserviceentitlement.xml",
        "priv-app/Contacts",
        "priv-app/Dialer",
        "priv-app/ImsServiceEntitlement",
    ),
    "system": (
        "system/apex/com.android.cellbroadcast.apex",
        "system/app/CarrierDefaultApp",
        "system/app/SimAppDialog",
        "system/app/PrintSpooler",
        "system/priv-app/CellBroadcastLegacyApp",
        "system/priv-app/ContactsPicker",
        "system/priv-app/DeviceAsWebcam",
        "system/priv-app/TelephonyProvider",
        "system/priv-app/TeleService",
        "system/app/Stk",
        "system/bin/logcat",
        "system/bin/logcatd",
        "system/etc/init/logcatd.rc",
        "system/etc/permissions/android.software.webview.xml",
    ),
    "system_ext": (
        "etc/permissions/com.android.carrierconfig.xml",
        "etc/permissions/privapp-permissions_com.android.telephony.qns.xml",
        "etc/sysconfig/android.telephony.satellite.xml",
        "priv-app/CarrierConfig",
        "priv-app/CFSatelliteService",
        "priv-app/Launcher3QuickStep",
        "priv-app/QualifiedNetworksService",
    ),
}


def _extract(image: Path, tree: Path) -> None:
    subprocess.run(["fsck.erofs", "--xattrs", f"--extract={tree}", str(image)], check=True)


def _add_file(source: Path, destination: Path) -> None:
    label = b"u:object_r:system_file:s0\0"
    if not destination.parent.exists():
        destination.parent.mkdir()
        os.setxattr(destination.parent, "security.selinux", label)
    shutil.copyfile(source, destination)
    destination.chmod(0o644)
    os.setxattr(destination, "security.selinux", label)


def rebuild(directory: Path, workers: str) -> None:
    for name, excluded in REMOVED.items():
        image = directory / "original" / f"{name}.img"
        output = directory / "final" / f"{name}.img"
        tree = directory / f"tree-{name}"
        _extract(image, tree)
        for item in excluded:
            path = tree / item
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            print(f"Removed {name}/{item}", flush=True)
        if name == "product":
            _add_file(directory / "home.apk", tree / "app/OsfabricumHome/OsfabricumHome.apk")
            _add_file(directory / "framework.apk", tree / "overlay/osfabricum-framework.apk")
            _add_file(ASSETS / "black-wallpaper.png", tree / "etc/osfabricum-wallpaper.png")
            _add_file(ASSETS / "minimal-init.rc", tree / "etc/init/osfabricum-lite.rc")
            _add_file(ASSETS / "osfabricum-zram.fstab", tree / "etc/osfabricum-zram.fstab")
        elif name == "system":
            _add_file(
                ASSETS / "no-telephony.xml",
                tree / "system/etc/sysconfig/osfabricum-no-telephony.xml",
            )
            with (tree / "system/build.prop").open("a") as props:
                props.write(
                    "\nro.config.low_ram=true\n"
                    "ro.radio.noril=true\n"
                    "debug.sf.nobootanimation=1\n"
                    "ro.config.wallpaper=/product/etc/osfabricum-wallpaper.png\n"
                )
        info = subprocess.check_output(["dump.erofs", "-s", str(image)], text=True)
        uuid = next(line.split()[-1] for line in info.splitlines() if "Filesystem UUID:" in line)
        subprocess.run(
            [
                "mkfs.erofs",
                "-d1",
                "-zlz4hc,level=9",
                "-C262144",
                f"--workers={workers}",
                "-U",
                uuid,
                "-T",
                "1230768000",
                str(output),
                str(tree),
            ],
            check=True,
        )
        verified = directory / f"verify-{name}"
        _extract(output, verified)
        for path in excluded:
            if (verified / path).exists():
                raise ValueError(f"An excluded path is still present in {name}: {path}")
        shutil.rmtree(verified)


if __name__ == "__main__":
    rebuild(Path(sys.argv[1]), sys.argv[2])
