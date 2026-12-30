"""Results of earlier executions, kept so that a service does not have to run again for the same result."""

from std.collections import List
from std.python import Python, PythonObject
from src.infra.fingerprint import Fingerprint, text_sha256


def max_saved_results() -> Int:
    """How many results are kept. Those that were not used for the longest time are removed first."""
    return 500


struct SavedResult(Copyable, Movable):
    var key: String
    var parts: String
    var node_name: String
    var output: String  # The JSON output, byte for byte.
    var summary: String  # The start of what the service printed, with the digest and size of all of it.
    var stdout_sha256: String
    var stdout_bytes: Int
    var execution_id: String
    var worker_id: String
    var finished_at: String

    def __init__(
        out self, fingerprint: Fingerprint, node_name: String, output: String, stdout: String,
        execution_id: String, worker_id: String,
    ) raises:
        var datetime = Python.import_module("datetime")
        self.key = fingerprint.key
        self.parts = fingerprint.parts
        self.node_name = node_name
        self.output = output
        self.summary = String(PythonObject(stdout).strip()[:256])
        self.stdout_sha256 = text_sha256(stdout)
        self.stdout_bytes = Int(py=PythonObject(stdout).encode("utf-8").__len__())
        self.execution_id = execution_id
        self.worker_id = worker_id
        self.finished_at = String(datetime.datetime.now(datetime.timezone.utc).isoformat())

    def __init__(out self, text: String) raises:
        """Read what to_text wrote. Raises an error if the text was damaged or changed."""
        var entry = Python.import_module("json").loads(text)
        self.parts = String(entry["parts"])
        self.key = text_sha256(self.parts)
        self.node_name = String(entry["node_name"])
        self.output = String(entry["output"])
        self.summary = String(entry["summary"])
        self.stdout_sha256 = String(entry["stdout_sha256"])
        self.stdout_bytes = Int(py=entry["stdout_bytes"])
        self.execution_id = String(entry["execution_id"])
        self.worker_id = String(entry["worker_id"])
        self.finished_at = String(entry["finished_at"])
        if text_sha256(self.output) != String(entry["output_sha256"]):
            raise Error("The saved output does not match its digest")

    def to_text(self) raises -> String:
        var entry = Python.dict()
        entry["parts"] = self.parts
        entry["node_name"] = self.node_name
        entry["output"] = self.output
        entry["output_sha256"] = text_sha256(self.output)
        entry["summary"] = self.summary
        entry["stdout_sha256"] = self.stdout_sha256
        entry["stdout_bytes"] = self.stdout_bytes
        entry["execution_id"] = self.execution_id
        entry["worker_id"] = self.worker_id
        entry["finished_at"] = self.finished_at
        return String(Python.import_module("json").dumps(entry))

    def when(self) raises -> String:
        return String(PythonObject(self.finished_at)[:19].replace("T", " ")) + " UTC"


trait ResultStore:
    def find(self, key: String) raises -> Optional[SavedResult]:
        """The result with this fingerprint."""
        ...

    def similar(self, image: String) raises -> List[SavedResult]:
        """All results of the same script or image, the newest first."""
        ...

    def save(self, result: SavedResult) raises:
        ...

    def clear(self) raises -> Int:
        """Remove every result and return how many there were."""
        ...


def read_entry(text: String, key: String) -> Optional[SavedResult]:
    """A stored entry, or None if it is damaged. The service then simply runs again."""
    try:
        var result = SavedResult(text)
        if result.key == key:
            return result^
    except:
        pass
    print("   [Reuse] Ignoring the damaged saved result " + key)
    return None


def try_find[S: ResultStore](store: S, fingerprint: Fingerprint) -> Optional[SavedResult]:
    """The saved result, or None if there is none or the store cannot be read."""
    if fingerprint.key == "":
        return None
    try:
        return store.find(fingerprint.key)
    except error:
        print("   [Reuse] Could not look for a saved result: " + String(error))
        return None


def try_save[S: ResultStore](
    store: S, before: Fingerprint, after: Fingerprint, node_name: String, output: String, stdout: String,
    execution_id: String, worker_id: String,
):
    """
    Keep the result of a service that has completed. If a file changed while the service ran, nobody
    knows which version it read, so that result is not saved. An error here does not fail the node.
    """
    if before.key != after.key:
        print("   [Reuse] Not saving the result: the service or one of its files changed while it ran")
        return
    try:
        store.save(SavedResult(before, node_name, output, stdout, execution_id, worker_id))
    except error:
        print("   [Reuse] Could not save the result: " + String(error))


struct FileResults(Copyable, Movable, ResultStore):
    """One file per result in ARARAT_RESULTS_DIR or .ararat/results, for the in-memory backend."""

    var directory: String

    def __init__(out self) raises:
        self.directory = String(Python.import_module("os").getenv("ARARAT_RESULTS_DIR", ".ararat/results"))

    def _files(self) raises -> PythonObject:
        """The result files, the most recently used one first. Other files are left alone."""
        var builtins = Python.import_module("builtins")
        var pattern = Python.import_module("re").compile("[0-9a-f]{64}\\.json")
        var dated = builtins.list()
        for file in Python.import_module("pathlib").Path(self.directory).glob("*.json"):
            if pattern.fullmatch(file.name) is None:
                continue
            try:
                dated.append(Python.tuple(file.stat().st_mtime_ns, builtins.str(file)))
            except:
                pass  # Another run has just removed it.
        dated.sort(reverse=True)
        return dated^

    def _read(self, path: PythonObject) raises -> Optional[String]:
        try:
            var file = Python.import_module("builtins").open(path, encoding="utf-8")
            try:
                return String(file.read())
            finally:
                file.close()
        except error:
            if "No such file" in String(error):
                return None
            raise Error(String(error))

    def find(self, key: String) raises -> Optional[SavedResult]:
        var os = Python.import_module("os")
        var path = os.path.join(self.directory, key + ".json")
        var text = self._read(path)
        if not text:
            return None
        var result = read_entry(text.value(), key)
        if result:
            os.utime(path)
        return result^

    def similar(self, image: String) raises -> List[SavedResult]:
        var results = List[SavedResult]()
        var files = self._files()
        for i in range(len(files)):
            var path = files[i][1]
            var text = self._read(path)
            if not text:
                continue
            var result = read_entry(text.value(), String(Python.import_module("pathlib").Path(path).stem))
            if result and _is_image(result.value(), image):
                results.append(result.value().copy())
        return results^

    def save(self, result: SavedResult) raises:
        """Write next to the target first, so that no other run can read half a file."""
        var os = Python.import_module("os")
        os.makedirs(self.directory, exist_ok=True)
        var draft = Python.import_module("tempfile").mkstemp(dir=self.directory, suffix=".part")
        var file = os.fdopen(draft[0], "w", encoding="utf-8")
        try:
            file.write(result.to_text())
            file.close()
            os.replace(draft[1], os.path.join(self.directory, result.key + ".json"))
        except error:
            file.close()
            os.unlink(draft[1])
            raise Error(String(error))
        var files = self._files()
        for i in range(max_saved_results(), len(files)):
            Python.import_module("pathlib").Path(files[i][1]).unlink(missing_ok=True)

    def clear(self) raises -> Int:
        var files = self._files()
        for i in range(len(files)):
            Python.import_module("pathlib").Path(files[i][1]).unlink(missing_ok=True)
        return len(files)


def _is_image(result: SavedResult, image: String) raises -> Bool:
    return String(Python.import_module("json").loads(result.parts)["image"]) == image
