"""What the result of a service depends on, as far as Ararat can see it."""

from std.collections import List
from std.python import Python, PythonObject
from src.core.workflow_node import WorkflowNode
from src.infra.launcher import output_summary


def _sha256(data: PythonObject) raises -> String:
    return String(Python.import_module("hashlib").sha256(data).hexdigest())


def text_sha256(text: String) raises -> String:
    return _sha256(PythonObject(text).encode("utf-8"))


def _hash_file(path: PythonObject) raises -> String:
    var file = Python.import_module("builtins").open(path, "rb")
    try:
        return String(Python.import_module("hashlib").file_digest(file, "sha256").hexdigest())
    finally:
        file.close()


def _imported_modules(source: PythonObject) raises -> PythonObject:
    """
    The modules a Python file imports, also inside functions, with the packages around them, as (level, name).
    The level is the number of dots before the name, so it is 0 for an absolute import. Must find what
    imported_modules in scripts/run_bundle.py finds, so that a bundle holds the files a result depends on.
    """
    var ast = Python.import_module("ast")
    var builtins = Python.import_module("builtins")
    var names = builtins.set()
    var tree: PythonObject
    try:
        tree = ast.parse(source)
    except:
        return names^  # Not Python. The file itself still counts.
    for item in ast.walk(tree):
        var prefix = String("")
        var level = PythonObject(0)
        if builtins.isinstance(item, ast.ImportFrom):
            level = item.level
            if item.module is not None:
                prefix = String(item.module) + "."
        elif not builtins.isinstance(item, ast.Import):
            continue
        for entry in item.names:
            names.add(Python.tuple(level, prefix + String(entry.name)))
    var parts = builtins.set()
    for entry in names:
        var pieces = entry[1].split(".")
        for i in range(1, len(pieces) + 1):
            parts.add(Python.tuple(entry[0], PythonObject(".").join(pieces[:i])))
    return builtins.sorted(parts)


def _collect_script(script: String) raises -> PythonObject:
    """
    A local script and the modules next to it or in the folders above it that it imports: path -> digest.
    Paths below the working directory are relative, so that workers in different checkouts agree.
    The dots of a relative import name one folder, counted from where Python found the importing file. If that
    is a link, it is not the folder of the file itself. Must find what collect_script in scripts/run_bundle.py finds.
    """
    var pathlib = Python.import_module("pathlib")
    var root = pathlib.Path.cwd().resolve()
    var digests = Python.dict()
    var seen = Python.import_module("builtins").set()
    var waiting = Python.list(pathlib.Path(script).resolve())
    while len(waiting) > 0:
        var place = waiting.pop()
        if place in seen:
            continue
        seen.add(place)
        var file = place.resolve()
        var inside = Bool(file.is_relative_to(root))
        var name = file.relative_to(root).as_posix() if inside else file.as_posix()
        var source = file.read_bytes()
        digests[name] = _sha256(source)
        if String(file.suffix) != ".py":
            continue
        for entry in _imported_modules(source):
            var level = Int(py=entry[0])
            var relative = entry[1].replace(".", "/")
            var folder = file.parent
            if level > 0:
                var above = place.parents
                if level > len(above):
                    continue
                folder = above[level - 1]
                if Bool(place.is_relative_to(root)) and not Bool(folder.is_relative_to(root)):
                    continue
            while True:
                var found = folder.joinpath(relative + ".py")
                var package = folder.joinpath(relative, "__init__.py")
                # Python prefers the package.
                if not Bool(found.is_file()) or (level > 0 and Bool(package.is_file())):
                    found = package
                if Bool(found.is_file()):
                    waiting.append(found)
                    break
                if level > 0 or not inside or Bool(folder == root):
                    break
                folder = folder.parent
    return digests^


