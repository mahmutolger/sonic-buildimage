"""Run with python3 -m unittest discover -s dockers/docker-orchagent/tests."""
import configparser
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

import jinja2

ROOT = Path(__file__).resolve().parents[3]
SWSS = ROOT / "dockers/docker-orchagent"
spec = importlib.util.spec_from_file_location("port_init", SWSS / "switchdev-port-init.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def environment():
    return jinja2.Environment(loader=jinja2.FileSystemLoader([str(SWSS), str(ROOT)]))


def config(text):
    result = configparser.ConfigParser(interpolation=None)
    result.read_string(text)
    return result


class MappingTests(unittest.TestCase):
    def test_lane_mapping_and_source_files_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            ports, lanes = Path(directory) / "ports", Path(directory) / "lanes"
            ports.write_text("# name lanes alias\nEthernet40 7,8 alias\nEthernet8 1,2 alias\n")
            lanes.write_text("eth0:9\neth1:2,1\neth2:7,8\n")
            before = (ports.read_bytes(), lanes.read_bytes())
            self.assertEqual(helper.load_mapping(ports, lanes), {"eth1": "Ethernet8", "eth2": "Ethernet40"})
            self.assertEqual(before, (ports.read_bytes(), lanes.read_bytes()))

    def test_present_absent_already_renamed_and_admin_state(self):
        links = [{"ifname": "eth0", "flags": ["UP"]}, {"ifname": "eth1", "flags": ["UP"]},
                 {"ifname": "Ethernet40", "flags": []}]
        run = Mock(return_value=Mock(stdout=json.dumps(links)))
        helper.initialize({"eth1": "Ethernet8", "eth2": "Ethernet40", "eth3": "Ethernet64"}, run)
        self.assertEqual([call.args[0] for call in run.call_args_list][1:], [
            ["ip", "link", "set", "dev", "eth1", "down"],
            ["ip", "link", "set", "dev", "eth1", "name", "Ethernet8"],
            ["ip", "link", "set", "dev", "Ethernet8", "up"]])
        run.reset_mock()
        run.return_value.stdout = json.dumps([{"ifname": "Ethernet8"}, {"ifname": "Ethernet40"}])
        helper.initialize({"eth1": "Ethernet8", "eth2": "Ethernet40"}, run)
        self.assertEqual(run.call_count, 1)

    def test_collision_fails_before_any_mutation(self):
        run = Mock(return_value=Mock(stdout=json.dumps([{"ifname": "eth1"}, {"ifname": "eth2"}, {"ifname": "Ethernet4"}])))
        with self.assertRaisesRegex(ValueError, "already exists"):
            helper.initialize({"eth1": "Ethernet0", "eth2": "Ethernet4"}, run)
        self.assertEqual(run.call_count, 1)

    def test_down_port_stays_down(self):
        run = Mock(return_value=Mock(stdout='[{"ifname":"eth1","flags":[]}]'))
        helper.initialize({"eth1": "Ethernet0"}, run)
        self.assertEqual(run.call_count, 3)


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.env = environment()
        self.context = dict(ENABLE_ASAN="n", DEVICE_METADATA={"localhost": {"switch_type": "switch"}})

    def test_standard_supervisor_and_health_unchanged(self):
        for name in ["supervisord.conf.j2", "critical_processes.j2", "watchdog_processes.j2"]:
            old = subprocess.check_output(["git", "show", "HEAD:dockers/docker-orchagent/" + name], cwd=ROOT, text=True)
            before = self.env.from_string(old).render(**self.context)
            after = self.env.get_template(name).render(QEMU_SWITCHDEV=False, **self.context)
            self.assertEqual([line for line in before.splitlines() if line.strip()],
                             [line for line in after.splitlines() if line.strip()])

    def test_switchdev_programs_and_health_agree(self):
        rendered = self.env.get_template("supervisord.conf.j2").render(QEMU_SWITCHDEV=True, **self.context)
        parsed = config(rendered)
        programs = {section.split(":", 1)[1] for section in parsed.sections() if section.startswith("program:")}
        expected = {"portsyncd", "portmgrd", "vlanmgrd", "intfmgrd", "nbrmgrd", "vrfmgrd", "aclmgrd", "mirrormgrd", "policermgrd", "nvgretunnelmgrd", "qosmgrd"}
        self.assertEqual(programs, expected | {"rsyslogd"})
        for name in expected:
            self.assertEqual(parsed["program:" + name]["dependent_startup_wait_for"],
                             "rsyslogd:running" if name == "portsyncd" else "portsyncd:running")
        critical = self.env.get_template("critical_processes.j2").render(QEMU_SWITCHDEV=True, **self.context)
        self.assertEqual(set(critical.split()), {"program:" + name for name in expected})
        watchdog = self.env.get_template("watchdog_processes.j2").render(QEMU_SWITCHDEV=True, **self.context)
        self.assertNotIn("program:orchagent", watchdog)
        self.assertNotIn("swssconfig", rendered)
        self.assertNotIn("syncd:", rendered.replace("portsyncd:", ""))

    def test_init_shell_and_mode(self):
        for switchdev in [False, True]:
            script = self.env.get_template("docker-init.j2").render(QEMU_SWITCHDEV=switchdev, **self.context)
            subprocess.run(["bash", "-n"], input=script, text=True, check=True)
            # Exercise the actual shell quoting before sonic-cfggen sees -a.
            assignment = script[script.index("CFGGEN_PARAMS="):script.index("VLAN=$(sonic-cfggen")]
            command = assignment + "\npython3 -c 'import sys,json; print(json.loads(sys.argv[sys.argv.index(\"-a\")+1])[\"QEMU_SWITCHDEV\"])' $CFGGEN_PARAMS\n"
            result = subprocess.run(["bash"], input=command, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), str(switchdev))
            self.assertEqual("/usr/bin/python3 /usr/bin/switchdev-port-init.py" in script, switchdev)
            if switchdev:
                self.assertNotIn("set -e", script)
                self.assertIn("if ! /usr/bin/python3 /usr/bin/switchdev-port-init.py; then", script)
                self.assertLess(script.index("switchdev-port-init.py"), script.index("exec /usr/local/bin/supervisord"))
                self.assertIn('\\"QEMU_SWITCHDEV\\":true', script)
                self.assertNotIn('cp /usr/share/sonic/templates/tunnel_packet_handler.conf', script)

    def test_syncd_is_inert(self):
        parsed = config((ROOT / "platform/vs/docker-syncd-vs/supervisord.switchdev.conf").read_text())
        self.assertEqual({section for section in parsed if section.startswith("program:")}, {"program:rsyslogd"})
        self.assertEqual((ROOT / "platform/vs/docker-syncd-vs/critical_processes.switchdev").read_text().strip(), "program:rsyslogd")

    def test_compile_flags_follow_build_mode(self):
        makefile = """CONFIGURED_ARCH=amd64
include rules/swss.mk
include rules/swss-common.mk
include rules/sairedis.mk
$(info SWSS=$($(SWSS)_BUILD_ENV))
$(info COMMON=$($(LIBSWSSCOMMON)_BUILD_ENV))
$(info SAIREDIS=$($(LIBSAIREDIS)_BUILD_ENV))
.PHONY: check
check: ; @:
"""
        for mode in ["n", "y"]:
            result = subprocess.run(["make", "--no-print-directory", "-f", "-", "ENABLE_SWITCHDEV=" + mode, "check"],
                                    cwd=ROOT, input=makefile, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.count("-DSWITCHDEV_FLAG"), 3 if mode == "y" else 0)

    def test_build_mode_docker_rendering(self):
        for mode, platform in [("n", "vs"), ("y", "vs"), ("y", "broadcom")]:
            env = environment()
            context = dict(ENABLE_SWITCHDEV=mode, CONFIGURED_PLATFORM=platform, ENABLE_ASAN="n",
                           CONFIGURED_ARCH="amd64", docker_orchagent_debs="", docker_orchagent_whls="",
                           docker_syncd_vs_debs="", DOCKER_USERNAME="test", DOCKER_USERTAG="test")
            rendered = env.get_template("Dockerfile.j2").render(**context)
            self.assertIn('QEMU_SWITCHDEV\\":' + str(mode == "y" and platform == "vs").lower(), rendered.replace('\\\\', ''))
            syncd = env.get_template("platform/vs/docker-syncd-vs/Dockerfile.j2").render(**context)
            self.assertEqual('COPY ["supervisord.switchdev.conf"' in syncd, mode == "y")


if __name__ == "__main__":
    unittest.main()
