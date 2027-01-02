"""Lets several workers of one run share the iterations, and decides when each may take a node."""

from std.collections import List
from std.python import Python
from src.controller.active_run import is_run_lost
from src.controller.database_wait import wait_for_database
from src.controller.neo4j_orchestrator import MAX_DATABASE_ERRORS, Neo4jOrchestrator
from src.infra.interrupts import Interrupts
from src.infra.worker_processes import (
    COMPLETED, ENDED, NOT_COMPLETED, READY, WorkerChannel, WorkerProcesses, end_worker,
)


comptime MAX_WORKERS = 256
comptime SHORTEST_PAUSE = 0.1  # Seconds.
comptime LONGEST_PAUSE = 1.0

# What the pool knows about one worker.
comptime STARTING = 0
comptime IDLE = 1
comptime BUSY = 2
comptime LOST = 3  # Ended during a pass. Its node may still be claimed or even have completed.
comptime GONE = 4


struct Workload(Copyable, Movable):
    """What there is to do in the saved workflow at one moment."""

    var ready: Int  # Nodes that can be claimed, counted up to the limit that was asked for.
    var expired: Int  # Claims that a pass will recover.
    var failed: Int
    var owners: List[String]  # The workers with a valid claim, also those of other runs.

    def __init__(out self, ready: Int = 0, expired: Int = 0, failed: Int = 0):
        self.ready = ready
        self.expired = expired
        self.failed = failed
        self.owners = List[String]()

    def is_over(self) -> Bool:
        return self.ready == 0 and self.expired == 0 and len(self.owners) == 0


def read_workload(neo: Neo4jOrchestrator, limit: Int) raises -> Workload:
    """One query instead of a claim attempt by every idle worker."""
    var params = Python.dict()
    params["limit"] = limit
    params["run_id"] = neo.run.run_id
    # Without edges or before the first claim, Neo4j would warn each time that it does not know a name yet.
    var session = neo.driver.session(notifications_min_severity="OFF")
    try:
        var row = session.run(
            "MATCH (n:ServiceNode {status: 'PENDING'}) WHERE " + neo._ready_condition() + neo.run.node_condition() +
            "WITH n LIMIT $limit WITH count(n) AS ready "
            "OPTIONAL MATCH (n:ServiceNode {status: 'RUNNING'}) "
            "WHERE n.claim_token IS NOT NULL AND n.claim_expires_ms IS NOT NULL " + neo.run.node_condition() +
            "WITH ready, n.claimed_by AS owner, n.claim_expires_ms > datetime.realtime().epochMillis AS valid "
            "WITH ready, collect(CASE WHEN valid THEN owner END) AS owners, count(CASE WHEN NOT valid THEN 1 END) AS expired "
            "RETURN ready, owners, expired, COUNT { (:ServiceNode {status: 'FAILED'}) } AS failed",
            params,
        ).single()
        var workload = Workload(Int(py=row["ready"]), Int(py=row["expired"]), Int(py=row["failed"]))
        for owner in row["owners"]:
            workload.owners.append(String(owner))
        return workload^
    finally:
        session.close()


def count_completed(neo: Neo4jOrchestrator, worker_id: String) raises -> Int:
    var params = Python.dict()
    params["worker_id"] = worker_id
    var session = neo.driver.session()
    try:
        return Int(py=session.run(
            "MATCH (r:ExecutionRecord {worker_id: $worker_id, status: 'COMPLETED'}) RETURN count(r) AS n", params
        ).single()["n"])
    finally:
        session.close()


def serve(mut neo: Neo4jOrchestrator, channel: WorkerChannel, worker_id: String, worker_slot: Int):
    """What a worker process does: one pass each time the main process says so. Does not return."""
    try:
        try:
            neo.driver.verify_connectivity()  # Connect while the main process prepares the workflow.
        except:
            pass  # The first pass waits for the database and says so.
        channel.tell(READY)
        var run_id = channel.wait_for_run()
        if run_id != "":
            neo.run.work_for(run_id)
        while channel.wait_for_turn():
            var completed = False
            try:
                completed = neo.run_orchestration_loop(worker_id, worker_slot)
            except error:
                if not is_run_lost(String(error)):
                    raise Error(String(error))
                # The main process finds that out as well, and says it once for all workers.
            channel.tell(COMPLETED if completed else NOT_COMPLETED)
        neo.driver.close()
    except error:
        end_worker(String(error))
    end_worker()


struct _Member(Copyable, Movable):
    var id: String
    var state: Int
    var completed: Int
    var rests_until: Float64

    def __init__(out self, id: String):
        self.id = id
        self.state = STARTING
        self.completed = 0
        self.rests_until = 0


struct PoolResult(Copyable, Movable):
    var ended_because: String
    var had_workers: Bool  # False if all workers were gone although there was something left to do.

    def __init__(out self, ended_because: String, had_workers: Bool = True):
        self.ended_because = ended_because
        self.had_workers = had_workers


