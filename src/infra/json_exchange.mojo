from std.collections import List
from std.python import Python, PythonObject


def max_json_bytes() -> Int:
    """The largest JSON output a service may hand over. The Neo4j backend stores it on the node."""
    return 1_048_576


def json_type_names() -> List[String]:
    """The types a workflow can require of a JSON field."""
    return ["number", "string", "boolean", "array", "object"]


def _json_type(value: PythonObject) raises -> String:
    var builtins = Python.import_module("builtins")
    if value is None:
        return "null"
    if builtins.isinstance(value, builtins.bool):  # Before number, because a Python bool is also an int.
        return "boolean"
    if builtins.isinstance(value, Python.tuple(builtins.int, builtins.float)):
        return "number"
    if builtins.isinstance(value, builtins.str):
        return "string"
    return "array" if builtins.isinstance(value, builtins.list) else "object"


def check_fields(value: PythonObject, fields: String) raises:
    """Raise an error that names every field which is missing from the output or has another type."""
    if fields == "":
        return
    if _json_type(value) != "object":
        raise Error("The --json-out file holds " + _json_type(value) + ", but json_fields needs an object")
    var problems = String("")
    var required = Python.import_module("json").loads(fields)
    for name in required:
        var expected = String(required[name])
        if name not in value:
            problems += "; '" + String(name) + "' is missing"
        elif _json_type(value[name]) != expected:
            problems += "; '" + String(name) + "' is " + _json_type(value[name]) + " instead of " + expected
    if problems != "":
        raise Error("The --json-out file does not match json_fields" + problems)


struct JsonProducer(Copyable, Movable):
    """A service whose JSON output another service reads."""
    var node_id: Int
    var output: Optional[String]  # None until an active hyperedge delivers one.

    def __init__(out self, node_id: Int, output: Optional[String] = None):
        self.node_id = node_id
        self.output = output.copy()

    def __copyinit__(out self, other: Self):
        self.node_id = other.node_id
        self.output = other.output.copy()

    def __moveinit__(out self, owned other: Self):
        self.node_id = other.node_id
        self.output = other.output^


def add_producer(mut producers: List[JsonProducer], producer: JsonProducer):
    """Add a producer in ID order. One that several hyperedges connect to the same node counts once."""
    var position = 0
    while position < len(producers) and producers[position].node_id < producer.node_id:
        position += 1
    if position < len(producers) and producers[position].node_id == producer.node_id:
        if producer.output:
            producers[position].output = producer.output.copy()
        return
    producers.insert(position, producer.copy())


def combine_inputs(producers: List[JsonProducer], starting_input: String = "") -> Optional[String]:
    """
    The JSON text a service reads. Until a producer has delivered this is the starting input of the
    workflow file, or None if there is none.
    With one producer in the workflow it is exactly what that producer wrote. With several it is an
    object with one entry per producer that has delivered, under its node ID. The shape depends on the
    workflow only, so a service does not see it change while some producers are still missing.
    """
    if len(producers) == 1 and producers[0].output:
        return producers[0].output.copy()
    var text = String("")
    for i in range(len(producers)):
        if producers[i].output:
            text += "{" if text == "" else ", "
            text += "\"" + String(producers[i].node_id) + "\": " + producers[i].output.value()
    if text != "":
        return text + "}"
    if starting_input != "":
        return starting_input
    return None


def describe_inputs(producers: List[JsonProducer]) -> String:
    """Where the input comes from, for the log."""
    var names = String("")
    for i in range(len(producers)):
        if producers[i].output:
            names += (", " if names != "" else "") + String(producers[i].node_id)
    if names == "":
        return "the starting input of the workflow"
    return "the JSON output of node(s) " + names


