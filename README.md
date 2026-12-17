# kvm-guest-reboot

Reboots the running VMs of a KVM host when an installed update requires it,
or restarts only the affected services when that is enough, through the QEMU
guest agent. No SSH access or password is needed in the VMs.

It is the companion of
[kvm-guest-update](https://github.com/Aikhjarto/kvm-guest-update), which
installs the updates and never reboots: kvm-guest-update reports
`REBOOT REQUIRED`, kvm-guest-reboot acts on it, but only when nobody is using
the VM.

- **Reboot** if `/run/reboot-required` exists (Debian, Ubuntu),
  `zypper needs-rebooting` says so (openSUSE, SLES), `needs-restarting -r`
  says so (RHEL, Fedora), `needrestart` reports a newer kernel, the
  default kernel (`/vmlinuz` or `/boot/vmlinuz`) is not the running one, or
  the modules of the running kernel were removed.
- **Restart only the services** that still use deleted program files or
  libraries (replaced by an update). With `needrestart`, `zypper ps` or
  `needs-restarting -s` in the VM their list is used; otherwise the VM's
  `/proc/*/maps` is scanned and the processes are mapped to their systemd
  services through their cgroups. When `systemd` itself (PID 1) uses deleted
  files: `systemctl daemon-reexec`.
- When a user's service manager (`systemd --user`, also of lingering users
  without a login) uses deleted files: `systemctl --user -M USER@ daemon-reexec`.
  `user@*.service` itself is never restarted, that would end all of the user's
  processes. Hooks see these steps as the pseudo units `systemd-manager` and
  `user-manager@USER`.
- **Cold restart** when the VM's QEMU process on the host (or a helper like
  virtiofsd in the VM's machine scope) uses replaced program files or libraries,
  e.g. after a QEMU or library update on the host: only a new QEMU process loads
  them, so this is always `virsh shutdown` + `virsh start`, also with
  `REBOOT_MODE=warm`. `HOST_QEMU=ignore` turns this check off.
- **Cold restart** when the stored domain definition differs from the running
  one in what only a new QEMU process applies (`virsh edit`, `--config`):
  machine type, memory, vCPUs, memory backing, CPU model, features, firmware
  and the devices (disks, interfaces, filesystems, host devices, models).
  Runtime details of the live XML (ids, aliases, ptys, vnet names, the CPU
  model libvirt expands from `host-model`) are ignored. A device that was only
  added to the running VM (`--live`) counts too: the restart removes it.
  `PENDING_CONFIG=ignore` turns this check off.
- **Cold restart** when firmware that QEMU read at the VM's start was replaced
  on the host afterwards: the UEFI loader (OVMF) or SeaBIOS, and the option ROMs
  of the network cards and graphics (`efi-*.rom`, `vgabios-*.bin`). QEMU does
  not keep these files open, so the inode change time of each file is compared
  with the start time of the QEMU process. `HOST_FIRMWARE=ignore` turns this
  check off.
- **No reboot** when the VM may not boot afterwards: the initramfs of the
  kernel the next boot uses is missing or empty, its modules are missing,
  `/boot` has less than 16 MiB free (a new initramfs may be cut off), or
  `dpkg --audit` reports packages that were not fully installed. The VM is
  reported as refused (also with `-f`); `BOOT_CHECK=ignore` turns this off.
- **Host services, information only:** libvirt daemons on the host
  (`virtqemud`, `virtlogd`, `virtnetworkd` with its dnsmasq, ...) that use
  replaced files are listed after `-l` and in the summary of a run, with the
  command to restart them (`reload` for virtlogd and virtlockd). The VMs keep
  running when they are restarted; kvm-guest-reboot does not do it itself.
- `needrestart` and `unattended-upgrades` are not needed in the VMs: the kernel
  check and the `/proc/*/maps` scan work without them. If they are installed,
  their results are used in addition. `-l` shows which checks a VM offers.
- A reboot wins over restarts. A service that cannot be restarted on a
  running system (`REBOOT_INSTEAD`, default `dbus`) means a reboot; consoles
  and user managers (`NEVER_RESTART`) are never restarted.

