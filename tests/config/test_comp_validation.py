"""The competition-author boundary: hostile Compfile/boxes.json/passwords.json values are refused."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from config.comp_validation import (validate_boxes, validate_comp_dir,
                                    validate_compfile, validate_packet_passwords)


def _box(**overrides):
    box = {"name": "web01", "last_octet": 2, "cpu": 2, "memory_mb": 2048,
           "disk_gb": 20, "template": "base-ubuntu24.04-fix"}
    box.update(overrides)
    return box


def _compfile(lines):
    directory = tempfile.mkdtemp()
    Path(directory, "Compfile").write_text("\n".join(lines) + "\n")
    return directory


class BoxesValidationTest(unittest.TestCase):
    def test_realistic_layout_is_accepted(self):
        validate_boxes([
            _box(),
            _box(name="dc01", last_octet=3, template="base-windows-server"),
            _box(name="fw01", last_octet=1, template="pfsense-provision",
                 unmanaged=True, in_path=True, disk_gb=None),
        ])

    def test_gateway_octet_is_only_for_the_appliance_that_owns_it(self):
        with self.assertRaises(SystemExit):
            validate_boxes([_box(last_octet=1)])
        validate_boxes([_box(name="fw01", last_octet=1, unmanaged=True, in_path=True)])
        validate_boxes([_box(name="fw01", last_octet=1, unmanaged=True)])
        validate_boxes([_box(name="fw01", last_octet=1, in_path=True)])

    def test_octet_out_of_range_and_non_integer(self):
        for value in (0, 255, 256, -5, 1.9, "2", True, None):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                validate_boxes([_box(last_octet=value)])

    def test_duplicate_octet_is_refused(self):
        with self.assertRaises(SystemExit):
            validate_boxes([_box(name="a", last_octet=2), _box(name="b", last_octet=2)])

    def test_hostile_box_name_and_template_are_refused(self):
        for name in ("web01; id", "web 01", "$(id)", "../etc", ""):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                validate_boxes([_box(name=name)])
        with self.assertRaises(SystemExit):
            validate_boxes([_box(template="tmpl; id")])

    def test_typed_fields(self):
        with self.assertRaises(SystemExit):
            validate_boxes([_box(cpu="2")])
        with self.assertRaises(SystemExit):
            validate_boxes([_box(memory_mb=2048.5)])
        with self.assertRaises(SystemExit):
            validate_boxes([_box(disk_gb=0)])
        validate_boxes([_box(disk_gb=None)])

    def test_box_count_is_capped(self):
        boxes = [_box(name=f"b{i}", last_octet=2 + i) for i in range(10)]
        validate_boxes(boxes)
        boxes.append(_box(name="b10", last_octet=12))
        with self.assertRaises(SystemExit):
            validate_boxes(boxes)


class CompfileValidationTest(unittest.TestCase):
    def test_repository_style_values_are_accepted(self):
        validate_compfile(_compfile([
            "name Example", "difficulty 5",
            "domain_prefix mira-", "domain_suffix .corp.sus",
            "red_yaml red-aggressive.yaml",
            "red.c2_prep_transports mtls,dns",
            "firewall_dnat 22->192.168.{tid}.2,80->10.0.0.242",
            "red.c2_callback_port 80",
            "red.c2_ip 10.0.0.242",
            "red.clef_url https://litellm.example",
            "quotient_ref fix/console-401",
        ]))
        validate_compfile(_compfile(["quotient_ref 0123456789abcdef0123456789abcdef01234567"]))

    def test_quotient_ref_injection_forms_are_refused(self):
        for ref in ("main; id", "$(id)", "main && id", "-upload-pack", "a b", "main|id"):
            with self.subTest(ref=ref), self.assertRaises(SystemExit):
                validate_compfile(_compfile([f"quotient_ref {ref}"]))

    def test_domain_grammar_is_composed_not_per_piece(self):
        with self.assertRaises(SystemExit):
            validate_compfile(_compfile(["domain_prefix team; id"]))
        with self.assertRaises(SystemExit):
            validate_compfile(_compfile(["domain_suffix .local; id"]))
        validate_compfile(_compfile(["domain_prefix acme-team", "domain_suffix .example.org"]))

    def test_red_and_firewall_values(self):
        for line in ("red_yaml ../outside.yaml", "red_yaml red.yaml; id",
                     "firewall_dnat 80->10.0.0.1; id", "firewall_dnat 70000->10.0.0.1",
                     "firewall_dnat 80->not-an-ip", "red.c2_callback_port port",
                     "red.c2_ip 10.0.0.1; id", "red.c2_prep_transports mtls; id",
                     "red.clef_url file:///etc/passwd"):
            with self.subTest(line=line), self.assertRaises(SystemExit):
                validate_compfile(_compfile([line]))


class PacketPasswordValidationTest(unittest.TestCase):
    def test_hostile_and_valid_passwords(self):
        validate_packet_passwords({
            "box_password": "B0x!pass",
            "credlists": {"linux": {"svc": "S3rvice!pw"}, "domain": {"Red": "Red123!x"}},
        })
        for password in ("", "has space", "has,comma", 'has"quote', "has'quote",
                         "has`tick", "has\\slash", "line\nbreak"):
            with self.subTest(password=password), self.assertRaises(SystemExit):
                validate_packet_passwords({"box_password": password})

    def test_shape(self):
        for data in ({"credlists": {"linux": {"u": 5}}}, {"credlists": []}, []):
            with self.subTest(data=data), self.assertRaises(SystemExit):
                validate_packet_passwords(data)


class CompDirValidationTest(unittest.TestCase):
    def test_reads_and_validates_boxes(self):
        directory = Path(tempfile.mkdtemp())
        (directory / "boxes.json").write_text(json.dumps([_box()]))
        (directory / "Compfile").write_text("name Example\n")
        validate_comp_dir(directory)
        (directory / "boxes.json").write_text(json.dumps([_box(last_octet=255)]))
        with self.assertRaises(SystemExit):
            validate_comp_dir(directory)


if __name__ == "__main__":
    unittest.main()
