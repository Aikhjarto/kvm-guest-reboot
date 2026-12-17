#!/bin/sh
# guest-detect.sh - part of kvm-guest-reboot
#
# Runs INSIDE a guest (sent through the QEMU guest agent, read by /bin/sh -s)
# and reports whether the guest needs a reboot or which systemd services need
# a restart because they still use deleted (updated) files.
#
# Output, one KEY=VALUE per line:
#   REBOOT=0|1
#   REBOOT_REASON=<text>          (only if REBOOT=1; may repeat)
#   REBOOT_BLOCKER=<text>         (the VM may not boot after a reboot: initramfs or
#                                  modules of the default kernel missing, /boot
#                                  full, dpkg --audit; may repeat)
#   REBOOT_CHECKS=<check> ...     (the reboot checks that apply in this guest:
#                                  reboot-required needrestart zypper
#                                  needs-restarting vmlinuz modules; informational)
#   SERVICES=<unit> <unit> ...    (services to restart; may be empty)
#   SERVICES_SOURCE=needrestart|zypper|needs-restarting|maps
#   SYSTEMD_REEXEC=0|1            (PID 1 uses deleted files)
#   USER_REEXEC=<user> ...        (users whose systemd --user manager uses deleted
#                                  files: systemctl --user -M <user>@ daemon-reexec)
#   UNMANAGED=<pid>:<comm> ...    (processes outside system services, e.g.
#                                  user sessions; informational only)
#   UPGRADING=<text>              (a package upgrade is running: kvm-guest-update,
#                                  apt-get, dpkg, zypper, rpm, unattended-upgrade)
#
# POSIX sh only: the guests may be Debian/Ubuntu, openSUSE/SLES or RHEL-like.

LC_ALL=C
export LC_ALL
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

# Tests only (tests/test_kvm_guest_reboot.py): a fake root for the kernel and
# /boot checks and a fake running kernel version. Unset in the guests.
R=${KGR_TEST_ROOT:-}

