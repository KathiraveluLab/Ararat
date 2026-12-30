from std.collections import List
from std.python import Python, PythonObject
from src.infra.saved_results import ResultStore, SavedResult, max_saved_results, read_entry


struct Neo4jResults(Copyable, Movable, ResultStore):
    """
    One :SavedResult per result, shared by all workers. Loading a workflow deletes the nodes, hyperedges and
    execution records of the one before, but not these.
    """

    var driver: PythonObject

    def __init__(out self, driver: PythonObject):
        self.driver = driver.copy()

    def _run(self, query: String, parameters: PythonObject) raises -> PythonObject:
        # Neo4j warns about every name it has not seen yet, which is normal before the first result.
        var session = self.driver.session(notifications_min_severity="OFF")
        try:
            return Python.import_module("builtins").list(session.run(query, parameters))
        finally:
            session.close()

    def prepare(self) raises:
        """Two workers that save the same result at once must not store it twice."""
        _ = self._run(
            "CREATE CONSTRAINT saved_result_key IF NOT EXISTS FOR (s:SavedResult) REQUIRE s.key IS UNIQUE", Python.dict()
        )

    def find(self, key: String) raises -> Optional[SavedResult]:
        var parameters = Python.dict()
        parameters["key"] = key
        var rows = self._run(
            "MATCH (s:SavedResult {key: $key}) SET s.used_ms = datetime.realtime().epochMillis RETURN s.entry AS entry",
            parameters,
        )
        if len(rows) == 0:
            return None
        return read_entry(String(rows[0]["entry"]), key)

    def similar(self, image: String) raises -> List[SavedResult]:
        var parameters = Python.dict()
        parameters["image"] = image
        var results = List[SavedResult]()
        for row in self._run(
            "MATCH (s:SavedResult {image: $image}) RETURN s.key AS key, s.entry AS entry ORDER BY s.used_ms DESC", parameters
        ):
            var result = read_entry(String(row["entry"]), String(row["key"]))
            if result:
                results.append(result.value().copy())
        return results^

    def save(self, result: SavedResult) raises:
        var parameters = Python.dict()
        parameters["key"] = result.key
        parameters["image"] = Python.import_module("json").loads(result.parts)["image"]
        parameters["entry"] = result.to_text()
        parameters["limit"] = max_saved_results()
        _ = self._run(
            "MERGE (s:SavedResult {key: $key}) "
            "SET s.image = $image, s.entry = $entry, s.used_ms = datetime.realtime().epochMillis",
            parameters,
        )
        _ = self._run("MATCH (s:SavedResult) WITH s ORDER BY s.used_ms DESC SKIP $limit DELETE s", parameters)

    def clear(self) raises -> Int:
        var rows = self._run(
            "MATCH (s:SavedResult) WITH collect(s) AS saved "
            "FOREACH (s IN saved | DELETE s) RETURN size(saved) AS count",
            Python.dict(),
        )
        return Int(py=rows[0]["count"])
