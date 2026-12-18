#!/usr/bin/python3
# Unit tests for kvm-guest-reboot (no libvirt needed: a fake Virsh object).
# Run: python3 -m unittest discover -s tests
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "kvm-guest-reboot")
DETECT = os.path.join(HERE, "..", "guest-detect.sh")

loader = importlib.machinery.SourceFileLoader("kgr", SRC)
spec = importlib.util.spec_from_loader("kgr", loader)
kgr = importlib.util.module_from_spec(spec)
loader.exec_module(kgr)

LOG = lambda *a, **k: None  # quiet

# all temporary directories of this module live below one directory that is removed at the end
_TMP = None


def setUpModule():
    global _TMP
    _TMP = tempfile.TemporaryDirectory(prefix="kvm-guest-reboot-test-")


def tearDownModule():
    _TMP.cleanup()


def mkdtemp():
    return tempfile.mkdtemp(dir=_TMP.name)


def detect_text(reboot=False, reasons=(), services=(), reexec=False, upgrading=""):
    lines = [f"REBOOT={1 if reboot else 0}"]
    lines += [f"REBOOT_REASON={r}" for r in reasons]
    lines += [f"SERVICES={' '.join(services)}", "SERVICES_SOURCE=maps",
              f"SYSTEMD_REEXEC={1 if reexec else 0}", "UNMANAGED=", f"UPGRADING={upgrading}"]
    return "\n".join(lines) + "\n"


class FakeVirsh:
    """Records actions; the guest's detection output is a list, consumed in order."""

    def __init__(self, outputs, state="running", persistent=True):
        self.outputs = list(outputs)
        self.calls = []
        self._state = state
        self._persistent = persistent

    def running(self):
        return ["g1"]

    def osinfo(self, vm):
        return "debian", "Debian"

    def state(self, dom):
        return self._state

    def persistent(self, dom):
        return self._persistent

    def agent_ping(self, dom):
        return True

    def xml(self, dom, inactive=False):
        return (self.stored_xml if inactive else self.live_xml) if hasattr(self, "live_xml") else "<domain/>"

    def run(self, *args, **kw):
        self.calls.append(args)
        if args[0] == "shutdown":
            self._state = "shut off"
        elif args[0] == "start":
            self._state = "running"
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    def guest_exec(self, dom, argv, stdin=None, timeout=120):
        self.calls.append(("exec",) + tuple(argv))
        if argv[:2] == ["/bin/sh", "-s"]:
            return 0, self.outputs.pop(0), ""
        if "is-system-running" in " ".join(argv):
            return 0, "running\n", ""
        if argv[:2] == ["systemctl", "--failed"]:
            failed = getattr(self, "failed", [])
            return 0, "".join(u + " loaded failed failed x\n" for u in (failed.pop(0) if failed else [])), ""
        if argv[:2] == ["systemctl", "is-active"]:
            n = len([a for a in argv[2:] if a != "--"])
            return 0, "active\n" * n, ""
        return 0, "", ""


def args(**kw):
    d = {"check_only": False, "force": False, "no_wait": True, "vms": [], "os": []}
    d.update(kw)
    return types.SimpleNamespace(**d)


class VirshWrapper(unittest.TestCase):
    """The real Virsh class against a fake subprocess.run (virsh output as under LC_ALL=C)."""

    def make(self, outputs):
        calls = []

        def fake_run(argv, **kw):
            calls.append((argv, kw.get("env") or {}))
            rc, out = outputs.get(tuple(argv[1:]), (1, ""))
            return subprocess.CompletedProcess(argv, rc, out, "")

        orig = kgr.subprocess.run
        kgr.subprocess.run = fake_run
        self.addCleanup(setattr, kgr.subprocess, "run", orig)
        return kgr.Virsh(), calls

    def test_locale_forced(self):
        v, calls = self.make({("list", "--name", "--state-running"): (0, "a\nb\n\n")})
        os.environ["LC_ALL"] = "de_DE.UTF-8"
        self.addCleanup(os.environ.pop, "LC_ALL")
        v = kgr.Virsh()
        self.assertEqual(v.running(), ["a", "b"])
        self.assertEqual(calls[0][1].get("LC_ALL"), "C")

    def test_state_numeric(self):
        out = {("domstats", "--state", "vm%d" % n): (0, "Domain: 'vm%d'\n  state.state=%d\n  state.reason=1\n\n" % (n, n))
               for n in range(9)}
        v, _ = self.make(out)
        self.assertEqual(v.state("vm1"), "running")
        self.assertEqual(v.state("vm5"), "shut off")
        self.assertEqual(v.state("vm3"), "paused")
        self.assertEqual(v.state("vm8"), "unknown")
        self.assertEqual(v.state("missing"), "unknown")

    def test_persistent(self):
        v, _ = self.make({("list", "--all", "--name", "--persistent"): (0, "vm1\nvm10\n\n")})
        self.assertTrue(v.persistent("vm1"))
        self.assertFalse(v.persistent("vm"))


