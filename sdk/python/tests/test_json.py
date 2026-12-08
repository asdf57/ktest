import unittest

from ktest import Json, JSONError
from ktest._json import loads, plain

POD = Json({
    "metadata": {
        "name": "web-0",
        "labels": {
            "app": "web"
        }
    },
    "spec": {
        "containers": [{
            "name": "app",
            "ports": [{
                "containerPort": 80
            }]
        }, {
            "name": "sidecar"
        }]
    },
    "status": {
        "phase": "Running",
        "restarts": 2,
        "ready": True,
        "cpu": 0.5
    },
})


class JsonTest(unittest.TestCase):

    def test_typed_reads_along_a_path(self) -> None:
        self.assertEqual(POD.str("metadata", "name"), "web-0")
        self.assertEqual(POD.int("status", "restarts"), 2)
        self.assertEqual(POD.float("status", "cpu"), 0.5)
        self.assertTrue(POD.bool("status", "ready"))

    def test_an_int_reads_as_a_float_but_not_the_other_way(self) -> None:
        self.assertEqual(POD.float("status", "restarts"), 2.0)
        with self.assertRaises(JSONError):
            POD.int("status", "cpu")

    def test_missing_with_and_without_default(self) -> None:
        self.assertEqual(POD.str("metadata", "namespace", default="default"), "default")
        with self.assertRaisesRegex(JSONError, "namespace"):
            POD.str("metadata", "namespace")

    def test_wrong_type_names_the_path(self) -> None:
        with self.assertRaisesRegex(JSONError, r"metadata.*name.*string"):
            POD.int("metadata", "name")

    def test_a_default_does_not_hide_a_wrong_type(self) -> None:
        with self.assertRaises(JSONError):
            POD.int("metadata", "name", default=0)

    def test_obj_and_objs_chain_and_are_empty_when_missing(self) -> None:
        containers = POD.objs("spec", "containers")
        self.assertEqual([c.str("name") for c in containers], ["app", "sidecar"])
        self.assertEqual(containers[0].objs("ports")[0].int("containerPort"), 80)
        self.assertEqual(containers[1].objs("ports"), [])
        self.assertEqual(POD.obj("metadata", "annotations"), Json())
        self.assertEqual(POD.obj("metadata", "labels").str("app"), "web")

    def test_strs_and_has(self) -> None:
        self.assertEqual(Json({"groups": ["a", "b"]}).strs("groups"), ["a", "b"])
        with self.assertRaises(JSONError):
            Json({"groups": ["a", 1]}).strs("groups")
        self.assertTrue(POD.has("status", "phase"))
        self.assertFalse(POD.has("status", "reason"))

    def test_it_is_still_a_dict(self) -> None:
        self.assertIsInstance(POD, dict)
        self.assertEqual(Json({"a": 1}), {"a": 1})

    def test_loads_and_plain(self) -> None:
        self.assertEqual(loads('{"a": [1, 2.5, null, true]}'), {"a": [1, 2.5, None, True]})
        self.assertEqual(plain({"t": (1, 2)}), {"t": [1, 2]})


if __name__ == "__main__":
    unittest.main()
