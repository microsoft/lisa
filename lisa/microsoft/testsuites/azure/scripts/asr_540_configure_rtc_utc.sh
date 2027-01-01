#!/bin/bash
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

set -eu
[ "$(id -u)" -eq 0 ] || { echo "RTC configuration requires root"; exit 1; }
command -v timedatectl >/dev/null
local_rtc=$(timedatectl show --property=LocalRTC --value)
if [ "$local_rtc" = yes ]; then
    timedatectl set-local-rtc 0
fi
[ "$(timedatectl show --property=LocalRTC --value)" = no ] ||
    { echo "Hardware clock is not configured for UTC"; exit 1; }
if [ -f /etc/adjtime ]; then
    [ "$(tail -n 1 /etc/adjtime)" = UTC ] ||
        { echo "/etc/adjtime does not indicate UTC"; exit 1; }
fi
echo "LISA_ASR_RTC=UTC"
if ! command -v chronyc >/dev/null; then
    echo "WARNING: chronyc unavailable; system clock synchronization unverified"
elif ! systemctl is-active --quiet chronyd && ! systemctl start chronyd; then
    echo "WARNING: chronyd unavailable; system clock synchronization unverified"
elif systemctl is-active --quiet chronyd; then
    if ! chronyc makestep; then
        echo "WARNING: chronyc makestep failed"
    fi
    if chronyc waitsync 60 0.5; then
        echo "LISA_ASR_CLOCK_SYNCHRONIZED=yes"
    else
        chronyc tracking || true
        chronyc sources -v || true
        echo "WARNING: system clock synchronization unconfirmed after 10 minutes"
    fi
else
    echo "WARNING: chronyd inactive; system clock synchronization unverified"
fi
