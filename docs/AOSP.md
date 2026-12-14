# AOSP for Cuttlefish

In the Build Wizard, select **aosp** and a profile. The wizard selects the
matching Cuttlefish board.

| Profile | Board | Product | Worker tags |
| --- | --- | --- | --- |
| `cuttlefish-arm64-userdebug` | `cuttlefish-arm64` | `aosp_cf_arm64_phone_pgagnostic` | `arch:aarch64,build:aosp` |
| `cuttlefish-userdebug` | `cuttlefish-x86_64` | `aosp_cf_x86_64_only_phone` | `arch:x86_64,build:aosp` |

Both profiles use the Android build system and the upstream
`android-latest-release` manifest. The build records the resolved manifest
revisions in its downloadable bundle.

## Worker

Run the worker on Linux with the matching architecture and the
[AOSP build prerequisites](https://source.android.com/docs/setup/start/requirements).
For ARM64, see the [native ARM64 Cuttlefish build instructions](https://source.android.com/docs/core/architecture/16kb-page-size/getting-started-cf-arm64-pgagnostic).
Install the [Repo launcher](https://source.android.com/docs/setup/download).
Set up the worker account's Git identity before the first source sync.
Place `OSFABRICUM_AOSP_WORK_DIR` on a local filesystem with room for the checkout,
the incremental build, and the distribution archives.

Install the same OSFabricum checkout on the worker, with the `postgres` extra.
Configure `OSFABRICUM_DB_URL` for the OSFabricum PostgreSQL database and set
`[store].root` in the worker's TOML settings to a mount of the controller's
artifact store. Both hosts must see the same files under that store. On rpi5,
use the backing volume mounted at the API container's `[store].root`.

```sh
export OSFABRICUM_AOSP_WORK_DIR=/srv/aosp
osfabricum-worker --config /etc/osfabricum/worker.toml \
  --worker-id cuttlefish-arm-01 --kinds build.run --tags arch:aarch64,build:aosp
```

## Download and boot

Open the successful build's card and select **Download bundle**. On a matching
Linux VM host with KVM and the
[Cuttlefish host packages](https://source.android.com/docs/devices/cuttlefish/get-started),
extract the bundle into a fresh directory. Run the tools that are included in
the bundle with its Android images.

```sh
mkdir cuttlefish-run
cd cuttlefish-run
tar -xf /path/to/aosp-cuttlefish-aarch64-BUILD.tar
tar -xzf cvd-host_package.tar.gz
unzip images.zip
HOME="$PWD" ./bin/launch_cvd --daemon
./bin/adb devices
./bin/adb shell getprop sys.boot_completed
```

A completed Android boot reports `1`. With multiple Android devices connected,
pass the instance serial from `adb devices` as `adb -s SERIAL`.

On Raspberry Pi 5, the
[Android CI ARM64 build 17174557](https://ci.android.com/builds/submitted/17174557/aosp_cf_arm64_only_phone-userdebug/latest)
booted to `sys.boot_completed=1` with two vCPUs and 3 GiB of guest memory.
The isolated Docker test passed `/dev/kvm` into the container and used
`--vm_manager=crosvm --vhost_user_vsock=true --enable_sandbox=false
--enable_tap_devices=false --start_webrtc=false --gpu_mode=guest_swiftshader`.
This run used the published CI images and their matching host package.