Before acting, the VM's **hook on the KVM host** is asked whether it is safe
now (see [Hooks](#hooks)): no CI job running, no backup running or due, no
network boot in progress, nobody logged in or using the web interface, ...
A busy VM is asked again every 10 minutes for up to 2 hours; a VM without a
hook is not touched. A VM in which kvm-guest-update, apt-get, dpkg, zypper,
rpm or unattended-upgrade is running counts as busy without asking its hook.

A reboot is a `virsh shutdown` and `virsh start` (`REBOOT_MODE=cold`): a new
QEMU process, so pending changes of the domain definition (machine type,
memory, devices) take effect too. `REBOOT_MODE=warm` uses `virsh reboot`. A VM
that does not shut down within 5 minutes is left running and reported; one
that was shut down is always started again, also when the script is
interrupted. After the start, kvm-guest-reboot waits for the guest agent and
for `systemctl is-system-running --wait`, and checks the VM again: if it
still needs the same, the VM is reported as failed. The failed units are
read before the reboot or restart and compared afterwards: only units that
failed because of it count (a VM that was already degraded with the same
failed units is not reported as failed).

Failures and VMs without a hook are logged with priority `err`, so that a
log monitor can report them right away.

### Order and parallelism

1. **Check:** all VMs are checked at the same time (detection and the `check`
   hook, at most `CHECK_PARALLEL`, default 8); the output of each VM is shown
   as a whole, in the order of the VMs. `-n` and `-l` end here.
2. **Pre hooks and service restarts:** for the VMs that are ready, one VM after
   the other.
3. **Reboots, all together,** with the start and stop order and timing of
   [vm-boot-order-2](https://github.com/Aikhjarto/vm-boot-order-2), read from
   its configuration file (`BOOT_ORDER`, default `/etc/vm-boot-order-2.conf`):
   - the VMs to cold restart are shut down in parallel, at most
     `max_parallel_shutdowns` at a time, in the stop order (`[stop_order]`, else
     `[start_order]` reversed; VMs not listed first, since nothing is known
     about what depends on them), those of `shutdown_last` only after all
     others are off. The shutdown request is repeated every
     `shutdown_retry_interval` seconds. After `SHUTDOWN_TIMEOUT` the VM is left
     running and reported, or destroyed with `FORCE_OFF=yes` (vm-boot-order-2's
     own `shutdown_timeout` is not used);
   - then they are started one after the other in `[start_order]` (VMs not
     listed last), and VMs with a warm reboot are rebooted at their place in
     that order. After each start it waits like vm-boot-order-2: at least
     `min_wait`, then until the utilization of `disk` is below `util_limit`
     (`iostat`, from sysstat), at most the seconds given for the VM;
   - then, for all of them at the same time: waiting for the boot, the `post`
     hook and the check whether the reboot did its job.

   The output of these steps is shown at once, with the VM's name in front.
   Without the file: the order of the run, up to 5 shutdowns at a time, no
   waiting between starts.

   If another VM did not shut down, the VMs of `shutdown_last` are not shut
   down either (and reported). A VM left running after `SHUTDOWN_TIMEOUT` is
   checked again at the end of the batch and started if it went off in the
   meantime. If the run is interrupted (Ctrl+C, `systemctl stop`), it waits up
   to `SHUTDOWN_TIMEOUT` for the VMs it asked to shut down, starts them again,
   and lists any that are still running; a second interruption leaves at once
   (and names the VMs that may still be off).

Because of the batch: hooks of different VMs run at the same time (`check`
up to `CHECK_PARALLEL`, `post` for all rebooted VMs), so a shared `default`
hook must cope with that; and the `pre` hooks and the list of failed units
are taken before the first VM goes down, so a unit that fails because
another VM is down for a moment counts as a new failure.

## Requirements

On the KVM host:

- Python 3.7 or newer (standard library only), `virsh` (libvirt)
- run as root (libvirt connection `qemu:///system`)

In each VM:

- `qemu-guest-agent` running, with the virtio-serial channel
  `org.qemu.guest_agent.0` in the libvirt domain. It must allow `guest-ping`,
  `guest-get-osinfo`, `guest-exec` and `guest-exec-status`. The Debian and
  openSUSE packages allow these by default, unless a block list is set in the
  agent's configuration.
- systemd, and a POSIX `/bin/sh` with `sed`, `grep`, `sort`, `readlink`,
  `pgrep` (the detection script `guest-detect.sh` is sent through the guest
  agent; nothing is installed in the VM)

## Installation

The packages for openSUSE and Debian are in the OBS project
[home:Aikhjarto](https://build.opensuse.org/project/show/home:Aikhjarto).
From the sources:

```sh
make install          # /usr/sbin, /usr/lib/kvm-guest-reboot, systemd units,
                      # bash completion, /etc/kvm-guest-reboot.conf
```

Then write a hook for each VM (see [Hooks](#hooks)), look what would happen,
and enable the daily timer (06:00; change it with
`systemctl edit kvm-guest-reboot.timer`):

```sh
kvm-guest-reboot -l
kvm-guest-reboot -n
systemctl enable --now kvm-guest-reboot.timer
```

## Usage

```
kvm-guest-reboot [-n | -f] [-w] [-o OS[,OS...]] [-c FILE] [VM ...]
kvm-guest-reboot -l [-c FILE] [VM ...]
kvm-guest-reboot -x [-i] [-t SECONDS] VM -- COMMAND [ARG ...]
```

| Option | Action |
|---|---|
| `-n` | Check only: detect and ask the hooks (`check`). No reboot, no restart, no `pre`/`post` hooks, no `err` message. |
| `-f` | Force: do not ask the hooks, and run no `pre`/`post` hooks. Not together with `-n`. |
| `-w` | Do not wait for busy VMs: no retries. |
| `-o OS` | Only VMs with these operating systems, as reported by the guest agent (`ID` from os-release). Several separated by commas, or `-o` given more than once. |
| `-l` | List the running VMs, their operating systems, their hooks and what they need (no hooks are run), then exit. In brackets: the reboot checks the VM offers (`reboot-required` only when unattended-upgrades or update-notifier-common creates the file, `needrestart`, `zypper`, `needs-restarting`, `vmlinuz`, `modules`, and on the host `host-qemu`, `firmware`, `config`) and where the service list comes from (`needrestart`, `zypper`, `needs-restarting` or `maps`). |
| `-x VM -- COMMAND` | Run COMMAND in the VM through the guest agent, for hooks: exit code, stdout and stderr are passed through. `-i` passes stdin to the command, `-t` sets the timeout (120 s). |
| `-c FILE` | Configuration file, default `/etc/kvm-guest-reboot.conf`. |
| `VM ...` | Only these VMs, by their name in `virsh list`. Default: `VMS` from the configuration, else every running VM, without `EXCLUDE`. |

The summary shows for each VM one of: `nothing to do`,
`rebooted (<reasons>)`, `restarted N service(s): ...`, with `-n`
`would reboot (...)` or `would restart ...`, `BUSY: <why>, left for the next
run`, `REFUSED by the hook: <why>`, `SKIPPED: no hook ...`, or
`FAILED: <what>`. VMs named on the command line that are not running or have
no guest agent are listed as skipped; without VM names, VMs without a guest
agent are listed in one `not handled:` line.

Exit code: 0, also when VMs are busy or refused; 1 if a VM failed (so that a
failed `kvm-guest-reboot.service` shows up in the monitoring); 2 for a usage
or configuration error.

## Hooks

Unlike the hooks of kvm-guest-update, which run in the VM around the
upgrade, the hooks of kvm-guest-reboot run **on the KVM host**: whether a VM
may be rebooted can depend on other VMs (a backup server that is about to
back the VM up, for example), and the hook of a VM must still work while the
VM is shut down.

The hook of a VM is the executable `/etc/kvm-guest-reboot/hooks.d/<vm>`, else
`/etc/kvm-guest-reboot/hooks.d/default`. It is called as

```
<hook> check|pre|post reboot|restart [service ...]
```

| Stage | When | Exit code |
|---|---|---|
| `check` | before anything is done, also with `-n` | 0: safe now; 75: busy, ask again later; other: refused, the VM is skipped in this run |
| `pre` | right before the reboot or restart | other than 0: the VM is skipped |
| `post` | after the reboot or restart | other than 0: `HOOK FAILED` in the summary |

- One line of output, why the VM is busy or why it is fine, goes into the
  summary and the log.
- Hooks must exit 0 for stages they do not handle; later versions may add
  stages.
- Environment: `KVM_GUEST_REBOOT_VM`, `KVM_GUEST_REBOOT_STAGE`,
  `KVM_GUEST_REBOOT_ACTION`, `KVM_GUEST_REBOOT_SERVICES` (restart),
  `KVM_GUEST_REBOOT_REASONS` (reboot, one per line),
  `KVM_GUEST_REBOOT_CHECK_ONLY` (1 with `-n`), and `KVM_GUEST_REBOOT_EXEC`,
  which runs a command in a VM through the guest agent:

```sh
n=$($KVM_GUEST_REBOOT_EXEC "$KVM_GUEST_REBOOT_VM" -- sh -c \
    'docker ps -q --filter label=com.gitlab.gitlab-runner.job.id | wc -l')
[ "$n" -gt 0 ] && { echo "$n CI job(s) running"; exit 75; }

some_check_in_python | $KVM_GUEST_REBOOT_EXEC -i "$KVM_GUEST_REBOOT_VM" -- python3 -
```

- stdin is `/dev/null`; a hook is killed after `HOOK_TIMEOUT` seconds (120).
- With `-f` no hook is run.

`examples/hook-example` checks for logins and open HTTP connections.

## Configuration

`/etc/kvm-guest-reboot.conf`, `KEY=VALUE` with shell-like quoting and `#`
comments; every setting is optional. The installed file lists all settings
with their defaults: which VMs (`VMS`, `EXCLUDE`), `HOOK_DIR`,
`MISSING_HOOK` (`skip` or `allow`), `ACTIONS` (e.g. only `restart`),
`REBOOT_MODE`, `HOST_QEMU`, `PENDING_CONFIG`, `HOST_FIRMWARE`, `BOOT_CHECK`, `SHUTDOWN_TIMEOUT`, `FORCE_OFF`, `BOOT_TIMEOUT`,
`BOOT_ORDER`, `CHECK_PARALLEL`,
`RETRY_INTERVAL`, `RETRY_DEADLINE`, `HOOK_TIMEOUT`, `EXEC_TIMEOUT`,
`REBOOT_INSTEAD`, `NEVER_RESTART`, `RESTART_LAST`.

## Logs

- `/var/log/kvm-guest-reboot/<date>_<time>/<vm>.log` on the host: the
  detection output, the hooks' answers and the actions of each VM
- the system log, tag `kvm-guest-reboot`: start, summary, and failed VMs and
  VMs without a hook with priority `err`

## Together with kvm-guest-update

Run kvm-guest-update first, kvm-guest-reboot afterwards, e.g. with a drop-in
for `kvm-guest-reboot.service`:

```ini
# systemctl edit kvm-guest-reboot.service
[Unit]
After=kvm-guest-update.service
```

A VM in which an upgrade is still running is busy for kvm-guest-reboot, so
the two never get in each other's way.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

tests the decisions, the hooks, the reboot and restart sequence with a fake
`virsh`, the host checks (QEMU, firmware, definition, libvirt daemons) with a
fake `/proc`, cgroup tree and domain XML, the bash completion, and runs
`guest-detect.sh` on the build host, also with a fake root filesystem for the
kernel and `/boot` checks (`KGR_TEST_ROOT`, `KGR_TEST_KERNEL`).

Live tests on a real KVM host (as root; they change nothing: no hooks, no
reboot, no restart) run every check on every running VM:

```sh
KGR_LIVE=1 python3 -m unittest discover -s tests -p 'test_live.py' -v
```

## License

GPL-2.0-or-later. See [LICENSE](LICENSE).
