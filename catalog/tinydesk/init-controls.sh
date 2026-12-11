#!/bin/sh
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
mkdir -p /run/tinydesk /run/dbus /var/lib/dbus
chmod 700 /run/tinydesk
# Register input devices for libinput before the X server starts.
if /usr/lib/systemd/systemd-udevd --daemon > /run/tinydesk/udev.log 2>&1; then
    /usr/bin/udevadm trigger --type=devices --subsystem-match=input --action=add
    /usr/bin/udevadm settle --timeout=5
fi

printf 'nameserver 127.0.0.1\n' > /etc/resolv.conf

# A Pi has no real-time clock. Preserve a useful initial date until NTP syncs.
if [ "$(date +%Y)" -lt "$(cat /usr/share/tinydesk/build-year)" ]; then
    date -u -s "$(cat /usr/share/tinydesk/build-date)" >/dev/null 2>&1
fi

/usr/bin/nanodns --config /etc/tinydesk/nanodns.conf > /run/tinydesk/dns.log 2>&1 &

wifi_config=/etc/tinydesk/wpa.conf
wifi_state=/var/lib/tinydesk
mkdir -p "$wifi_state"
if mount -t ext4 -o rw,nodev,nosuid,noexec LABEL=TINYDESK_STATE "$wifi_state"; then
    chmod 700 "$wifi_state"
    if [ -f "$wifi_state/wpa.conf" ] ||
        (umask 077; sed 's/^update_config=0$/update_config=1/' "$wifi_config" \
            > "$wifi_state/wpa.conf.tmp" && mv "$wifi_state/wpa.conf.tmp" "$wifi_state/wpa.conf")
    then
        if chmod 600 "$wifi_state/wpa.conf"; then
            wifi_config="$wifi_state/wpa.conf"
        fi
    fi
fi

(
    for driver in brcmfmac hci_uart btusb snd_bcm2835 snd_usb_audio cdc_ether rndis_host; do
        /usr/sbin/modprobe "$driver"
    done
) > /run/tinydesk/drivers.log 2>&1 &

(
    /usr/bin/dbus-uuidgen --ensure=/var/lib/dbus/machine-id &&
        /usr/bin/dbus-daemon --system --fork &&
        exec /usr/libexec/bluetooth/bluetoothd -n
) > /run/tinydesk/bluetooth.log 2>&1 &

(
    # Match hotplugged adapters by their presence in sysfs. Each
    # interface keeps its own lease.
    while :; do
        for net in /sys/class/net/*; do
            [ -e "$net" ] || continue
            nic=${net##*/}
            [ "$nic" = lo ] && continue
            if [ -d "$net/wireless" ] || [ -e "$net/phy80211" ]; then
                if [ ! -S "/run/wpa_supplicant/$nic" ]; then
                    (umask 077; /usr/sbin/wpa_supplicant -B -i "$nic" -c "$wifi_config")
                fi
            fi
            pidfile="/run/tinydesk/$nic.pid"
            [ ! -s "$pidfile" ] || ! kill -0 "$(cat "$pidfile")" 2>/dev/null || continue
            /usr/bin/nanodhcp client "$nic" --dns-file "/run/tinydesk/$nic.dns" \
                > "/run/tinydesk/$nic.dhcp.log" 2>&1 &
            printf '%s\n' "$!" > "$pidfile"
        done
        tmp=/run/tinydesk/upstream.tmp
        : > "$tmp"
        for lease in /run/tinydesk/*.dns; do
            [ -f "$lease" ] && cat "$lease" >> "$tmp"
        done
        mv -f "$tmp" /run/tinydesk/upstream
        sleep 2
    done
) > /run/tinydesk/network.log 2>&1 &
