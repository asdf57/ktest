import unittest
from collections.abc import Callable

from ktest import Json, param, seconds
from ktest._scenario import Param, Scenario, Value
from ktest.engine.core import Meta, ParamError, resolve_params


def meta(fn: Callable[..., None], params: dict[str, Param | Value]) -> Meta:
    """What the engine gets for a scenario `fn` declaring `params`."""
    return Meta.from_json(Scenario(fn, "s", params).describe())


class DurationTest(unittest.TestCase):

    def test_go_style_strings_and_plain_seconds(self) -> None:
        self.assertEqual(seconds("1h30m"), 5400)
        self.assertEqual(seconds("250ms"), 0.25)
        self.assertEqual(seconds("12"), 12)
        self.assertEqual(seconds(7), 7)

    def test_nonsense_is_rejected(self) -> None:
        for bad in ("soon", "10x", "m10", ""):
            with self.assertRaises(ValueError, msg=bad):
                seconds(bad)


class ParamTest(unittest.TestCase):

    def test_types_come_from_the_defaults(self) -> None:
        params = Json(
            Scenario(lambda t, loops, flag, wait, name: None, "s", {
                "loops": 0,
                "flag": True,
                "wait": param("duration", "30m"),
                "name": param(str)
            }).describe()).obj("params")
        self.assertEqual([params.str(p, "type") for p in ("loops", "flag", "wait", "name")],
                         ["int", "bool", "duration", "str"])
        self.assertFalse(params.bool("name", "has_default"))

    def test_a_param_must_be_an_argument(self) -> None:
        with self.assertRaises(TypeError):
            Scenario(lambda t: None, "s", {"loops": 0})

    def test_set_values_are_converted(self) -> None:
        m = meta(lambda t, loops, flag, rate, wait: None, {
            "loops": 0,
            "flag": False,
            "rate": 1.5,
            "wait": param("duration", "1m")
        })
        self.assertEqual(resolve_params(m, ["loops=40", "flag=true", "rate=2", "wait=90s"]), {
            "loops": 40,
            "flag": True,
            "rate": 2.0,
            "wait": "90s"
        })

    def test_defaults_fill_in(self) -> None:
        self.assertEqual(resolve_params(meta(lambda t, loops: None, {"loops": 3}), []), {"loops": 3})

    def test_bad_input_is_an_error(self) -> None:
        m = meta(lambda t, loops, node, mode: None, {
            "loops": 0,
            "node": param(str),
            "mode": param(str, "a", choices=["a", "b"])
        })
        cases: list[tuple[list[str], str]] = [(["node=x", "loops=many"], "loops"), ([], "node is required"),
                                              (["node=x", "typo=1"], "no such param"),
                                              (["node=x", "mode=c"], "not one of"), (["node"], "key=value")]
        for sets, message in cases:
            with self.assertRaisesRegex(ParamError, message):
                resolve_params(m, sets)


if __name__ == "__main__":
    unittest.main()
