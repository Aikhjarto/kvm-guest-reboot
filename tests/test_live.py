#!/usr/bin/python3
# Live tests against the real KVM host: only with KGR_LIVE=1, as root, with
# running VMs that have a guest agent. They change nothing (no hooks, no
# reboot, no restart); they check that every check runs on every VM and gives
# well-formed results.
# Run: KGR_LIVE=1 python3 -m unittest discover -s tests -p 'test_live.py' -v
import importlib.machinery
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader("kgr_live", os.path.join(HERE, "..", "kvm-guest-reboot"))
spec = importlib.util.spec_from_loader("kgr_live", loader)
kgr = importlib.util.module_from_spec(spec)
loader.exec_module(kgr)
kgr.DETECT_PATHS = [os.path.join(HERE, "..", "guest-detect.sh")]

LIVE = os.environ.get("KGR_LIVE") == "1" and os.geteuid() == 0


@unittest.skipUnless(LIVE, "live tests: set KGR_LIVE=1 and run as root on a KVM host")
class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v = kgr.Virsh()
        cls.cfg = dict(kgr.DEFAULTS)
        cls.vms = [n for n in cls.v.running() if cls.v.agent_ping(n)]
        cls.script = kgr.load_detect_script()

    def test_vms_found(self):
        self.assertTrue(self.vms, "no running VM with a guest agent")

    def test_detect(self):
        for vm in self.vms:
            with self.subTest(vm=vm):
                _, det = kgr.detect(self.v, vm, self.script, self.cfg)
                self.assertIn("modules", det["checks"])
                self.assertIn("host-qemu", det["checks"])
                self.assertIn("firmware", det["checks"])
                if self.v.persistent(vm):
                    self.assertIn("config", det["checks"])
                kgr.plan(det, self.cfg)

    def test_state_and_qemu(self):
        for vm in self.vms:
            with self.subTest(vm=vm):
                self.assertEqual(self.v.state(vm), "running")
                self.assertIsNotNone(kgr.host_replaced(vm))
                self.assertTrue(kgr.firmware_files(self.v.xml(vm)), "no firmware file found")
                self.assertIsNotNone(kgr.firmware_changed(vm, self.v.xml(vm)))

    def test_running_vs_stored_without_changes(self):
        # the live XML of a VM compared with itself must not differ: the runtime
        # details are ignored the same way on both sides
        for vm in self.vms:
            with self.subTest(vm=vm):
                live = self.v.xml(vm)
                self.assertEqual(kgr.pending_config(live, live), [])

    def test_failed_units(self):
        for vm in self.vms:
            with self.subTest(vm=vm):
                self.assertIsNotNone(kgr.failed_units(self.v, vm, self.cfg))

    def test_host_services(self):
        self.assertIsInstance(kgr.host_services(), dict)


if __name__ == "__main__":
    unittest.main()