struct WorkerPool(Movable):
    """
    Hands out the passes of a run. A worker claims a node only when it is told to, and every pass that
    may still complete a node counts against --iterations, so the limit cannot be exceeded. Idle workers
    wait for their turn without asking the database.
    """

    var iterations: Int
    var stop_on_failure: Bool
    var completed: Int
    var failed_before: Int  # A resumed graph can already have failed nodes. Only a new one should stop this run.
    var members: List[_Member]

    def __init__(out self, worker_ids: List[String], iterations: Int, stop_on_failure: Bool, failed_before: Int = 0):
        self.iterations = iterations
        self.stop_on_failure = stop_on_failure
        self.completed = 0
        self.failed_before = failed_before
        self.members = List[_Member]()
        for k in range(len(worker_ids)):
            self.members.append(_Member(worker_ids[k]))

    def count(self, state: Int) -> Int:
        var found = 0
        for k in range(len(self.members)):
            found += Int(self.members[k].state == state)
        return found

    def passes_left(self) -> Int:
        """How many more passes may start now without ever completing more nodes than allowed."""
        return self.iterations - self.completed - self.count(BUSY) - self.count(LOST)

    def note(mut self, worker: Int, kind: String, now: Float64):
        """Take in what a worker reported."""
        ref member = self.members[worker]
        if kind == ENDED:
            member.state = LOST if member.state == BUSY else GONE
            return
        member.state = IDLE
        if kind == COMPLETED:
            member.completed += 1
            self.completed += 1
        elif kind == NOT_COMPLETED:
            # The node failed, or another worker was faster. Like a single worker, do not try again at once.
            member.rests_until = now + SHORTEST_PAUSE

    def settle(mut self, worker: Int, completed: Int):
        """Nothing can change any more for the last node of a worker that ended during its pass."""
        self.completed += completed - self.members[worker].completed
        self.members[worker].completed = completed
        self.members[worker].state = GONE

    def choose(self, workload: Workload, now: Float64) -> List[Int]:
        """The workers that should do a pass now, at most one for each node that waits for one."""
        var wanted = workload.ready + workload.expired
        for k in range(len(self.members)):
            # This worker is about to claim one of the ready nodes, or to report.
            if self.members[k].state == BUSY and self.members[k].id not in workload.owners:
                wanted -= 1
        wanted = min(wanted, self.passes_left())
        var chosen = List[Int]()
        for k in range(len(self.members)):
            if len(chosen) >= wanted:
                break
            if self.members[k].state == IDLE and self.members[k].rests_until <= now:
                chosen.append(k)
        return chosen^

    def why_over(self, workload: Workload) -> Optional[PoolResult]:
        """Why no pass should start any more, if that is so."""
        if self.stop_on_failure and workload.failed > self.failed_before:
            return PoolResult("stopped at the first failure (--stop-on-failure)")
        if self.completed >= self.iterations:
            return PoolResult("--iterations " + String(self.iterations) + " was reached")
        if workload.is_over() and self.count(BUSY) + self.count(LOST) == 0:
            return PoolResult("it is waiting for a node that has not completed")
        if self.count(GONE) + self.count(LOST) == len(self.members):
            return PoolResult("all workers ended early", had_workers=False)
        return None

    def run(
        mut self, mut neo: Neo4jOrchestrator, mut processes: WorkerProcesses, interrupts: Interrupts
    ) raises -> PoolResult:
        """Returns once no worker is in a pass and none should start another one. Raises an error if interrupted."""
        var clock = Python.import_module("time")
        var pause = SHORTEST_PAUSE
        var result: Optional[PoolResult] = None
        while True:
            if not result:
                var workload = self._look(neo, interrupts)
                result = self.why_over(workload)
                if not result:
                    var chosen = self.choose(workload, Float64(py=clock.monotonic()))
                    for i in range(len(chosen)):
                        self.members[chosen[i]].state = BUSY
                        processes.go(chosen[i])
            if result and self.count(BUSY) == 0:
                return result.value().copy()

            # Workers of another run and expiring claims change the workflow without telling this process.
            var wait: Optional[Float64] = None
            if not result and (self.count(LOST) > 0 or (self.count(IDLE) > 0 and self.passes_left() > 0)):
                wait = pause
            var events = processes.next_events(wait)
            pause = SHORTEST_PAUSE if len(events) > 0 else min(pause * 2, LONGEST_PAUSE)
            for i in range(len(events)):
                self._handle(processes, events[i].worker, events[i].kind, Float64(py=clock.monotonic()))

    def _handle(mut self, mut processes: WorkerProcesses, worker: Int, kind: String, now: Float64) raises:
        self.note(worker, kind, now)
        if kind != ENDED:
            return
        var cause = processes.close_ended(worker)
        var message = "[Workers] Worker " + String(worker + 1) + " ended early (" + cause + ")."
        if self.members[worker].state == LOST:
            message += " If it had a claim, the node is recovered when that expires."
        print(message + " Workers left: " + String(processes.alive()))

    def _look(mut self, mut neo: Neo4jOrchestrator, interrupts: Interrupts) raises -> Workload:
        """Read the workload and find out about lost workers. Waits if the database went away."""
        var errors = 0
        while True:
            interrupts.check()
            try:
                neo.run.stay()
                var workload = read_workload(neo, len(self.members))
                self._settle_lost(neo, workload)
                return workload^
            except error:
                interrupts.check()
                if is_run_lost(String(error)):
                    raise Error(String(error))
                errors += 1
                if errors == MAX_DATABASE_ERRORS:
                    raise Error(String(error))
                wait_for_database(neo.driver, neo.reconnect_ms, interrupts.arrived)

    def _settle_lost(mut self, neo: Neo4jOrchestrator, workload: Workload) raises:
        """
        A worker can end after it saved a result and before it reported it. While its claim is valid,
        the result could even still be on its way, so its pass keeps counting until then.
        """
        for k in range(len(self.members)):
            if self.members[k].state == LOST and self.members[k].id not in workload.owners:
                self.settle(k, count_completed(neo, self.members[k].id))
