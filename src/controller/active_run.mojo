"""
Protects a running workflow in Neo4j. Each load gets a run ID, which its nodes carry, and each process that works
on it is present as a :RunWorker for as long as it renews that. Both use Neo4j's clock.

    (:WorkflowRun {run_id, workflow_name, nodes, started_ms})      the loaded workflow
    (:RunWorker {member, run_id, worker_id, place, expires_ms})    a process that works on it
    (:RunLock {id: 'active'})                                      held while a workflow is loaded or joined
"""

from std.python import Python, PythonObject


comptime RUN_LOST = "[Run Error] The workflow of this worker"
comptime LOCK_ATTEMPTS = 5


def is_run_lost(message: String) -> Bool:
    """Whether a worker has to end because another workflow took the place of its own."""
    return message.startswith(RUN_LOST)


def _is_passing(message: String) -> Bool:
    """Whether Neo4j gave up a transaction because of another one, and expects it to be tried again."""
    return "TransientError" in message or "EntityNotFound" in message


struct ActiveRun(Movable):
    """
    The part that one process takes in a run. Without a run ID it belongs to none: it then takes nodes of whatever
    workflow is loaded, and only counts as present from a claim until it finds nothing to do.
    """

    var driver: PythonObject
    var lease_ms: Int
    var worker_id: String  # Only used in messages, like the place.
    var place: String
    var member: String  # Tells this process from the others, also if it loads several workflows in turn.
    var run_id: String  # The run that this process loaded or joined.
    var workflow_name: String
    var loading: String  # The run of a load that has not been committed.
    var present: Bool
    var renewed_ns: Int
    var keep: Bool  # Stay present after close(), because the same member goes on in another connection.

    def __init__(out self, driver: PythonObject, lease_ms: Int) raises:
        self.driver = driver.copy()
        self.lease_ms = lease_ms
        self.member = String(Python.import_module("uuid").uuid4())
        self.worker_id = ""
        var process = String(Python.import_module("os").getpid())
        self.place = String(Python.import_module("platform").node()) + ", process " + process
        self.run_id = ""
        self.workflow_name = ""
        self.loading = ""
        self.present = False
        self.renewed_ns = 0
        self.keep = False

    def _session(self) raises -> PythonObject:
        # Neo4j warns about every name it has not seen yet, which is normal in the database of an older version.
        return self.driver.session(notifications_min_severity="OFF")

    def _run(self, query: String, parameters: PythonObject) raises -> PythonObject:
        var session = self._session()
        try:
            return Python.import_module("builtins").list(session.run(query, parameters))
        finally:
            session.close()

    def _parameters(self) raises -> PythonObject:
        var parameters = Python.dict()
        parameters["run_id"] = self.run_id
        parameters["member"] = self.member
        parameters["lease_ms"] = self.lease_ms
        parameters["worker_id"] = self.worker_id
        parameters["place"] = self.place
        return parameters

    # Loading and joining

    def _begin(self, session: PythonObject, lock_nodes: Bool) raises -> PythonObject:
        """
        A transaction that no other start or join overlaps. With lock_nodes it also waits until busy workers have
        finished their writes, and keeps them from claiming or completing a node until it ends. The nodes are locked
        in the same order as in a hot-swap. A worker that completes a loop can still need one that is locked here
        while it holds another, so Neo4j may end this transaction and it is tried again.
        """
        var attempt = 1
        while True:
            var tx = session.begin_transaction()
            try:
                tx.run(
                    "MERGE (l:RunLock {id: 'active'}) SET l.taken_ms = datetime.realtime().epochMillis"
                ).consume()
                if lock_nodes:
                    # A placement holds the run while it writes, so take that before the nodes.
                    tx.run("MATCH (r:WorkflowRun) SET r._load_lock = true REMOVE r._load_lock").consume()
                    tx.run(
                        "MATCH (n:ServiceNode) WITH n ORDER BY n.id SET n._load_lock = true REMOVE n._load_lock"
                    ).consume()
                return tx
            except error:
                tx.close()
                if attempt == LOCK_ATTEMPTS or not _is_passing(String(error)):
                    raise Error(String(error))
            attempt += 1

    def _prepare(self) raises:
        """
        Two starts in an empty database have nothing else to lock, and must not create two locks. The very first ones
        can still get in each other's way here: Neo4j ends one of them, or finds the index of a constraint that
        another one has not finished.
        """
        var clock = Python.import_module("time")
        for constraint in [
            "run_lock IF NOT EXISTS FOR (l:RunLock) REQUIRE l.id",
            "run_id IF NOT EXISTS FOR (r:WorkflowRun) REQUIRE r.run_id",
            "run_worker IF NOT EXISTS FOR (w:RunWorker) REQUIRE w.member",
        ]:
            var attempt = 1
            while True:
                try:
                    _ = self._run("CREATE CONSTRAINT " + String(constraint) + " IS UNIQUE", Python.dict())
                    break
                except error:
                    var message = String(error)
                    if attempt == 10 or not (_is_passing(message) or "EquivalentSchemaRuleAlreadyExists" in message):
                        raise Error(message)
                clock.sleep(0.05 * Float64(attempt))
                attempt += 1

    def begin_load(mut self, session: PythonObject, nodes: Int, workflow_name: String, replace: Bool) raises -> PythonObject:
        """
        A transaction in which the caller replaces the saved workflow. Raises an error if another process still works
        on that, unless `replace` is set. Call loaded() once it is committed.
        """
        self._prepare()
        if not replace:
            # Usually this is the answer already, without making the busy workers wait. Without a lock, a run that is
            # just being replaced by the next one of a sweep has lost its name, so then the check below decides.
            var activity = self._run(self._activity(), self._parameters())
            if _name(activity) != "":
                self._refuse_if_active(activity)
        var tx = self._begin(session, lock_nodes=True)
        try:
            var activity = Python.import_module("builtins").list(tx.run(self._activity(), self._parameters()))
            if not replace:
                self._refuse_if_active(activity)
            elif len(activity) > 0:
                print("[Neo4j Orchestrator] Replacing " + _title(activity) + ", which was still running: " + _describe(activity))
            tx.run("MATCH (w:RunWorker) DELETE w").consume()
            tx.run("MATCH (r:WorkflowRun) DELETE r").consume()
            self.loading = _create_run(tx, self._parameters(), nodes, workflow_name)
            return tx
        except error:
            tx.close()
            raise Error(String(error))

    def loaded(mut self, workflow_name: String) raises:
        self.run_id = self.loading
        self.workflow_name = workflow_name
        self.loading = ""
        self._note_present()

    def join(mut self) raises -> Bool:
        """
        Work on the saved workflow and no other. Returns False if there is none. One that an older version loaded has
        no run yet, so it gets one here.
        """
        self._prepare()
        if self._join(adopt=False):
            return True
        return self._join(adopt=True)

    def _join(mut self, adopt: Bool) raises -> Bool:
        var session = self._session()
        try:
            var tx = self._begin(session, lock_nodes=adopt)
            try:
                var saved = tx.run(
                    "OPTIONAL MATCH (n:ServiceNode) WITH count(n) AS nodes, count(n.run_id) AS marked, "
                    "collect(DISTINCT n.run_id) AS run_ids OPTIONAL MATCH (r:WorkflowRun) WHERE r.run_id IN run_ids "
                    "RETURN nodes, marked = nodes AND size(run_ids) = 1 AND r IS NOT NULL AS has_run, "
                    "r.run_id AS run_id, coalesce(r.workflow_name, '') AS name"
                ).single()
                if Int(py=saved["nodes"]) == 0 or not (adopt or Bool(saved["has_run"])):
                    return False
                var parameters = self._parameters()
                if Bool(saved["has_run"]):
                    parameters["run_id"] = saved["run_id"]
                    _ = tx.run(_presence(), parameters).consume()
                else:
                    # What is left belongs to a workflow that an older version replaced.
                    tx.run("MATCH (w:RunWorker) DELETE w").consume()
                    tx.run("MATCH (r:WorkflowRun) DELETE r").consume()
                    parameters["run_id"] = _create_run(tx, parameters, Int(py=saved["nodes"]), "")
                    tx.run("MATCH (n:ServiceNode) SET n.run_id = $run_id", parameters).consume()
                tx.commit()
                self.run_id = String(parameters["run_id"])
                self.workflow_name = String(saved["name"])
                self._note_present()
                return True
            finally:
                tx.close()
        finally:
            session.close()

    def work_for(mut self, run_id: String) raises:
        """
        Work on a run in which the process that started this one is present. This one is a copy of that, so it has the
        same member ID: both renew one presence, and only the other one signs off.
        """
        self.run_id = run_id
        self._note_present()

    # Being present

    def _note_present(mut self) raises:
        self.present = True
        self.renewed_ns = Int(py=Python.import_module("time").monotonic_ns())

    def stay(mut self, worker_id: String = "", now: Bool = False) raises:
        """
        Say that this process still works on the run, often enough that it does not count as lost between two claims.
        Raises an error that is_run_lost recognizes if the run was replaced.
        """
        var waited_ms = (Int(py=Python.import_module("time").monotonic_ns()) - self.renewed_ns) // 1_000_000
        if self.present and waited_ms * 3 < self.lease_ms and not now:
            return
        if self.worker_id == "":
            self.worker_id = worker_id
        var found = len(self._run(_presence(), self._parameters())) > 0
        if self.run_id != "":
            self.check()
        # The database of an older version has no run, so there is nothing to be present in.
        if found:
            self._note_present()

    def try_to_stay(mut self, worker_id: String):
        """Before the claim of a long service ends with its result. Saving that matters more than any error here."""
        try:
            self.stay(worker_id)
        except:
            pass

    def rest(mut self) raises:
        """Nothing to do now. Raises an error if the reason is that the run was replaced."""
        if self.run_id != "":
            self.check()
        elif self.present:
            self.leave()

    def leave(mut self) raises:
        """Free the run at once. Otherwise it would seem active until the presence of this process expires."""
        _ = self._run("MATCH (w:RunWorker {member: $member}) DELETE w", self._parameters())
        self.present = False

    def close(mut self):
        if self.keep or not (self.present or self.loading != ""):
            return
        try:
            self.leave()
        except error:
            print("[Neo4j Orchestrator] Could not sign off, so the run may seem active for up to " + String(self.lease_ms)
                + " ms: " + String(error))

    def wait_for_helpers(mut self) raises:
        """
        For a process that runs several workflows one after another: wait until the workers that joined the last one
        have finished. Returns at once if this process is not present in a run.
        """
        var clock = Python.import_module("time")
        var told = False
        while True:
            var parameters = self._parameters()
            if len(self._run(
                "MATCH (w:RunWorker {member: $member}) "
                "SET w.expires_ms = datetime.realtime().epochMillis + $lease_ms RETURN w.member AS member", parameters
            )) == 0:
                return
            self.present = True  # So that close() signs off, even if the next workflow is never loaded.
            var activity = self._run(self._activity(), parameters)
            if len(activity) == 0:
                return
            if not told:
                print("[Neo4j Orchestrator] Waiting for the other workers of the last run: " + _describe(activity))
                told = True
            clock.sleep(0.1)

    # Belonging to the run

    def node_condition(self) -> String:
        """Cypher that keeps this process from the nodes `n` of another run. It needs the parameter $run_id."""
        return "AND n.run_id = $run_id " if self.run_id != "" else ""

    def check(self) raises:
        """Raises an error that is_run_lost recognizes if the run of this process is not the one in the database."""
        if self.run_id == "":
            return
        var session = self._session()
        try:
            self.check_in(session)
        finally:
            session.close()

    def check_in(self, session: PythonObject) raises:
        """
        The same in the caller's transaction or session. What was read before this belongs to the run, because one
        that is gone does not come back. An older version leaves the :WorkflowRun, but not the nodes.
        """
        if self.run_id == "":
            return
        var held = session.run(
            "MATCH (r:WorkflowRun {run_id: $run_id}) "
            "WHERE r.nodes = 0 OR EXISTS { MATCH (n:ServiceNode) WHERE n.run_id = $run_id } "
            "RETURN r.run_id AS run_id",
            self._parameters(),
        ).single()
        if held is None:
            raise Error(self._loss(session))

    def lock_in(self, tx: PythonObject) raises:
        """
        Keep the run from being replaced until the caller's transaction ends. If it was replaced already, this ends
        the transaction before it raises the error.
        """
        if self.run_id == "":
            return
        try:
            tx.run(
                "MATCH (r:WorkflowRun {run_id: $run_id}) SET r._load_lock = true REMOVE r._load_lock", self._parameters()
            ).consume()
        except error:
            self.check()  # It was deleted while this waited for the lock.
            raise Error(String(error))
        try:
            self.check_in(tx)
        except error:
            tx.close()
            raise Error(String(error))

    def _loss(self, session: PythonObject) raises -> String:
        var message = String(RUN_LOST)
        if self.workflow_name != "":
            message += ", '" + self.workflow_name + "',"
        message += " is no longer in the database"
        var other = Python.import_module("builtins").list(session.run(
            "MATCH (r:WorkflowRun) WHERE r.run_id <> $run_id RETURN coalesce(r.workflow_name, '') AS name LIMIT 1",
            self._parameters(),
        ))
        if len(other) > 0 and String(other[0]["name"]) != "":
            message += ": '" + String(other[0]["name"]) + "' has replaced it"
        return message + ". Its nodes and execution records were deleted, so this worker stops."

    # Finding out whether a run is active

    def _activity(self) -> String:
        """
        Cypher for what still goes on, apart from this process being present. A claim counts by itself, because older
        versions and programs that call claim_next_ready_node() have nothing else. Each row names its workflow, because
        a second query could already find another one.
        """
        return (
            "MATCH (n:ServiceNode {status: 'RUNNING'}) "
            "WHERE n.claim_token IS NOT NULL AND n.claim_expires_ms > datetime.realtime().epochMillis "
            "OPTIONAL MATCH (r:WorkflowRun {run_id: n.run_id}) "
            "RETURN coalesce(r.workflow_name, '') AS name, "
            "'Node ' + toString(n.id) + ' (' + coalesce(n.name, '') + ') is claimed by ' "
            "+ coalesce(n.claimed_by, 'a worker') AS what, n.claim_expires_ms - datetime.realtime().epochMillis AS left_ms "
            "ORDER BY n.id "
            "UNION ALL "
            "MATCH (w:RunWorker) WHERE w.member <> $member AND w.expires_ms > datetime.realtime().epochMillis "
            "MATCH (r:WorkflowRun {run_id: w.run_id}) "
            "RETURN coalesce(r.workflow_name, '') AS name, "
            "CASE w.worker_id WHEN '' THEN 'a worker' ELSE w.worker_id END + ' (' + w.place + ') is working on it' "
            "AS what, w.expires_ms - datetime.realtime().epochMillis AS left_ms ORDER BY what"
        )

    def _refuse_if_active(self, activity: PythonObject) raises:
        if len(activity) == 0:
            return
        var left_ms = 0
        for i in range(len(activity)):
            left_ms = max(left_ms, Int(py=activity[i]["left_ms"]))
        raise Error(
            "[Run Error] Not started, because " + _title(activity) + " is still running: " + _describe(activity)
            + ". Wait until it has ended, or use --replace (replace=True in Mojo) to stop it and delete its results. "
            "If its workers were killed, it no longer counts as running in " + String((left_ms + 999) // 1000) + " s."
        )


def _name(activity: PythonObject) raises -> String:
    for i in range(len(activity)):
        if String(activity[i]["name"]) != "":
            return String(activity[i]["name"])
    return ""


def _title(activity: PythonObject) raises -> String:
    var name = _name(activity)
    return "'" + name + "'" if name != "" else "the workflow in this database"  # Of an older version.


def _describe(activity: PythonObject) raises -> String:
    var text = String("")
    for i in range(min(len(activity), 3)):
        text += (", " if i > 0 else "") + String(activity[i]["what"])
    if len(activity) > 3:
        text += " and " + String(len(activity) - 3) + " more"
    return text


def _presence() -> String:
    """Cypher that makes the process present in its run, or in the one that is loaded if it has none."""
    return (
        "MATCH (r:WorkflowRun) WHERE $run_id = '' OR r.run_id = $run_id WITH r LIMIT 1 "
        "MERGE (w:RunWorker {member: $member}) "
        "SET w.run_id = r.run_id, w.place = $place, w.worker_id = $worker_id, "
        "w.expires_ms = datetime.realtime().epochMillis + $lease_ms "
        "RETURN r.run_id AS run_id"
    )


def _create_run(tx: PythonObject, parameters: PythonObject, nodes: Int, workflow_name: String) raises -> String:
    var run_id = String(Python.import_module("uuid").uuid4())
    parameters["run_id"] = run_id
    parameters["nodes"] = nodes
    parameters["workflow_name"] = workflow_name
    tx.run(
        "CREATE (:WorkflowRun {run_id: $run_id, workflow_name: $workflow_name, nodes: $nodes, "
        "started_ms: datetime.realtime().epochMillis})",
        parameters,
    ).consume()
    tx.run(_presence(), parameters).consume()
    return run_id