class ParseAndPlan(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(kgr.DEFAULTS)

    def test_parse(self):
        d = kgr.parse_detect(detect_text(True, ["/run/reboot-required (libc6)"], ["a.service"], True))
        self.assertTrue(d["reboot"])
        self.assertEqual(d["reasons"], ["/run/reboot-required (libc6)"])
        self.assertEqual(d["services"], ["a.service"])
        self.assertTrue(d["reexec"])

    def test_nothing(self):
        self.assertEqual(kgr.plan(kgr.parse_detect(detect_text()), self.cfg), ("none", []))

    def test_reboot_wins(self):
        d = kgr.parse_detect(detect_text(True, ["x"], ["nginx.service"]))
        self.assertEqual(kgr.plan(d, self.cfg)[0], "reboot")

    def test_dbus_means_reboot(self):
        d = kgr.parse_detect(detect_text(False, [], ["dbus.service", "nginx.service"]))
        action, items = kgr.plan(d, self.cfg)
        self.assertEqual(action, "reboot")
        self.assertIn("dbus.service cannot be restarted safely", items)

    def test_restart_filters_and_orders(self):
        d = kgr.parse_detect(detect_text(False, [], [
            "qemu-guest-agent.service", "getty@tty1.service", "serial-getty@ttyS0.service",
            "nginx.service", "cron.service", "user@0.service"]))
        self.assertEqual(kgr.plan(d, self.cfg),
                         ("restart", ["cron.service", "nginx.service", "qemu-guest-agent.service"]))

    def test_reexec(self):
        d = kgr.parse_detect(detect_text(False, [], [], True))
        self.assertEqual(kgr.plan(d, self.cfg), ("restart", ["systemd-manager"]))

    def test_user_reexec(self):
        d = kgr.parse_detect(detect_text(False, [], ["cron.service"], True) + "USER_REEXEC=nagios thomas\n")
        self.assertEqual(d["user_reexec"], ["nagios", "thomas"])
        self.assertEqual(kgr.plan(d, self.cfg),
                         ("restart", ["systemd-manager", "user-manager@nagios", "user-manager@thomas", "cron.service"]))
        d = kgr.parse_detect(detect_text() + "USER_REEXEC=nagios\n")
        self.assertEqual(kgr.plan(d, self.cfg), ("restart", ["user-manager@nagios"]))

    def test_user_reexec_execution(self):
        v = FakeVirsh([])
        problem = kgr.do_restart(v, "g1", ["systemd-manager", "user-manager@nagios", "user-manager@x;y",
                                           "cron.service"], self.cfg, LOG)
        execs = [c[1:] for c in v.calls if c[0] == "exec"]
        self.assertEqual(execs[0], ("systemctl", "daemon-reexec"))
        self.assertEqual(execs[1], ("systemctl", "--user", "-M", "nagios@", "daemon-reexec"))
        self.assertEqual(execs[2], ("systemctl", "restart", "--", "cron.service"))
        self.assertIn("bad user name", problem)


class Checks(unittest.TestCase):
    def test_parse_and_text(self):
        d = kgr.parse_detect(detect_text() + "REBOOT_CHECKS=modules vmlinuz\n")
        self.assertEqual(d["checks"], ["modules", "vmlinuz"])
        self.assertEqual(kgr.checks_text(d), "reboot: modules,vmlinuz; services: maps")

    def test_old_detect_script(self):
        d = kgr.parse_detect("REBOOT=0\nSERVICES=\n")
        self.assertEqual(kgr.checks_text(d), "reboot: ?; services: ?")


class BootCheck(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(kgr.DEFAULTS)

    def test_blocker_refuses_reboot(self):
        d = kgr.parse_detect(detect_text(True, ["x"]) + "REBOOT_BLOCKER=no initramfs for kernel 6.1 in /boot\n")
        self.assertEqual(d["blockers"], ["no initramfs for kernel 6.1 in /boot"])
        self.assertIn("no initramfs", kgr.boot_blockers("reboot", d, self.cfg))
        self.assertEqual(kgr.boot_blockers("restart", d, self.cfg), "")
        self.assertEqual(kgr.boot_blockers("reboot", d, dict(self.cfg, BOOT_CHECK="ignore")), "")

    def test_handle_refuses(self):
        v = FakeVirsh([detect_text(True, ["kernel"]) + "REBOOT_BLOCKER=dpkg --audit: broken\n"])
        g = kgr.VM("g1")
        kgr.handle(v, g, dict(self.cfg, MISSING_HOOK="allow"), "script", args(), LOG)
        self.assertEqual(g.status, "refused")
        self.assertIn("dpkg --audit", g.result)
        self.assertNotIn(("shutdown", "g1"), v.calls)


class FailedUnits(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(kgr.DEFAULTS, MISSING_HOOK="allow")

    def test_restart_new_failure(self):
        v = FakeVirsh([detect_text(False, [], ["nginx.service"]), detect_text()])
        v.failed = [["old.service"], ["old.service", "nginx.service"]]
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "script", args(), LOG)
        self.assertEqual(g.status, "failed")
        self.assertIn("new failed units: nginx.service", g.result)
        self.assertNotIn("old.service", g.result)

    def test_restart_old_failure_only(self):
        v = FakeVirsh([detect_text(False, [], ["nginx.service"]), detect_text()])
        v.failed = [["old.service"], ["old.service"]]
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "script", args(), LOG)
        self.assertEqual(g.status, "done", g.result)

    def test_degraded_after_reboot(self):
        class V(FakeVirsh):
            def guest_exec(self, dom, argv, stdin=None, timeout=120):
                if "is-system-running" in " ".join(argv):
                    self.calls.append(("exec",) + tuple(argv))
                    return 1, "degraded\n", ""
                return super().guest_exec(dom, argv, stdin, timeout)
        cfg = dict(self.cfg, SHUTDOWN_TIMEOUT="5", BOOT_TIMEOUT="5")
        v = V([])
        v.failed = [["old.service"]]
        self.assertIsNone(kgr.wait_booted(v, "g1", cfg, LOG, {"old.service"}))
        v = V([])
        v.failed = [["old.service", "new.service"]]
        self.assertEqual(kgr.wait_booted(v, "g1", cfg, LOG, {"old.service"}),
                         "system degraded, new failed units: new.service")


class DetectKernelAndBoot(unittest.TestCase):
    """guest-detect.sh with a fake root (KGR_TEST_ROOT) and running kernel (KGR_TEST_KERNEL)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def file(self, path, text="x"):
        p = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def link(self, path, target):
        p = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.symlink(target, p)

    def debian(self, running="6.1.1", default="6.1.2"):
        for v in ("6.1.1", "6.1.2"):
            self.file(f"boot/vmlinuz-{v}")
            self.file(f"boot/initrd.img-{v}")
            os.makedirs(os.path.join(self.root, "lib/modules", v))
        self.link("vmlinuz", f"boot/vmlinuz-{default}")
        return running

    def opensuse(self, v="6.12.0-1-default"):
        self.file(f"usr/lib/modules/{v}/vmlinuz")
        self.link(f"boot/vmlinuz-{v}", f"../usr/lib/modules/{v}/vmlinuz")
        self.link("boot/vmlinuz", f"vmlinuz-{v}")
        self.file(f"boot/initrd-{v}")
        return v

    def run_detect(self, kernel):
        env = dict(os.environ, KGR_TEST_ROOT=self.root, KGR_TEST_KERNEL=kernel)
        out = subprocess.run(["sh", DETECT], capture_output=True, text=True, timeout=120, env=env).stdout
        d = kgr.parse_detect(out)
        return [r for r in d["reasons"] if "kernel" in r], d["blockers"]

    def test_debian_new_kernel(self):
        reasons, blockers = self.run_detect(self.debian())
        self.assertEqual(reasons, ["default kernel 6.1.2 is not the running kernel 6.1.1"])
        self.assertEqual(blockers, [])

    def test_debian_current(self):
        reasons, blockers = self.run_detect(self.debian(running="6.1.2"))
        self.assertEqual((reasons, blockers), ([], []))

    def test_missing_initramfs(self):
        kernel = self.debian()
        os.unlink(os.path.join(self.root, "boot/initrd.img-6.1.2"))
        _, blockers = self.run_detect(kernel)
        self.assertEqual(blockers, ["no initramfs for kernel 6.1.2 in /boot"])

    def test_empty_initramfs_and_missing_modules(self):
        kernel = self.debian()
        self.file("boot/initrd.img-6.1.2", "")
        os.rmdir(os.path.join(self.root, "lib/modules/6.1.2"))
        _, blockers = self.run_detect(kernel)
        self.assertEqual(blockers, ["initramfs /boot/initrd.img-6.1.2 is empty", "no modules for kernel 6.1.2"])

    def test_opensuse_layout(self):
        v = self.opensuse()
        self.assertEqual(self.run_detect(v), ([], []))
        os.makedirs(os.path.join(self.root, "usr/lib/modules/6.12.0-0-default"))
        reasons, _ = self.run_detect("6.12.0-0-default")
        self.assertEqual(reasons, ["default kernel 6.12.0-1-default is not the running kernel 6.12.0-0-default"])

    def test_no_initramfs_used(self):
        # e.g. Home Assistant OS: no initramfs files at all, no blocker
        self.file("boot/bzImage")
        os.makedirs(os.path.join(self.root, "lib/modules/6.6.0"))
        self.assertEqual(self.run_detect("6.6.0"), ([], []))


class HostQemu(unittest.TestCase):
    """host_replaced() against a fake /run/libvirt/qemu, /proc and cgroup tree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.run_dir, self.proc, self.cg = (os.path.join(t, x) for x in ("run", "proc", "cg"))
        os.makedirs(self.run_dir)
        scope = "machine.slice/machine-qemu\\x2d1\\x2dvm1.scope"
        for pid, comm, maps, exe in [
            (100, "qemu", ["/usr/bin/qemu-system-x86_64", "/usr/lib64/libqat.so.4.3.0 (deleted)",
                           "/memfd:memory-backend-memfd (deleted)", "/dev/zero (deleted)"], "/usr/bin/qemu-system-x86_64"),
            (101, "virtiofsd", ["/usr/libexec/virtiofsd (deleted)"], "/usr/libexec/virtiofsd (deleted)"),
        ]:
            d = os.path.join(self.proc, str(pid))
            os.makedirs(d)
            with open(os.path.join(d, "cgroup"), "w") as f:
                f.write(f"0::/{scope}/libvirt/emulator\n")
            with open(os.path.join(d, "maps"), "w") as f:
                for m in maps:
                    f.write(f"7f00-7f01 r-xp 00000000 00:1f 123 {m}\n")
            os.symlink(exe, os.path.join(d, "exe"))
        emu = os.path.join(self.cg, scope, "libvirt", "emulator")
        os.makedirs(emu)
        with open(os.path.join(emu, "cgroup.procs"), "w") as f:
            f.write("100\n101\n")
        with open(os.path.join(self.run_dir, "vm1.pid"), "w") as f:
            f.write("100\n")
        for k, val in (("QEMU_RUN_DIR", self.run_dir), ("PROC", self.proc), ("CGROUP_ROOT", self.cg)):
            self.addCleanup(setattr, kgr, k, getattr(kgr, k))
            setattr(kgr, k, val)

    def test_replaced_files(self):
        self.assertEqual(kgr.host_replaced("vm1"), ["libqat.so.4.3.0", "virtiofsd"])

    def test_unknown_vm(self):
        self.assertIsNone(kgr.host_replaced("nope"))

    def test_detect_forces_cold_reboot(self):
        class V(FakeVirsh):
            pass
        v = V([detect_text()])
        cfg = dict(kgr.DEFAULTS)
        _, det = kgr.detect(v, "vm1", "script", cfg)
        self.assertTrue(det["cold"])
        self.assertIn("host-qemu", det["checks"])
        action, reasons = kgr.plan(det, cfg)
        self.assertEqual(action, "reboot")
        self.assertIn("libqat.so.4.3.0", reasons[0])
        _, det = kgr.detect(V([detect_text()]), "vm1", "script", dict(cfg, HOST_QEMU="ignore"))
        self.assertFalse(det["cold"])
        self.assertEqual(kgr.plan(det, cfg), ("none", []))

    @staticmethod
    def ready(name, cold):
        g = kgr.VM(name)
        g.status, g.action, g.items, g.described = "ready", "reboot", ["r"], "reboot (r)"
        g.det = {"cold": cold}
        return g

    def test_cold_even_when_warm(self):
        v = FakeVirsh([detect_text()])
        g = self.ready("vm1", cold=True)
        kgr.reboot_vms(v, [g], dict(kgr.DEFAULTS, REBOOT_MODE="warm", SHUTDOWN_TIMEOUT="5", BOOT_TIMEOUT="5",
                                         HOST_QEMU="ignore"),
                       "", kgr.BootOrder())
        self.assertEqual(g.status, "done", g.result)
        self.assertIn(("shutdown", "vm1"), v.calls)
        self.assertIn(("start", "vm1"), v.calls)
        self.assertNotIn(("reboot", "vm1"), v.calls)

    def test_cold_transient_refused(self):
        v = FakeVirsh([], persistent=False)
        g = self.ready("vm1", cold=True)
        with self.assertRaises(kgr.Error):
            kgr.reboot_mode(v, g, dict(kgr.DEFAULTS))
        kgr.reboot_vms(v, [g], dict(kgr.DEFAULTS), "", kgr.BootOrder())
        self.assertEqual(g.status, "failed")
        self.assertIn("transient VM", g.result)
        self.assertFalse([c for c in v.calls if c[0] in ("shutdown", "start", "reboot")])


def domain_xml(memory=4194304, memfd=False, cpu="<cpu mode='host-passthrough'/>", disks=("vda",), live=False):
    """A small domain XML; live=True adds the runtime details of `virsh dumpxml` of a running VM."""
    index = " index='1'" if live else ""
    alias = "<alias name='virtio-disk0'/>" if live else ""
    disk = "".join("<disk type='file' device='disk'><source file='/img/%s.qcow2'%s/>"
                   "<target dev='%s' bus='virtio'/>%s</disk>" % (d, index, d, alias) for d in disks)
    run = " id='5'" if live else ""
    vnet = "<target dev='vnet3'/>" if live else ""
    tty = "<console type='pty' tty='/dev/pts/3'><source path='/dev/pts/3'/></console>" if live else "<console type='pty'/>"
    backing = "<memoryBacking><source type='memfd'/><access mode='shared'/></memoryBacking>" if memfd else ""
    return ("<domain type='kvm'%s><name>vm1</name><memory unit='KiB'>%d</memory>%s"
            "<vcpu placement='static'>2</vcpu><os><type arch='x86_64' machine='pc-q35-10.0'>hvm</type></os>"
            "<features><acpi/><apic/></features>%s<devices><emulator>/usr/bin/qemu-system-x86_64</emulator>"
            "%s<interface type='bridge'><mac address='52:54:00:00:00:01'/><source bridge='br0'/>"
            "%s<model type='virtio'/></interface>%s<memballoon model='virtio'/></devices></domain>"
            % (run, memory, backing, cpu, disk, vnet, tty))


class PendingConfig(unittest.TestCase):
    def test_runtime_details_ignored(self):
        self.assertEqual(kgr.pending_config(domain_xml(live=True), domain_xml()), [])

    def test_host_model_expansion_ignored(self):
        live = domain_xml(live=True, cpu="<cpu mode='custom' match='exact'><model>Skylake-Client-IBRS</model></cpu>")
        self.assertEqual(kgr.pending_config(live, domain_xml(cpu="<cpu mode='host-model'/>")), [])

    def test_changes_found(self):
        diff = kgr.pending_config(domain_xml(live=True), domain_xml(memory=6291456, memfd=True, disks=("vda", "vdb")))
        self.assertIn("memory 4194304 KiB -> 6291456 KiB", diff)
        self.assertIn("memory backing - -> access mode=shared source type=memfd", diff)
        self.assertIn("+disk vdb /img/vdb.qcow2", diff)

    def test_detect_forces_cold_reboot(self):
        v = FakeVirsh([detect_text()])
        v.live_xml, v.stored_xml = domain_xml(live=True), domain_xml(memfd=True)
        _, det = kgr.detect(v, "vm-without-qemu-pid", "script", dict(kgr.DEFAULTS))
        self.assertTrue(det["cold"])
        self.assertIn("config", det["checks"])
        self.assertEqual(kgr.plan(det, dict(kgr.DEFAULTS))[0], "reboot")
        v = FakeVirsh([detect_text()])
        v.live_xml, v.stored_xml = domain_xml(live=True), domain_xml(memfd=True)
        _, det = kgr.detect(v, "vm-without-qemu-pid", "script", dict(kgr.DEFAULTS, PENDING_CONFIG="ignore"))
        self.assertFalse(det["cold"])


class HostFirmware(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.fw = os.path.join(t, "qemu")
        os.makedirs(self.fw)
        for n in ("bios-256k.bin", "efi-virtio.rom", "vgabios-virtio.bin", "ovmf-code.bin"):
            open(os.path.join(self.fw, n), "w").close()
        self.run_dir, self.proc = os.path.join(t, "run"), os.path.join(t, "proc")
        os.makedirs(self.run_dir)
        os.makedirs(os.path.join(self.proc, "100"))
        with open(os.path.join(self.run_dir, "vm1.pid"), "w") as f:
            f.write("100\n")
        for k, val in (("QEMU_RUN_DIR", self.run_dir), ("PROC", self.proc), ("FIRMWARE_DIRS", [self.fw])):
            self.addCleanup(setattr, kgr, k, getattr(kgr, k))
            setattr(kgr, k, val)

    def started(self, btime):
        """QEMU (pid 100) started 1 s after the given boot time."""
        tck = os.sysconf("SC_CLK_TCK")
        with open(os.path.join(self.proc, "stat"), "w") as f:
            f.write(f"cpu 1 2 3\nbtime {btime}\n")
        with open(os.path.join(self.proc, "100", "stat"), "w") as f:
            f.write("100 (qemu-system-x86) S " + " ".join(["0"] * 18) + f" {tck} 0 0\n")

    def test_files_bios_vm(self):
        live = domain_xml(live=True).replace("</devices>", "<video><model type='virtio'/></video></devices>")
        self.assertEqual([os.path.basename(p) for p in kgr.firmware_files(live)],
                         ["bios-256k.bin", "efi-virtio.rom", "vgabios-virtio.bin"])

    def test_files_uefi_vm(self):
        loader = os.path.join(self.fw, "ovmf-code.bin")
        live = domain_xml(live=True).replace("</os>", f"<loader readonly='yes' type='pflash'>{loader}</loader></os>")
        self.assertEqual(kgr.firmware_files(live)[0], loader)
        self.assertNotIn("bios-256k.bin", " ".join(kgr.firmware_files(live)))

    def test_changed_after_start(self):
        self.started(0)                       # started in 1970: every file is newer
        self.assertEqual(len(kgr.firmware_changed("vm1", domain_xml(live=True))), 2)
        self.started(int(time.time()) + 3600)  # started in the future: nothing changed since
        self.assertEqual(kgr.firmware_changed("vm1", domain_xml(live=True)), [])
        self.assertIsNone(kgr.firmware_changed("unknown", domain_xml(live=True)))


class HostServices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "proc")
        for pid, comm, cg, maps in [
            (10, "virtqemud", "/system.slice/virtqemud.service", ["/usr/lib64/libvirt.so.0 (deleted)"]),
            (11, "virtiofsd", "/system.slice/virtqemud.service", ["/usr/libexec/virtiofsd (deleted)"]),
            (12, "dnsmasq", "/system.slice/virtnetworkd.service", ["/usr/sbin/dnsmasq (deleted)"]),
            (13, "virtlogd", "/system.slice/virtlogd.service", ["/usr/lib64/libc.so.6 (deleted)",
                                                                 "/memfd:x (deleted)"]),
            (14, "sshd", "/system.slice/sshd.service", ["/usr/lib64/libc.so.6 (deleted)"]),
            (15, "virtstoraged", "/system.slice/virtstoraged.service", ["/usr/lib64/libvirt.so.0"]),
        ]:
            d = os.path.join(self.proc, str(pid))
            os.makedirs(d)
            for name, text in (("comm", comm + "\n"), ("cgroup", f"0::{cg}\n"),
                               ("maps", "".join(f"7f00-7f01 r-xp 0 00:1f 1 {m}\n" for m in maps))):
                with open(os.path.join(d, name), "w") as f:
                    f.write(text)
            os.symlink("/usr/sbin/" + comm, os.path.join(d, "exe"))
        self.addCleanup(setattr, kgr, "PROC", kgr.PROC)
        kgr.PROC = self.proc

    def test_services(self):
        self.assertEqual(kgr.host_services(), {"virtlogd.service": ["libc.so.6"],
                                               "virtnetworkd.service": ["dnsmasq"],
                                               "virtqemud.service": ["libvirt.so.0"]})

    def test_text(self):
        text = "\n".join(kgr.host_services_text())
        self.assertIn("systemctl reload virtlogd.service", text)
        self.assertIn("systemctl restart virtqemud.service", text)
        self.assertNotIn("sshd", text)


class Config(unittest.TestCase):
    def write(self, text):
        f = tempfile.NamedTemporaryFile("w", delete=False, suffix=".conf")
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_values(self):
        cfg = kgr.read_config(self.write('VMS="a b"  # two\nREBOOT_MODE=warm\n'))
        self.assertEqual(cfg["VMS"], "a b")
        self.assertEqual(cfg["REBOOT_MODE"], "warm")
        self.assertEqual(cfg["HOOK_DIR"], kgr.DEFAULTS["HOOK_DIR"])

    def test_unknown_key(self):
        with self.assertRaises(kgr.Error):
            kgr.read_config(self.write("NOPE=1\n"))

    def test_bad_value(self):
        with self.assertRaises(kgr.Error):
            kgr.read_config(self.write("REBOOT_MODE=hot\n"))
        with self.assertRaises(kgr.Error):
            kgr.read_config(self.write("RETRY_INTERVAL=soon\n"))

    def test_missing_file(self):
        self.assertEqual(kgr.read_config("/nonexistent/x.conf"), kgr.DEFAULTS)


class Handle(unittest.TestCase):
    def setUp(self):
        self.dir = mkdtemp()
        self.cfg = dict(kgr.DEFAULTS, HOOK_DIR=self.dir, BOOT_TIMEOUT="5", SHUTDOWN_TIMEOUT="5")

    def hook(self, check_exit, text="ok", name="g1"):
        p = os.path.join(self.dir, name)
        log = os.path.join(self.dir, name + ".log")
        with open(p, "w") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {log}\n'
                    f'[ "$1" = check ] || exit 0\necho "{text}"\nexit {check_exit}\n')
        os.chmod(p, 0o755)
        return log

    def test_no_hook_skips(self):
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "skipped")
        self.assertIn("SKIPPED: no hook", g.result)
        self.assertFalse([c for c in v.calls if c[0] in ("shutdown", "reboot")])

    def test_outcome_without_description(self):
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertTrue(g.result.startswith(g.described + ", "), g.result)
        self.assertEqual(kgr.outcome(g), f"SKIPPED: no hook {self.dir}/g1")

    def test_outcome_forms(self):
        g = kgr.VM("g1")
        g.described = "reboot (new kernel)"
        for result, short in (("would reboot (new kernel), hook: ok", "would reboot, hook: ok"),
                              ("rebooted (new kernel)", "rebooted"),
                              ("rebooted (new kernel), FAILED: x", "rebooted, FAILED: x"),
                              ("FAILED: timeout", "FAILED: timeout")):
            g.result = result
            self.assertEqual(kgr.outcome(g), short)
        g.described, g.result = "restart 1 service(s): a.service", "restarted 1 service(s): a.service"
        self.assertEqual(kgr.outcome(g), "restarted")
        g.described, g.result = "", "skipped, not running"
        self.assertEqual(kgr.outcome(g), "skipped, not running")

    def test_busy(self):
        self.hook(75, "building")
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "busy")
        self.assertIn("building", g.result)

    def test_refused(self):
        self.hook(1, "no")
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "refused")

    def test_upgrading_is_busy_without_asking_the_hook(self):
        log = self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"], upgrading="kvm-guest-update is upgrading")])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "busy")
        self.assertIn("kvm-guest-update is upgrading", g.result)
        self.assertFalse(os.path.exists(log))

    def test_shutdown_timeout_leaves_vm_running(self):
        self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"])])
        v.run = lambda *a, **k: (v.calls.append(a), types.SimpleNamespace(stdout="", stderr="", returncode=0))[1]
        cfg = dict(self.cfg, SHUTDOWN_TIMEOUT="0")
        g = kgr.VM("g1")
        kgr.handle(v, g, cfg, "", args(), LOG)
        self.assertEqual(g.status, "failed")
        self.assertIn("left running", g.result)
        self.assertNotIn(("destroy", "g1"), v.calls)
        self.assertNotIn(("start", "g1"), v.calls)

    def test_failed_start_is_retried(self):
        self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"]), detect_text()])
        orig = v.run
        def run(*a, **k):
            if a[0] == "start" and k.get("check", True):
                v.calls.append(a)
                raise kgr.Error("start failed")
            return orig(*a, **k)
        v.run = run
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(v._state, "running")
        self.assertEqual(g.status, "done", g.result)
        self.assertEqual([c for c in v.calls if c[0] == "start"], [("start", "g1"), ("start", "g1", )])

    def test_dry_run_changes_nothing(self):
        self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(check_only=True), LOG)
        self.assertEqual(g.status, "done")
        self.assertTrue(g.result.startswith("would reboot"), g.result)
        self.assertFalse([c for c in v.calls if c[0] in ("shutdown", "start", "reboot")])

    def test_cold_reboot(self):
        log = self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"]), detect_text()])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "done", g.result)
        names = [c[0] for c in v.calls]
        self.assertLess(names.index("shutdown"), names.index("start"))
        with open(log) as f:
            self.assertEqual(f.read().split("\n")[:3], ["check reboot", "pre reboot", "post reboot"])

    def test_warm_reboot_for_transient(self):
        self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"]), detect_text()], persistent=False)
        v.agent_ping = lambda d: True
        orig = kgr.wait_until
        kgr.wait_until = lambda pred, t, i=2: True
        self.addCleanup(setattr, kgr, "wait_until", orig)
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertIn(("reboot", "g1"), v.calls)

    def test_restart(self):
        log = self.hook(0)
        v = FakeVirsh([detect_text(False, [], ["nginx.service", "qemu-guest-agent.service"]),
                       detect_text()])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "done", g.result)
        self.assertIn(("exec", "systemctl", "restart", "--", "nginx.service"), v.calls)
        self.assertIn(("exec", "systemctl", "restart", "--no-block", "--", "qemu-guest-agent.service"),
                      v.calls)
        with open(log) as f:
            self.assertTrue(f.read().startswith("check restart nginx.service qemu-guest-agent.service"))

    def test_still_needed_after_reboot_fails(self):
        self.hook(0)
        v = FakeVirsh([detect_text(True, ["r"]), detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, self.cfg, "", args(), LOG)
        self.assertEqual(g.status, "failed")

    def test_actions_restricted(self):
        self.hook(0)
        cfg = dict(self.cfg, ACTIONS="restart")
        v = FakeVirsh([detect_text(True, ["r"])])
        g = kgr.VM("g1")
        kgr.handle(v, g, cfg, "", args(), LOG)
        self.assertEqual(g.status, "skipped")


class Usage(unittest.TestCase):
    def test_help(self):
        out = subprocess.run([sys.executable, SRC, "-h"], capture_output=True, text=True).stdout
        self.assertTrue(out.startswith("Usage: kvm-guest-reboot"), out)
        self.assertIn("-x [-i]", out)

    def test_bad_combination(self):
        p = subprocess.run([sys.executable, SRC, "-n", "-f"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)


COMPLETION = os.path.join(HERE, "..", "completions", "kvm-guest-reboot")


def complete(words):
    """COMPREPLY for the command line words (the last one is being completed)."""
    script = f"""
source {COMPLETION}
_kvm_guest_reboot_vms() {{ printf '%s\\n' vm-a vm-b other; }}
compopt() {{ :; }}
COMP_WORDS=({' '.join(repr(w) for w in words)})
COMP_CWORD={len(words) - 1}
_kvm_guest_reboot
printf '%s\\n' "${{COMPREPLY[@]}}"
"""
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if l]


class Completion(unittest.TestCase):
    def test_first_options(self):
        self.assertEqual(sorted(complete(["kvm-guest-reboot", "-"])),
                         sorted(["-h", "-l", "-n", "-f", "-w", "-o", "-c", "-x"]))

    def test_n_excludes_f(self):
        self.assertNotIn("-f", complete(["kvm-guest-reboot", "-n", "-"]))

    def test_vms(self):
        self.assertEqual(complete(["kvm-guest-reboot", "vm"]), ["vm-a", "vm-b"])
        self.assertEqual(complete(["kvm-guest-reboot", "vm-a", "vm"]), ["vm-b"])

    def test_os_list(self):
        self.assertEqual(complete(["kvm-guest-reboot", "-o", "debian,opensuse-l"]),
                         ["debian,opensuse-leap"])

    def test_exec(self):
        self.assertEqual(complete(["kvm-guest-reboot", "-x", "vm-a", ""]), ["--"])
        self.assertEqual(complete(["kvm-guest-reboot", "-x", "vm-a", "--", "sys"]), [])


class DetectScript(unittest.TestCase):
    def test_runs_and_reports_all_keys(self):
        out = subprocess.run(["sh", DETECT], capture_output=True, text=True, timeout=120).stdout
        keys = {l.split("=", 1)[0] for l in out.splitlines() if "=" in l}
        self.assertTrue({"REBOOT", "REBOOT_CHECKS", "SERVICES", "SERVICES_SOURCE", "SYSTEMD_REEXEC", "USER_REEXEC",
                         "UNMANAGED", "UPGRADING"} <= keys, out)
        checks = [l.split("=", 1)[1].split() for l in out.splitlines() if l.startswith("REBOOT_CHECKS=")][0]
        self.assertIn("modules", checks)


BOOT_ORDER = """[settings]
max_parallel_shutdowns = 2
shutdown_retry_interval = 1
shutdown_last = log
min_wait = 0
[start_order]
log  = 0.05
dns  = 0.05   # comment
web  =
"""


class BootOrderTests(unittest.TestCase):
    def order(self, text=BOOT_ORDER):
        d = mkdtemp()
        p = os.path.join(d, "vm-boot-order-2.conf")
        with open(p, "w") as f:
            f.write(text)
        return kgr.BootOrder(p)

    def test_read(self):
        o = self.order()
        self.assertEqual(o.start, [("log", 0.05), ("dns", 0.05), ("web", 0.0)])
        self.assertEqual(o.stop, ["web", "dns", "log"])
        self.assertEqual(o.last, ["log"])
        self.assertEqual(o.max_parallel_shutdowns, 2)
        self.assertEqual(o.shutdown_retry_interval, 1.0)

    def test_sorting(self):
        o = self.order()
        # VMs not in the start order: started last, shut down first
        self.assertEqual(o.start_sorted(["x", "web", "log"]), ["log", "web", "x"])
        self.assertEqual(o.stop_sorted(["log", "x", "dns", "web"]), (["x", "web", "dns"], ["log"]))
        self.assertEqual(o.wait_after("dns"), 0.05)
        self.assertEqual(o.wait_after("x"), 0.0)

    def test_stop_order_section(self):
        o = self.order(BOOT_ORDER + "[stop_order]\ndns\nweb\n")
        self.assertEqual(o.stop, ["dns", "web"])

    def test_missing_file_and_errors(self):
        o = kgr.BootOrder("/nonexistent/vm-boot-order-2.conf")
        self.assertEqual((o.start, o.stop, o.last, o.max_parallel_shutdowns), ([], [], [], 5))
        self.assertEqual(o.stop_sorted(["b", "a"]), (["b", "a"], []))
        with self.assertRaises(kgr.Error):
            self.order("[settings]\nmax_parallel_shutdowns = 0\n")
        with self.assertRaises(kgr.Error):
            self.order("[settings]\nmin_wait = x\n")


class MultiVirsh(FakeVirsh):
    """Several VMs; a shutdown takes a moment; records how many were shutting down at once."""

    def __init__(self, names, outputs_per_vm=1):
        super().__init__([])
        self.states = {n: "running" for n in names}
        self.outs = {n: [detect_text()] * outputs_per_vm for n in names}
        self.lock = threading.Lock()
        self.stopping = set()
        self.most = 0
        self.off_when_requested = {}

    def state(self, dom):
        return self.states[dom]

    def run(self, *a, **k):
        with self.lock:
            self.calls.append(a)
            vm = a[1] if len(a) > 1 else None
            if a[0] == "shutdown" and vm not in self.stopping and self.states[vm] == "running":
                self.off_when_requested[vm] = sorted(n for n, st in self.states.items() if st == "shut off")
                self.stopping.add(vm)
                self.most = max(self.most, len(self.stopping))
                threading.Timer(0.3, self._off, (vm,)).start()
            elif a[0] == "start":
                self.states[vm] = "running"
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    def _off(self, vm):
        with self.lock:
            self.states[vm] = "shut off"
            self.stopping.discard(vm)

    def guest_exec(self, dom, argv, stdin=None, timeout=120):
        if argv[:2] == ["/bin/sh", "-s"]:
            return 0, self.outs[dom].pop(0), ""
        return super().guest_exec(dom, argv, stdin, timeout)


class RebootBatch(unittest.TestCase):
    def setUp(self):
        for st in (kgr.Run.stopped, kgr.Run.requested, kgr.Run.left_running, kgr.Run.starting):
            st.clear()
    def test_order_parallel_and_last(self):
        names = ["web", "x", "dns", "log", "y"]
        v = MultiVirsh(names)
        d = mkdtemp()
        p = os.path.join(d, "o.conf")
        with open(p, "w") as f:
            f.write(BOOT_ORDER)
        order = kgr.BootOrder(p)
        gs = []
        for n in names:
            g = kgr.VM(n)
            g.status, g.action, g.items, g.described, g.det = "ready", "reboot", ["r"], "reboot (r)", {"cold": True}
            gs.append(g)
        cfg = dict(kgr.DEFAULTS, SHUTDOWN_TIMEOUT="20", BOOT_TIMEOUT="5", HOST_QEMU="ignore",
                   PENDING_CONFIG="ignore", HOST_FIRMWARE="ignore")
        kgr.reboot_vms(v, gs, cfg, "", order)
        self.assertEqual([g.status for g in gs], ["done"] * 5, [g.result for g in gs])
        shutdowns = [c[1] for c in v.calls if c[0] == "shutdown"]
        starts = [c[1] for c in v.calls if c[0] == "start"]
        # unknown VMs first, then the stop order; shutdown_last after all others are off
        self.assertEqual(shutdowns[:2], ["x", "y"])
        self.assertEqual(shutdowns[-1], "log")
        self.assertEqual(v.off_when_requested["log"], ["dns", "web", "x", "y"])
        self.assertEqual(v.most, 2)
        # start order, unknown VMs last
        self.assertEqual(starts, ["log", "dns", "web", "x", "y"])
        self.assertFalse(kgr.Run.stopped or kgr.Run.requested or kgr.Run.left_running)

    def test_vm_left_running_is_not_started(self):
        v = MultiVirsh(["a", "b"])
        orig = v.run
        v.run = lambda *a, **k: (v.calls.append(a), None)[1] if a[:2] == ("shutdown", "a") else orig(*a, **k)
        gs = []
        for n in ("a", "b"):
            g = kgr.VM(n)
            g.status, g.action, g.items, g.described, g.det = "ready", "reboot", ["r"], "reboot (r)", {"cold": True}
            gs.append(g)
        cfg = dict(kgr.DEFAULTS, SHUTDOWN_TIMEOUT="1", BOOT_TIMEOUT="5", HOST_QEMU="ignore",
                   PENDING_CONFIG="ignore", HOST_FIRMWARE="ignore")
        kgr.reboot_vms(v, gs, cfg, "", kgr.BootOrder())
        self.assertEqual(gs[0].status, "failed")
        self.assertIn("left running", gs[0].result)
        self.assertEqual(gs[1].status, "done", gs[1].result)
        self.assertNotIn(("start", "a"), v.calls)

    def test_wait_after_start_without_disk(self):
        o = kgr.BootOrder()
        t = time.monotonic()
        kgr.wait_after_start(o, 0.3, LOG)
        self.assertGreaterEqual(time.monotonic() - t, 0.29)


class FailurePaths(unittest.TestCase):
    def setUp(self):
        for st in (kgr.Run.stopped, kgr.Run.requested, kgr.Run.left_running, kgr.Run.starting):
            st.clear()
        kgr.Run.interrupted = False
    CFG = dict(kgr.DEFAULTS, BOOT_TIMEOUT="5", HOST_QEMU="ignore", PENDING_CONFIG="ignore", HOST_FIRMWARE="ignore")

    @staticmethod
    def gs(*names):
        out = []
        for n in names:
            g = kgr.VM(n)
            g.status, g.action, g.items, g.described, g.det = "ready", "reboot", ["r"], "reboot (r)", {"cold": True}
            out.append(g)
        return out

    @staticmethod
    def order(text):
        d = mkdtemp()
        p = os.path.join(d, "o.conf")
        with open(p, "w") as f:
            f.write(text)
        return kgr.BootOrder(p)

    def test_late_poweroff_after_timeout_is_started(self):
        v = MultiVirsh(["a", "b", "c"])
        orig = v.run
        def run(*a, **k):
            if a[:2] == ("shutdown", "a"):     # goes off only after SHUTDOWN_TIMEOUT
                v.calls.append(a)
                if "a" not in v.stopping:
                    v.stopping.add("a")
                    threading.Timer(2.5, v._off, ("a",)).start()
                return types.SimpleNamespace(stdout="", stderr="", returncode=0)
            return orig(*a, **k)
        v.run = run
        gs = self.gs("a", "b", "c")
        order = self.order("[settings]\nmin_wait = 0\n[start_order]\nb = 1.5\nc = 0\n")
        kgr.reboot_vms(v, gs, dict(self.CFG, SHUTDOWN_TIMEOUT="1"), "", order)
        self.assertEqual(gs[0].status, "failed")
        self.assertIn("left running", gs[0].result)
        self.assertIn("went off later and was started again", gs[0].result)
        self.assertEqual(v.states["a"], "running")
        self.assertEqual([g.status for g in gs[1:]], ["done", "done"], [g.result for g in gs])
        self.assertFalse(kgr.Run.stopped or kgr.Run.requested or kgr.Run.left_running)

    def late_virsh(self, names, delay):
        v = MultiVirsh(names)
        orig = v.run
        def run(*a, **k):
            if a[:2] == ("shutdown", "a"):     # goes off only after SHUTDOWN_TIMEOUT
                v.calls.append(a)
                if "a" not in v.stopping:
                    v.stopping.add("a")
                    threading.Timer(delay, v._off, ("a",)).start()
                return types.SimpleNamespace(stdout="", stderr="", returncode=0)
            return orig(*a, **k)
        v.run = run
        return v

    def test_only_vm_goes_off_late_is_started(self):
        v = self.late_virsh(["a"], 3)       # after the (empty) start phase
        gs = self.gs("a")
        kgr.reboot_vms(v, gs, dict(self.CFG, SHUTDOWN_TIMEOUT="2"), "", kgr.BootOrder())
        self.assertEqual(v.states["a"], "running")
        self.assertIn(("start", "a"), v.calls)
        self.assertIn("went off later and was started again", gs[0].result)
        self.assertFalse(kgr.Run.stopped or kgr.Run.requested or kgr.Run.left_running)

    def test_queued_shutdown_not_sent_after_interrupt(self):
        v = MultiVirsh(["a"])
        kgr.Run.interrupted = True
        try:
            problem = kgr.stop_vm(v, self.gs("a")[0], dict(self.CFG, SHUTDOWN_TIMEOUT="5"), kgr.BootOrder())
        finally:
            kgr.Run.interrupted = False
        self.assertIn("interrupted", problem)
        self.assertNotIn(("shutdown", "a"), v.calls)
        self.assertFalse(kgr.Run.stopped)

    def test_shutdown_last_skipped_when_another_vm_stays_up(self):
        v = MultiVirsh(["a", "log"])
        orig = v.run
        v.run = lambda *a, **k: (v.calls.append(a), None)[1] if a[:2] == ("shutdown", "a") else orig(*a, **k)
        gs = self.gs("a", "log")
        order = self.order("[settings]\nshutdown_last = log\n")
        kgr.reboot_vms(v, gs, dict(self.CFG, SHUTDOWN_TIMEOUT="1"), "", order)
        self.assertNotIn(("shutdown", "log"), v.calls)
        self.assertEqual(gs[1].status, "failed")
        self.assertIn("shutdown_last", gs[1].result)
        self.assertEqual(v.states, {"a": "running", "log": "running"})

    def test_exception_in_start_phase_still_starts_the_vms(self):
        v = MultiVirsh(["a", "b"])
        orig = v.run
        def run(*a, **k):
            if a[:2] == ("start", "a") and k.get("check", True):
                raise RuntimeError("bug")
            return orig(*a, **k)
        v.run = run
        gs = self.gs("a", "b")
        kgr.reboot_vms(v, gs, dict(self.CFG, SHUTDOWN_TIMEOUT="5"), "", kgr.BootOrder())
        self.assertEqual(v.states, {"a": "running", "b": "running"})
        self.assertIn("internal error", gs[0].result)
        self.assertEqual(gs[1].status, "done", gs[1].result)

    def test_transient_refused_before_the_pre_hook(self):
        d = mkdtemp()
        hook, log = os.path.join(d, "g1"), os.path.join(d, "trace")
        with open(hook, "w") as f:
            f.write(f'#!/bin/sh\necho "$1" >> {log}\n')
        os.chmod(hook, 0o755)
        g = self.gs("g1")[0]
        g.hook = hook
        v = FakeVirsh([], persistent=False)
        kgr.act(v, [g], dict(self.CFG, HOOK_DIR=d), "", kgr.BootOrder())
        self.assertEqual(g.status, "failed")
        self.assertFalse(os.path.exists(log), "the pre hook ran")

    def test_signal_handler_starts_the_vms_again(self):
        v = MultiVirsh(["a", "b", "c", "d"])
        v.states.update(a="shut off", b="shut off")
        exits = []
        orig_exit, orig_out = kgr.os._exit, kgr._out
        kgr.os._exit = lambda code: exits.append(code)
        kgr._out = lambda text: None
        try:
            kgr.Run.virsh, kgr.Run.interrupted, kgr.Run.shutdown_timeout = v, False, 2
            kgr.Run.stopped |= {"a", "b", "c", "d"}
            kgr.Run.requested |= {"a", "c", "d"}     # b never got the request: not waited for
            kgr.Run.starting |= {"d"}               # d is being started: not waited for
            t0 = time.monotonic()
            kgr.interrupted(signal.SIGINT, None)
            waited = time.monotonic() - t0
        finally:
            kgr.os._exit, kgr._out = orig_exit, orig_out
            kgr.Run.interrupted = False
            kgr.Run.stopped.clear(); kgr.Run.requested.clear(); kgr.Run.starting.clear()
        self.assertEqual(exits, [130])
        self.assertIn(("start", "a"), v.calls)
        self.assertNotIn(("start", "b"), v.calls)   # not shut down by us
        self.assertNotIn(("start", "c"), v.calls)   # still running after the wait
        self.assertNotIn(("start", "d"), v.calls)   # running: started already
        self.assertLess(waited, 3.5)                # c only: SHUTDOWN_TIMEOUT 2 s


if __name__ == "__main__":
    unittest.main()
