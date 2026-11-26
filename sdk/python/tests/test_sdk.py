import unittest

from ktest import param, seconds
from ktest._scenario import Scenario


class SecondsTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(seconds("1h30m"), 5400)
        self.assertEqual(seconds("250ms"), 0.25)
        self.assertEqual(seconds("12"), 12)
        self.assertEqual(seconds(7), 7)

    def test_rejects(self):
        for bad in ("soon", "10x", "m10", ""):
            with self.assertRaises(ValueError):
                seconds(bad)


class ScenarioTest(unittest.TestCase):
    def test_describe_infers_types(self):
        def fn(t, loops, wait, flag, name):
            pass

        s = Scenario(fn, "s", ["node.exec"], {"loops": 0, "wait": param("duration", "30m"), "flag": True, "name": param(str)})
        params = s.describe()["params"]
        self.assertEqual(params["loops"], {"type": "int", "has_default": True, "doc": "", "default": 0})
        self.assertEqual(params["flag"]["type"], "bool")
        self.assertEqual(params["wait"]["type"], "duration")
        self.assertFalse(params["name"]["has_default"])

    def test_param_must_be_an_argument(self):
        def fn(t):
            pass

        with self.assertRaises(TypeError):
            Scenario(fn, "s", [], {"loops": 0})


if __name__ == "__main__":
    unittest.main()