struct JsonExchange(Movable):
    """
    The files through which one service receives and returns JSON: Ararat starts it with
    `--json-in <file>` (left out if there is no input yet) and `--json-out <file>`. Containers see
    the files under /ararat-data. A disabled exchange leaves the service as it is.
    """
    var enabled: Bool
    var input: Optional[String]
    var output: Optional[String]
    var rejected: Bool  # The last attempt exited with 0 but left no usable JSON.
    var _fields: String
    var _root: String
    var _in_container: Bool

    def __init__(out self):
        self.enabled = False
        self.input = None
        self.output = None
        self.rejected = False
        self._fields = ""
        self._root = ""
        self._in_container = False

    def __init__(out self, platform: String, input: Optional[String], fields: String = "") raises:
        self.enabled = True
        self.input = input.copy()
        self.output = None
        self.rejected = False
        self._fields = fields
        # Only the current user can enter this directory, so the one inside can be open to a
        # container that runs as another user.
        self._root = String(Python.import_module("tempfile").mkdtemp(prefix="ararat-data-"))
        self._in_container = platform in ("docker", "singularity", "apptainer")

    def __moveinit__(out self, owned other: Self):
        self.enabled = other.enabled
        self.input = other.input^
        self.output = other.output^
        self.rejected = other.rejected
        self._fields = other._fields^
        self._root = other._root^
        self._in_container = other._in_container

    def _host_directory(self) -> String:
        return self._root + "/data"

    def mount_arguments(self, platform: String) raises -> PythonObject:
        """What `docker run` or `singularity run` needs to show the files to the container."""
        if not self.enabled or not self._in_container:
            return Python.list()
        if platform == "docker":
            return Python.list("--mount", "type=bind,source=" + self._host_directory() + ",target=/ararat-data")
        return Python.list("--bind", self._host_directory() + ":/ararat-data")

    def service_arguments(self) raises -> PythonObject:
        """The arguments the service itself receives."""
        var arguments = Python.list()
        if not self.enabled:
            return arguments^
        var directory = String("/ararat-data") if self._in_container else self._host_directory()
        if self.input:
            arguments.append("--json-in")
            arguments.append(directory + "/in.json")
        arguments.append("--json-out")
        arguments.append(directory + "/out.json")
        return arguments^

    def prepare_attempt(mut self) raises:
        """Start every attempt with the same input and without files from the one before."""
        if not self.enabled:
            return
        self.output = None
        self.rejected = False
        var os = Python.import_module("os")
        var directory = self._host_directory()
        if Bool(os.path.isdir(directory)):
            # A container may leave files that this user cannot delete, but the directory can be moved.
            os.rename(directory, Python.import_module("tempfile").mktemp(prefix="attempt-", dir=self._root))
        os.mkdir(directory, 0o700)
        if self.input:
            var file = Python.import_module("builtins").open(directory + "/in.json", "w", encoding="utf-8", newline="")
            file.write(self.input.value())
            file.close()
        if self._in_container:
            if self.input:
                os.chmod(directory + "/in.json", 0o644)
            os.chmod(directory, 0o777)

    def collect_output(mut self) raises:
        """Read what a finished service wrote. Raises an error if it is not usable JSON."""
        if not self.enabled:
            return
        self.rejected = True
        self.output = self._read_output()
        self.rejected = False

    def _read_output(self) raises -> String:
        var os = Python.import_module("os")
        var stat = Python.import_module("stat")
        var limit = max_json_bytes()
        var descriptor: PythonObject
        try:
            # A container controls this path. Do not follow a link out of the directory or wait on a pipe.
            descriptor = os.open(
                self._host_directory() + "/out.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
        except error:
            if "No such file" in String(error):
                raise Error("The service wrote no file to --json-out")
            raise Error("Could not read the --json-out file: " + String(error))
        var file = os.fdopen(descriptor, "rb")
        var content: PythonObject
        try:
            if not Bool(stat.S_ISREG(os.fstat(file.fileno()).st_mode)):
                raise Error("The --json-out path is not a regular file")
            content = file.read(limit + 1)
        finally:
            file.close()
        if len(content) > limit:
            raise Error("The --json-out file is larger than " + String(limit) + " bytes")
        var text: PythonObject
        var value: PythonObject
        try:
            text = content.decode("utf-8")
            # Python also accepts NaN and Infinity, which other JSON readers reject.
            value = Python.import_module("json").loads(text, parse_constant=Python.import_module("builtins").int)
        except error:
            raise Error("The --json-out file is not valid JSON: " + String(error))
        check_fields(value, self._fields)
        return String(text)

    def close(mut self) raises:
        """Remove the files. Does nothing for a disabled exchange."""
        if self._root != "":
            Python.import_module("shutil").rmtree(self._root, ignore_errors=True)
            self._root = ""
