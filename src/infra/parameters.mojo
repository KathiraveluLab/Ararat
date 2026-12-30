from std.collections import Dict
from std.python import Python, PythonObject


def _kind(value: PythonObject) raises -> String:
    var builtins = Python.import_module("builtins")
    if builtins.isinstance(value, builtins.bool):  # Before number, because a Python bool is also an int.
        return "boolean"
    if builtins.isinstance(value, Python.tuple(builtins.int, builtins.float)):
        return "number" if Bool(Python.import_module("math").isfinite(value)) else ""
    return "string" if builtins.isinstance(value, builtins.str) else ""


def _parse_setting(name: String, text: String, kind: String) raises -> PythonObject:
    """The value of `--set name=text`. The value in the workflow file says of which type it has to be."""
    var builtins = Python.import_module("builtins")
    if kind == "string":
        return PythonObject(text)
    if kind == "boolean" and text in ("true", "false"):
        return PythonObject(text == "true")
    if kind == "number":
        try:
            return builtins.int(text)
        except:
            pass
        try:
            var value = builtins.float(text)
            if _kind(value) == "number":
                return value^
        except:
            pass
    raise Error("[Configuration Error] Parameter '" + name + "' is a " + kind + " in the workflow file, so it cannot be set to '" + text + "'")


struct Parameters(Movable):
    """
    The `parameters` of a workflow file. `${name}` in the arguments or the json_input of a node stands
    for the value of a parameter, which `--set name=value` can replace for one run.
    """

    var values: PythonObject  # Name -> value.
    var used: PythonObject  # The names that some node refers to.

    def __init__(out self, document: PythonObject, settings: Dict[String, String]) raises:
        var builtins = Python.import_module("builtins")
        self.values = Python.dict()
        self.used = builtins.set()
        var declared = document.get("parameters")
        if declared is not None:
            if not builtins.isinstance(declared, builtins.dict):
                raise Error("[Parser Error] Field 'parameters' must map names to values")
            var pattern = Python.import_module("re").compile("[A-Za-z_][A-Za-z0-9_]*")
            for name in declared:
                if not builtins.isinstance(name, builtins.str) or pattern.fullmatch(name) is None:
                    raise Error("[Parser Error] '" + String(name) + "' is not a usable parameter name. Use letters, digits and underscores")
                if _kind(declared[name]) == "":
                    raise Error("[Parser Error] Parameter '" + String(name) + "' must be a number, a string or a boolean")
                self.values[name] = declared[name]
        for item in settings.items():
            var name = PythonObject(item.key)
            if name not in self.values:
                raise Error("[Configuration Error] The workflow file has no parameter '" + item.key + "'")
            self.values[name] = _parse_setting(item.key, item.value, _kind(self.values[name]))

    def __moveinit__(out self, owned other: Self):
        self.values = other.values^
        self.used = other.used^

    def as_text(self, value: PythonObject) raises -> String:
        """A value the way a service receives it on its command line."""
        return String(value).lower() if _kind(value) == "boolean" else String(value)

    def fill_in(self, value: PythonObject, context: String, names: PythonObject) raises -> PythonObject:
        """
        The value with every `${name}` replaced, also inside lists and mappings. A string that is only
        `${name}` takes the type of the parameter. Adds the parameters it needed to `names`.
        """
        var builtins = Python.import_module("builtins")
        if builtins.isinstance(value, builtins.dict):
            var mapping = Python.dict()
            for key in value:
                mapping[key] = self.fill_in(value[key], context, names)
            return mapping^
        if builtins.isinstance(value, builtins.list):
            var items = builtins.list()
            for i in range(len(value)):
                items.append(self.fill_in(value[i], context, names))
            return items^
        if not builtins.isinstance(value, builtins.str):
            return value
        # The pieces at odd positions are the names.
        var pieces = Python.import_module("re").split("\\$\\{([^}]*)\\}", value)
        for i in range(1, len(pieces), 2):
            if pieces[i] not in self.values:
                raise Error("[Parser Error] " + context + " uses the parameter '" + String(pieces[i]) + "', which the workflow file does not declare")
            names.add(pieces[i])
            self.used.add(pieces[i])
        if len(pieces) == 3 and String(pieces[0]) == "" and String(pieces[2]) == "":
            return self.values[pieces[1]]
        for i in range(1, len(pieces), 2):
            pieces[i] = self.as_text(self.values[pieces[i]])
        return PythonObject("").join(pieces)

    def describe(self, names: PythonObject) raises -> String:
        """The values of these parameters as a JSON object, or an empty string if there are none."""
        if len(names) == 0:
            return ""
        var chosen = Python.dict()
        for name in Python.import_module("builtins").sorted(names):
            chosen[name] = self.values[name]
        return String(Python.import_module("json").dumps(chosen, ensure_ascii=False))

    def check_used(self) raises:
        """A parameter that changes nothing is a mistake, most likely in the name of another one."""
        for name in self.values:
            if name not in self.used:
                raise Error("[Parser Error] No node uses the parameter '" + String(name) + "'")