reboot=0
reasons=""
checks=""
blockers=""
add_blocker() { blockers="$blockers
REBOOT_BLOCKER=$1"; }
add_reason() { reboot=1; reasons="$reasons
REBOOT_REASON=$1"; }

# --- reboot -----------------------------------------------------------------

# Debian/Ubuntu: packages (kernel, libc, dbus, ...) create /run/reboot-required, but
# only with unattended-upgrades (kernel hook) or update-notifier-common installed
if [ -e /etc/kernel/postinst.d/unattended-upgrades ] || [ -e /usr/share/update-notifier/notify-reboot-required ]; then
    checks="$checks reboot-required"
fi
for f in /run/reboot-required /var/run/reboot-required; do
    if [ -f "$f" ]; then
        pkgs=""
        [ -f "$f.pkgs" ] && pkgs=$(sort -u "$f.pkgs" | tr '\n' ' ' | sed 's/ *$//')
        add_reason "$f${pkgs:+ ($pkgs)}"
        break
    fi
done

# openSUSE/SLES: zypper needs-rebooting exits 102 when a reboot is needed
if command -v zypper >/dev/null 2>&1; then
    checks="$checks zypper"
    zypper -q needs-rebooting >/dev/null 2>&1
    [ $? -eq 102 ] && add_reason "zypper needs-rebooting"
fi

# RHEL/Fedora: needs-restarting -r exits 1 when a reboot is needed
if command -v needs-restarting >/dev/null 2>&1 && ! command -v zypper >/dev/null 2>&1; then
    checks="$checks needs-restarting"
    needs-restarting -r >/dev/null 2>&1
    [ $? -eq 1 ] && add_reason "needs-restarting -r"
fi

# any distribution: the running kernel's modules are gone (kernel replaced)
kver=${KGR_TEST_KERNEL:-$(uname -r)}
checks="$checks modules"
if [ ! -d "$R/lib/modules/$kver" ] && [ ! -d "$R/usr/lib/modules/$kver" ]; then
    add_reason "modules of the running kernel $kver were removed"
fi

# any distribution: the default kernel is not the running one. The kernel packages
# point /vmlinuz (Debian) or /boot/vmlinuz (openSUSE: .../modules/<version>/vmlinuz)
# at the kernel the next boot uses; plain Debian has no /run/reboot-required for a
# kernel update unless unattended-upgrades or needrestart is installed.
for l in "$R/boot/vmlinuz" "$R/vmlinuz"; do
    [ -L "$l" ] || continue
    t=$(readlink -f "$l")
    [ -f "$t" ] || break
    checks="$checks vmlinuz"
    case "${t##*/}" in
        vmlinuz) dver=${t%/vmlinuz}; dver=${dver##*/} ;;
        vmlinuz-*) dver=${t##*/vmlinuz-} ;;
        *) dver="" ;;
    esac
    if [ -n "$dver" ] && [ "$dver" != "$kver" ]; then
        add_reason "default kernel $dver is not the running kernel $kver"
    fi
    break
done

# --- before a reboot: can the VM boot? -------------------------------------------
# The kernel the next boot uses (default kernel, else the running one) needs its
# initramfs and modules; a full /boot may have truncated a new initramfs; dpkg
# reports packages that were not fully installed or configured.
bver=${dver:-$kver}
initrd=""
for f in "$R/boot/initrd.img-$bver" "$R/boot/initrd-$bver" "$R/boot/initramfs-$bver.img"; do
    if [ -e "$f" ]; then initrd=$f; break; fi
done
uses_initrd=0
for f in "$R"/boot/initrd* "$R"/boot/initramfs*; do
    if [ -e "$f" ]; then uses_initrd=1; break; fi
done
if [ $uses_initrd -eq 1 ]; then
    # only where initramfs files are used at all (not e.g. Home Assistant OS)
    if [ -z "$initrd" ]; then
        add_blocker "no initramfs for kernel $bver in /boot"
    elif [ ! -s "$initrd" ]; then
        add_blocker "initramfs ${initrd#"$R"} is empty"
    fi
    # a new initramfs may have been cut off on a full /boot
    bfree=$(df -Pk "$R/boot" 2>/dev/null | awk 'NR == 2 {print $4}')
    if [ -n "$bfree" ] && [ "$bfree" -lt 16384 ]; then
        add_blocker "/boot has less than 16 MiB free (${bfree} KiB)"
    fi
fi
if [ ! -d "$R/lib/modules/$bver" ] && [ ! -d "$R/usr/lib/modules/$bver" ]; then
    add_blocker "no modules for kernel $bver"
fi
if command -v dpkg >/dev/null 2>&1; then
    audit=$(dpkg --audit 2>/dev/null | sed '/^$/d' | head -n 3 | tr '\n' ' ' | sed 's/ *$//')
    [ -n "$audit" ] && add_blocker "dpkg --audit: $audit"
fi

# --- services -----------------------------------------------------------------

services=""
source=""
reexec=0
user_reexec=""
unmanaged=""

if command -v needrestart >/dev/null 2>&1; then
    source=needrestart
    checks="$checks needrestart"
    out=$(needrestart -b -r l 2>/dev/null)
    services=$(printf '%s\n' "$out" | sed -n 's/^NEEDRESTART-SVC: *//p' | tr '\n' ' ')
    ksta=$(printf '%s\n' "$out" | sed -n 's/^NEEDRESTART-KSTA: *//p')
    [ "$ksta" = 3 ] && add_reason "needrestart: newer kernel version installed"
elif command -v zypper >/dev/null 2>&1; then
    source=zypper
    services=$(zypper -q ps -sss 2>/dev/null | sed 's/$/.service/' | tr '\n' ' ')
elif command -v needs-restarting >/dev/null 2>&1; then
    source=needs-restarting
    services=$(needs-restarting -s 2>/dev/null | tr '\n' ' ')
else
    source=maps
fi

# Own scan in every case: needrestart/zypper do not report PID 1 the same
# way, and without them it is the only source. A process needs a restart if
# its executable or a mapped program file/library was deleted (replaced by an
# update). Temporary and shared-memory mappings are not counted.
scan=""
for d in /proc/[0-9]*; do
    pid=${d#/proc/}
    [ -r "$d/maps" ] || continue
    hit=0
    exe=$(readlink "$d/exe" 2>/dev/null)
    case "$exe" in *" (deleted)") hit=1 ;; esac
    if [ $hit -eq 0 ] && grep -qE ' /(usr/)?(lib|lib32|lib64|libexec|bin|sbin)/[^ ]* \(deleted\)$' "$d/maps" 2>/dev/null; then
        hit=1
    fi
    [ $hit -eq 1 ] || continue
    if [ "$pid" = 1 ]; then
        reexec=1
        continue
    fi
    # a user's service manager (systemd --user in user@UID.service/init.scope):
    # re-executed like PID 1, a restart of user@UID.service would end all of
    # the user's processes (also for lingering users without a login)
    uid=$(sed -n 's#^[0-9]*:[^:]*:/user\.slice/user-[0-9]*\.slice/user@\([0-9]*\)\.service/init\.scope$#\1#p' "$d/cgroup" 2>/dev/null | head -n 1)
    if [ -n "$uid" ] && [ "$(cat "$d/comm" 2>/dev/null)" = systemd ]; then
        u=$(id -nu "$uid" 2>/dev/null) || u=$uid
        user_reexec="$user_reexec $u"
        continue
    fi
    unit=$(sed -n 's#^0::/system\.slice/\(.*/\)\{0,1\}\([^/]*\.service\)\(/.*\)\{0,1\}$#\2#p' "$d/cgroup" 2>/dev/null | head -n 1)
    if [ -z "$unit" ]; then
        # cgroup v1 fallback: name=systemd hierarchy
        unit=$(sed -n 's#^[0-9]*:name=systemd:/system\.slice/\(.*/\)\{0,1\}\([^/]*\.service\)\(/.*\)\{0,1\}$#\2#p' "$d/cgroup" 2>/dev/null | head -n 1)
    fi
    if [ -n "$unit" ]; then
        scan="$scan $unit"
    else
        comm=$(cat "$d/comm" 2>/dev/null)
        unmanaged="$unmanaged $pid:$comm"
    fi
done

if [ "$source" = maps ]; then
    services=$scan
fi

services=$(printf '%s\n' $services | sed '/^$/d' | sort -u | tr '\n' ' ' | sed 's/ *$//')
user_reexec=$(printf '%s\n' $user_reexec | sed '/^$/d' | sort -u | tr '\n' ' ' | sed 's/ *$//')
unmanaged=$(printf '%s\n' $unmanaged | sed '/^$/d' | sort -u -t: -k2 | tr '\n' ' ' | sed 's/ *$//')

# --- a package upgrade in progress (the VM counts as busy) ---------------------

upgrading=""
if systemctl is-active --quiet kvm-guest-update.service 2>/dev/null; then
    upgrading="kvm-guest-update is upgrading"
fi
for p in apt-get dpkg zypper rpm dnf yum; do
    if pgrep -x "$p" >/dev/null 2>&1; then
        upgrading="${upgrading:+$upgrading, }$p is running"
    fi
done
# unattended-upgrades (not its idle unattended-upgrade-shutdown daemon)
if pgrep -f '/unattended-upgrade( |$)' >/dev/null 2>&1; then
    upgrading="${upgrading:+$upgrading, }unattended-upgrade is running"
fi

echo "REBOOT=$reboot"
[ -n "$reasons" ] && printf '%s\n' "$reasons" | sed '/^$/d'
[ -n "$blockers" ] && printf '%s\n' "$blockers" | sed '/^$/d'
echo "REBOOT_CHECKS=${checks# }"
echo "SERVICES=$services"
echo "SERVICES_SOURCE=$source"
echo "SYSTEMD_REEXEC=$reexec"
echo "USER_REEXEC=$user_reexec"
echo "UNMANAGED=$unmanaged"
echo "UPGRADING=$upgrading"
exit 0
