# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
import shlex

from lisa.util import LisaException

SUPPORTED_DISTROS = (
    "ubuntu",
    "debian",
    "rhel",
    "sles",
    "sles_sap",
    "ol",
    "almalinux",
    "rocky",
)


def validate_kernel_request(value: str) -> str:
    value = value.strip()
    if value.lower() in ("", "default"):
        return ""
    if not re.fullmatch(
        r"(?:latest_[0-9]+\.[0-9]+|[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9.+_-]*)"
        r"(?:-azure|-generic|-cloud-amd64|-amd64|-default|-uek)?",
        value,
    ):
        raise LisaException(
            "asr_required_kernel must be default, an exact kernel release, "
            "or latest_<major.minor> with an optional kernel flavor"
        )
    return value


def kernel_install_script(distro: str, requested: str) -> str:
    if distro not in SUPPORTED_DISTROS:
        raise LisaException(f"Kernel preparation is not implemented for {distro}")
    requested = validate_kernel_request(requested)
    if not requested:
        raise LisaException("Kernel preparation requires an explicit kernel")
    return (
        f"distro={shlex.quote(distro)}\nrequested={shlex.quote(requested)}\n"
        + _INSTALL_SCRIPT
    )


_INSTALL_SCRIPT = r"""
set -euo pipefail
export LC_ALL=C
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
current=$(uname -r)
log=/var/log/lisa-asr-kernel.log
exec 3>&1
exec >> "$log" 2>&1
trap 'status=$?; if [ "$status" -ne 0 ]; then tail -n 25 "$log" >&3; fi' EXIT
flavor=
case "$distro" in
    ubuntu) flavor=azure ;;
    debian) flavor=cloud-amd64 ;;
    sles|sles_sap) flavor=azure ;;
esac
case "$distro:$requested" in
    ubuntu:*-azure|sles:*-azure|sles_sap:*-azure) flavor=azure ;;
    ubuntu:*-generic) flavor=generic ;;
    debian:*-cloud-amd64) flavor=cloud-amd64 ;;
    debian:*-amd64) flavor=amd64 ;;
    sles:*-default|sles_sap:*-default) flavor=default ;;
esac
version=$requested
if [ -n "$flavor" ]; then version=${version%-$flavor}; fi
case "$distro:$version" in ol:latest_*-uek) version=${version%-uek} ;; esac
series=
case "$version" in latest_*) series=${version#latest_} ;; esac
target=
package=
case "$distro" in
    ubuntu|debian)
        export DEBIAN_FRONTEND=noninteractive
        if [ -z "$series" ]; then
            target=$version-$flavor
        fi
        if [ "$target" != "$current" ]; then
            apt-get -o DPkg::Lock::Timeout=120 update
            if [ -n "$series" ]; then
                candidates=$(apt-cache search --names-only "^linux-image-$series[.-]")
                target=$(printf '%s\n' "$candidates" | awk '{print $1}' |
                    while read -r name; do
                        release=${name#linux-image-}
                        case "$release" in
                            "$series".*-"$flavor"|"$series"-*-"$flavor")
                                printf '%s\n' "$release" ;;
                        esac
                    done | sort -V | tail -n 1)
            fi
            test -n "$target"
            apt-get -o DPkg::Lock::Timeout=120 -y install "linux-image-$target"
        fi
        ;;
    sles|sles_sap)
        package=kernel-$flavor
        if [ -z "$series" ] && [ "$version-$flavor" = "$current" ]; then
            target=$current
        else
            zypper --non-interactive refresh
            available=$(zypper --non-interactive search -s --match-exact "$package")
            package_version=$(printf '%s\n' "$available" |
                awk -F '|' -v name="$package" '
                    {for (i=1; i<=NF; i++) gsub(/^[ \t]+|[ \t]+$/, "", $i)}
                    $2 == name && $5 == "x86_64" {print $4}' |
                while read -r candidate; do
                    if [ -n "$series" ]; then
                        case "$candidate" in "$series".*|"$series"-*)
                            printf '%s\n' "$candidate" ;; esac
                    else
                        case "$candidate" in "$version"|"$version".*)
                            printf '%s\n' "$candidate" ;; esac
                    fi
                done | sort -V | tail -n 1)
            test -n "$package_version"
            zypper --non-interactive install --oldpackage "$package=$package_version"
            files=$(rpm -ql "$package-$package_version")
            target=$(printf '%s\n' "$files" |
                sed -n 's|^/boot/vmlinuz-||p' |
                grep -- "-$flavor$" | sort -u)
            test -n "$target"
            if [ -z "$series" ]; then test "$target" = "$version-$flavor"; fi
        fi
        ;;
    rhel|ol|almalinux|rocky)
        package=kernel
        case "$requested" in *uek*) package=kernel-uek ;; esac
        version=${version%.x86_64}
        target=$version.x86_64
        if [ "$target" != "$current" ]; then
            if [ -n "$series" ]; then
                available=$(yum -q --showduplicates list "$package")
                version=$(printf '%s\n' "$available" |
                    awk -v name="$package.x86_64" '$1 == name {print $2}' |
                    while read -r candidate; do
                        case "$candidate" in "$series".*|"$series"-*)
                            printf '%s\n' "$candidate" ;; esac
                    done | sort -V | tail -n 1)
                test -n "$version"
                target=$version.x86_64
            fi
            yum -y install "$package-$version.x86_64"
        fi
        ;;
esac
test -n "$target"
test -f "/boot/vmlinuz-$target"
test -d "/lib/modules/$target"
case "$target" in *'
'*) echo "Ambiguous kernel selection"; exit 1 ;; esac
case "$distro" in
    rhel|ol|almalinux|rocky)
        grubby --set-default "/boot/vmlinuz-$target"
        test "$(grubby --default-kernel)" = "/boot/vmlinuz-$target"
        ;;
    *)
        if [ "$distro" = ubuntu ] || [ "$distro" = debian ]; then
            config=/boot/grub/grub.cfg
            update-grub
        else
            config=/boot/grub2/grub.cfg
            grub2-mkconfig -o "$config"
        fi
        entry=$(awk -F "'" -v kernel="$target" '
            /^[[:space:]]*submenu / {submenu=$2}
            /^[[:space:]]*menuentry / {
                needle="with Linux " kernel
                start=index($2, needle)
                rest=substr($2, start + length(needle))
                if (start && (rest == "" || rest ~ /^[ ,)]/) &&
                    !index($2, "recovery mode")) {
                    if (submenu != "") printf "%s>", submenu
                    print $2
                    exit
                }
            }' "$config")
        test -n "$entry"
        if [ "$distro" = ubuntu ] || [ "$distro" = debian ]; then
            mkdir -p /etc/default/grub.d
            defaults=/etc/default/grub.d/99-lisa-asr-kernel.cfg
            printf 'GRUB_DEFAULT="%s"\nGRUB_FORCE_PARTUUID=""\n' \
                "$entry" > "$defaults"
            update-grub
        else
            printf '\nGRUB_DEFAULT="%s"\n' "$entry" >> /etc/default/grub
            grub2-mkconfig -o "$config"
        fi
        ;;
esac
printf 'LISA_ASR_KERNEL=%s\n' "$target" >&3
"""