def _image_id(image: String) raises -> String:
    """The ID of a local Docker image, which changes whenever its content does."""
    var result = Python.import_module("subprocess").run(
        Python.list("docker", "image", "inspect", "--format", "{{.Id}}", image), capture_output=True, text=True, timeout=30
    )
    if Int(py=result.returncode) != 0:
        raise Error("Docker has no local image " + image + " yet")
    return output_summary(String(result.stdout))


struct Fingerprint(Copyable, Movable):
    """Two executions with the same key had the same code, settings and input. It has no key if that is unknown."""

    var key: String
    var parts: String  # The JSON object that the key is the digest of.
    var problem: String  # Why there is no key.

    def __init__(out self):
        self.key = ""
        self.parts = ""
        self.problem = ""

    @staticmethod
    def of(
        platform: String, image: String, arguments: String, json_fields: String, files: String, input: Optional[String]
    ) -> Self:
        var result = Self()
        try:
            result.parts = _describe(platform, image, arguments, json_fields, files, input)
            result.key = text_sha256(result.parts)
        except error:
            result.problem = String(error)
        return result^


def fingerprint_of(node: WorkflowNode, input: Optional[String]) -> Fingerprint:
    return Fingerprint.of(node.platform, node.image, node.arguments, node.json_fields, node.reuse.files, input)


def _describe(
    platform: String, image: String, arguments: String, json_fields: String, files: String, input: Optional[String]
) raises -> String:
    var json = Python.import_module("json")
    var os = Python.import_module("os")
    var parts = Python.dict()
    parts["version"] = 1  # Raise it when a new release of Ararat starts services differently.
    parts["platform"] = platform
    parts["image"] = image
    parts["arguments"] = json.loads(arguments if arguments != "" else "[]")
    parts["json_fields"] = json.loads(json_fields if json_fields != "" else "{}")
    parts["input"] = text_sha256(input.value()) if input else String("")
    if platform == "docker":
        var code = Python.dict()
        code[image] = _image_id(image)
        parts["code"] = code
    elif platform == "local":
        parts["code"] = _collect_script(image)
        parts["python"] = Python.import_module("platform").python_version()
    else:
        if not Bool(os.path.isfile(image)):
            raise Error(image + " is not an image file, so a change of it would go unnoticed")
        var code = Python.dict()
        code[image] = _hash_file(image)
        parts["code"] = code
    var data = Python.dict()
    if files != "":
        for path in json.loads(files):
            data[path] = _hash_file(path)
    parts["files"] = data
    return String(json.dumps(parts, sort_keys=True, ensure_ascii=False))


def _compare_files(old: PythonObject, new: PythonObject, mut changes: List[String]) raises:
    for path in new:
        if path not in old:
            changes.append("now depends on " + String(path))
        elif Bool(old[path] != new[path]):
            changes.append(String(path) + " changed")
    for path in old:
        if path not in new:
            changes.append("no longer depends on " + String(path))


def describe_changes(old_parts: String, new_parts: String) raises -> List[String]:
    """What differs between two executions of the same service."""
    var json = Python.import_module("json")
    var old = json.loads(old_parts)
    var new = json.loads(new_parts)
    var changes = List[String]()
    if Bool(old["platform"] != new["platform"]):
        changes.append("platform changed from " + String(old["platform"]) + " to " + String(new["platform"]))
    if Bool(old["arguments"] != new["arguments"]):
        var shlex = Python.import_module("shlex")
        changes.append("arguments changed from '" + String(shlex.join(old["arguments"])) + "' to '" + String(shlex.join(new["arguments"])) + "'")
    _compare_files(old["code"], new["code"], changes)
    _compare_files(old["files"], new["files"], changes)
    if Bool(old["input"] != new["input"]):
        changes.append("its input changed")
    if Bool(old["json_fields"] != new["json_fields"]):
        changes.append("json_fields changed")
    if Bool(old.get("python") != new.get("python")):
        changes.append("Python changed from " + String(old.get("python")) + " to " + String(new.get("python")))
    if Bool(old["version"] != new["version"]):
        changes.append("Ararat starts services differently now")
    return changes^
